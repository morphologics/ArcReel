"""Data root layout migration entry: migrate a data root with the old layout in place to the current layout described by :class:`DataRootLayout`.

Runs at startup after the file log handler is attached and before any step that walks projects (source file encoding
migration, project schema migration, session import, profile sync). Steps run in order and each must be safe to
rerun; when all are done a done marker is written in ``runtime/``, after which startup only checks the marker. When a
step fails it logs ERROR, writes no marker and re-raises the exception as is; callers must not go on walking projects
on a half-migrated layout.

数据根布局迁移入口：把旧布局的数据根就地迁到 :class:`DataRootLayout` 描述的当前布局。

启动时在挂文件日志 handler 之后、任何遍历项目的步骤（源文件编码迁移、项目 schema
迁移、会话导入、profile 同步）之前执行。步骤按顺序执行，每一步都须能安全重跑；全部完成
后在 ``runtime/`` 写完成标记，此后启动只检查标记。某一步失败时记 ERROR、不写标记，
异常原样上抛，调用方不得在半迁移的布局上继续遍历项目。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lib.agent.agent_session_store import AgentSessionEntry, AgentSessionSummary, make_project_key
from lib.db.models.api_call import ApiCall
from lib.db.models.asset import Asset, AssetDerivative
from lib.db.models.credential import ProviderCredential
from lib.infra.data_root_layout import PROJECT_NAME_PATTERN, DataRootLayout, is_project_dir
from lib.project.project_migrations.staged_swap import rollback_project_name, staging_project_name

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DataRootMigrationContext:
    """Shared input of the layout migration steps. / 布局迁移各步骤的共同输入。"""

    layout: DataRootLayout
    session_factory: async_sessionmaker[AsyncSession]
    #: Claude SDK config dir (``CLAUDE_CONFIG_DIR`` or ``~/.claude``); the SDK's local session data is under it.
    #: Claude SDK 配置目录（``CLAUDE_CONFIG_DIR`` 或 ``~/.claude``），SDK 本地会话数据在其下。
    sdk_config_dir: Path


MigrationStep = Callable[[DataRootMigrationContext], Awaitable[None]]

#: Temporary name for an old-layout project named ``projects`` before the projects dir is created; not a valid project name, so it is never moved as an old project.
#: 旧布局中名为 ``projects`` 的项目在项目目录建出前暂用的名字；不是合法项目名，不会被当作旧项目搬动。
_PROJECTS_NAMESAKE_STAGING = ".projects-namesake-migrating"


def _move_entry(source: Path, target: Path) -> None:
    """Move ``source`` to ``target`` within the same file system; raises ``FileExistsError`` when the target exists, leaving both untouched.

    A symlink with a relative target would point elsewhere after moving one level down, so instead an absolute link to
    the original target is created at the new location and the original link is deleted; when the new link exists but the
    original was not deleted (last run stopped between these two steps), only the original link is deleted.

    同文件系统内把 ``source`` 挪到 ``target``；目标已存在时抛 ``FileExistsError``，两边都不动。

    相对目标的符号链接挪到下一层后会指向别处，改为在新位置建指向原目标的绝对链接、再删原链接；
    新链接已在而原链接未删（上次停在这两步之间）时只删原链接。
    """
    rebased_link = None
    if source.is_symlink() and not Path(os.readlink(source)).is_absolute():
        rebased_link = os.path.normpath(source.parent / os.readlink(source))
    if target.is_symlink() and rebased_link is not None and os.readlink(target) == rebased_link:
        source.unlink()  # hard-delete: infra -- data root layout migration: old symlink after repointing / 数据根布局迁移：重指向后的旧符号链接
        return
    if target.exists() or target.is_symlink():
        raise FileExistsError(
            f"Data root layout migration: {target} already exists, cannot move {source} there; resolve manually and "
            "restart",
        )
    if rebased_link is not None:
        target.symlink_to(rebased_link, target_is_directory=True)
        source.unlink()  # hard-delete: infra -- data root layout migration: old symlink after repointing / 数据根布局迁移：重指向后的旧符号链接
        return
    source.rename(target)


def _is_project_named_dir(entry: Path) -> bool:
    """A directory whose name matches the project name rule (with or without ``project.json``). / 名字符合项目名规则的目录（不论有没有 ``project.json``）。"""
    return bool(PROJECT_NAME_PATTERN.fullmatch(entry.name)) and entry.is_dir()


def _is_project_swap_dir(entry: Path) -> bool:
    """Rollback / staging dir left by a project schema migration dir swap; must sit in the same parent as the project to be cleaned up or manually reverted.

    项目 schema 迁移目录交换留下的 rollback / staging 目录，须与项目同处一个父目录才能被清理或人工改回。"""
    name = entry.name
    return (
        (rollback_project_name(name) is not None or staging_project_name(name) is not None)
        and entry.is_dir()
        and not entry.is_symlink()
    )


def _projects_to_move(layout: DataRootLayout) -> list[Path]:
    """Old entries under the data root to move into the projects dir.

    All dirs with valid names are moved: those with ``project.json`` are projects; those without are moved as is too to
    preserve data; only those named like a top-level entry registered by the layout stay in place. Intermediate dirs of a
    project dir swap move together with the project. The projects dir itself and other entries with invalid names
    (underscores, dots, etc.) are excluded.

    数据根下待搬进项目目录的旧条目。

    名字合法的目录都搬：带 ``project.json`` 的是项目；没有的也原样搬走以保全数据，只有与布局
    登记的顶层条目同名的留在原位。项目目录交换的中间目录随项目一起搬。项目目录本身与其余带下划线、
    点等不合法名字的条目不在此列。
    """
    system_names = {entry.name for entry in layout.top_level_entries}
    return [
        entry
        for entry in sorted(layout.root.iterdir())
        if entry != layout.projects_dir
        and (
            (_is_project_named_dir(entry) and (entry.name not in system_names or is_project_dir(entry)))
            or _is_project_swap_dir(entry)
        )
    ]


async def _move_projects_into_projects_dir(context: DataRootMigrationContext) -> None:
    """Move projects lying flat under the data root in the old layout into ``projects/``.

    When an old project happens to be named ``projects``, first rename it to a temp name, create the projects dir, then
    move it in as ``projects/projects/``, keeping the project name; if the temp name still exists, the last run stopped
    between these steps and this run finishes it.

    旧布局平放在数据根下的项目搬进 ``projects/``。

    旧项目恰好名为 ``projects`` 时先改成临时名、建出项目目录，再挪进去成为
    ``projects/projects/``，项目名不变；临时名仍在即表示上次停在这两步之间，本次接着完成。
    """
    layout = context.layout
    projects_dir = layout.projects_dir
    staging = layout.root / _PROJECTS_NAMESAKE_STAGING
    if is_project_dir(projects_dir):
        await asyncio.to_thread(_move_entry, projects_dir, staging)
    await asyncio.to_thread(projects_dir.mkdir, exist_ok=True)
    moved: list[str] = []
    if staging.exists() or staging.is_symlink():
        await asyncio.to_thread(_move_entry, staging, projects_dir / projects_dir.name)
        moved.append(projects_dir.name)
    for entry in await asyncio.to_thread(_projects_to_move, layout):
        await asyncio.to_thread(_move_entry, entry, projects_dir / entry.name)
        moved.append(entry.name)
    if moved:
        logger.info(
            "Data root layout migration: moved %d directories into %s: %s", len(moved), projects_dir, ", ".join(moved)
        )


def _rename_sdk_session_dir(sdk_projects_dir: Path, legacy_key: str, current_key: str) -> None:
    """Rename the SDK local session dir to the new key; best effort, a failure only warns. / SDK 本地会话目录按新键改名；尽力而为，失败只告警。"""
    legacy_dir = sdk_projects_dir / legacy_key
    target = sdk_projects_dir / current_key
    try:
        if not legacy_dir.is_dir():
            return
        if target.exists():
            logger.warning(
                "Data root layout migration: SDK session dir %s already exists, leaving %s as is", target, legacy_dir
            )
            return
        legacy_dir.rename(target)
    except OSError:
        logger.warning("Data root layout migration: failed to rename SDK session dir %s", legacy_dir, exc_info=True)


def _moved_project_names(projects_dir: Path) -> set[str]:
    """Project names under ``projects/``: dirs with valid names, plus the projects owning dir-swap intermediate dirs (which become that project when manually reverted).

    ``projects/`` 下的项目名：名字合法的目录，加上目录交换中间目录所属的项目（人工改回后成为该项目）。"""
    names: set[str] = set()
    for entry in projects_dir.iterdir():
        if _is_project_named_dir(entry):
            names.add(entry.name)
        elif _is_project_swap_dir(entry):
            names.add(rollback_project_name(entry.name) or staging_project_name(entry.name) or "")
    names.discard("")
    return names


async def _rewrite_session_store_keys(context: DataRootMigrationContext) -> None:
    """After projects move into ``projects/``, rewrite keys in the Agent session store derived from the old project dir to keys derived from the new dir.

    Session store keys derive from the project dir's absolute path (ADR 0029). Only records still under the old key are
    rewritten; when the same session already exists under the new key, both are kept with a warning. The SDK's own local
    session dir (the only session source when ``ARCREEL_SDK_SESSION_STORE=off``) is likewise renamed to the new key; a
    failure only warns.

    项目挪进 ``projects/`` 后，Agent 会话存储里按旧项目目录派生的键改写为按新目录派生的键。

    会话存储键由项目目录的绝对路径派生（ADR 0029）。只改写仍在旧键下的记录；新键下已有同一
    会话时保留两边并告警。SDK 自己的本地会话目录（``ARCREEL_SDK_SESSION_STORE=off`` 时唯一的
    会话来源）同样按新键改名，失败只告警。
    """
    layout = context.layout
    project_names = sorted(await asyncio.to_thread(_moved_project_names, layout.projects_dir))
    key_pairs = [
        (make_project_key(layout.root / name), make_project_key(layout.projects_dir / name)) for name in project_names
    ]
    key_pairs = [(legacy, current) for legacy, current in key_pairs if legacy != current]
    rewritten: set[tuple[str, str]] = set()
    async with context.session_factory() as session:
        for legacy_key, current_key in key_pairs:
            for table in (AgentSessionEntry, AgentSessionSummary):
                legacy_ids = set(
                    (await session.scalars(select(table.session_id).where(table.project_key == legacy_key))).all()
                )
                if not legacy_ids:
                    continue
                conflicting = set(
                    (
                        await session.scalars(
                            select(table.session_id).where(
                                table.project_key == current_key, table.session_id.in_(legacy_ids)
                            )
                        )
                    ).all()
                )
                if conflicting:
                    logger.warning(
                        "Data root layout migration: session %s has records under both the old and new storage keys; "
                        "leaving the records under old key %s as is",
                        sorted(conflicting),
                        legacy_key,
                    )
                await session.execute(
                    update(table)
                    .where(table.project_key == legacy_key, table.session_id.not_in(conflicting))
                    .values(project_key=current_key)
                )
                rewritten.update((current_key, session_id) for session_id in legacy_ids - conflicting)
        await session.commit()
    sdk_projects_dir = context.sdk_config_dir / "projects"
    for legacy_key, current_key in key_pairs:
        await asyncio.to_thread(_rename_sdk_session_dir, sdk_projects_dir, legacy_key, current_key)
    if rewritten:
        logger.info(
            "Data root layout migration: %d agent sessions switched to the new project dir storage key", len(rewritten)
        )


#: Prefixes of POSIX absolute paths, Windows drive-letter paths and UNC paths. / POSIX 绝对路径、Windows 盘符路径与 UNC 路径的开头。
_ABSOLUTE_PATH_PREFIX = re.compile(r"^(?:[\\/]|[A-Za-z]:[\\/])")


def _project_relative_output_path(stored: str, *, project_name: str, project_dirs: tuple[Path, ...]) -> str | None:
    """Convert an absolute artifact path in a call record back to a project-relative path; return None when it cannot be confirmed to lie within the project.

    First cut by the ``project_dirs`` prefix; if the data root moved after the record was written the prefix won't match,
    so instead look for the project-name path segment and take the part after it. Multiple hits mean the old project root
    cannot be confirmed, keep the original value. A result containing ``..`` segments may escape the project dir, also
    keep the original value.

    把调用记录里的绝对产物路径还原为项目内相对路径；无法确认落在项目内时返回 None。

    先按 ``project_dirs`` 前缀截取；记录写下后数据根挪过位置时前缀对不上，改在路径里找
    项目名路径段，取其后的部分。多处命中时无法确认旧项目根，保持原值。截取结果含
    ``..`` 段时可能越出项目目录，同样保持原值。
    """
    relative = _relative_to_any(stored, project_dirs)
    if relative is None:
        segments = [segment for segment in re.split(r"[\\/]", stored) if segment]
        candidates = [
            "/".join(segments[index + 1 :]) for index, segment in enumerate(segments[:-1]) if segment == project_name
        ]
        relative = candidates[0] if len(candidates) == 1 else None
    return relative if relative is not None and ".." not in Path(relative).parts else None


def _relative_to_any(stored: str, project_dirs: tuple[Path, ...]) -> str | None:
    for project_dir in project_dirs:
        try:
            return Path(stored).relative_to(project_dir).as_posix()
        except ValueError:
            continue
    return None


async def _relativize_call_output_paths(context: DataRootMigrationContext) -> None:
    """Store artifact paths of call records as project-relative paths; only rows still holding absolute paths are touched, so a rerun has nothing to change.

    调用记录的产物路径改存项目内相对路径；只处理仍是绝对路径的行，重跑时没有可改的行。"""
    layout = context.layout
    async with context.session_factory() as session:
        rows = (
            await session.execute(
                select(ApiCall.id, ApiCall.project_name, ApiCall.output_path).where(
                    or_(
                        ApiCall.output_path.startswith("/"),
                        ApiCall.output_path.startswith("\\", autoescape=True),
                        ApiCall.output_path.like("_:%"),
                    )
                )
            )
        ).all()
        rewritten = 0
        for call_id, project_name, stored in rows:
            if not project_name or not _ABSOLUTE_PATH_PREFIX.match(stored):
                continue
            relative = _project_relative_output_path(
                stored,
                project_name=project_name,
                project_dirs=(layout.projects_dir / project_name, layout.root / project_name),
            )
            if relative is None:
                logger.warning(
                    "Output path of call record %s cannot be mapped to a project-relative path, keeping it: %s",
                    call_id,
                    stored,
                )
                continue
            await session.execute(update(ApiCall).where(ApiCall.id == call_id).values(output_path=relative))
            rewritten += 1
        await session.commit()
    if rewritten:
        logger.info(
            "Data root layout migration: output paths of %d call records changed to project-relative paths", rewritten
        )


#: Global asset library dir name of the old layout; paths in asset records are prefixed with it. / 旧布局的全局资产库目录名；资产记录里的路径以它为前缀。
_LEGACY_GLOBAL_ASSETS_DIRNAME = "_global_assets"


def _merge_dir_into(source: Path, target: Path) -> None:
    """Rename entries under ``source`` into ``target`` one by one; when the target already has a same-named file, keep both and log a warning.

    把 ``source`` 下的条目逐个 rename 进 ``target``；目标已有同名文件时保留两边并记告警。"""
    target.mkdir(parents=True, exist_ok=True)
    for entry in source.iterdir():
        destination = target / entry.name
        if not destination.exists() and not destination.is_symlink():
            entry.rename(destination)
        elif entry.is_dir() and not entry.is_symlink() and destination.is_dir():
            _merge_dir_into(entry, destination)
        else:
            logger.warning(
                "Data root layout migration: %s already exists, keeping %s in its old location", destination, entry
            )
    if not any(source.iterdir()):
        source.rmdir()  # hard-delete: infra -- data root layout migration: empty dir after merge / 数据根布局迁移：合并后的空目录


async def _rename_global_assets_dir(context: DataRootMigrationContext) -> None:
    """Rename the global asset library from the old dir name to the current location and rewrite asset record paths prefixed with the old dir.

    When the target does not exist the whole dir is renamed; when the old dir is a symlink, the link itself is renamed.
    When the target exists (e.g. empty subdirs created before migration), entries are merged one by one, and an old dir
    that is a symlink is left alone. The DB rewrite only touches rows that still have the old prefix and whose file is no
    longer at the old location: files left in the old dir (name conflicts, unmoved symlinks) stay registered under the old
    path. Rewritten rows no longer carry the old prefix, so a rerun won't select them.

    全局资产库从旧目录名改到当前位置，资产记录里以旧目录为前缀的路径随之改写。

    目标不存在时整体改名，旧目录是符号链接时改名的是链接本身；目标已存在（例如迁移前已被
    建出空子目录）时逐条并入，旧目录是符号链接则不动。改库只处理仍带旧前缀、且旧位置已
    没有该文件的行：留在旧目录里的文件（同名冲突、未挪动的符号链接）继续按旧路径登记。
    已改写的行不再带旧前缀，重跑时不会被选中。
    """
    layout = context.layout
    legacy_dir = layout.root / _LEGACY_GLOBAL_ASSETS_DIRNAME
    target_dir = layout.global_assets_dir
    if legacy_dir.is_dir() or legacy_dir.is_symlink():
        if not target_dir.exists() and not target_dir.is_symlink():
            legacy_dir.rename(target_dir)
        elif legacy_dir.is_symlink():
            logger.warning(
                "Data root layout migration: %s already exists, leaving symlink %s as is", target_dir, legacy_dir
            )
        else:
            _merge_dir_into(legacy_dir, target_dir)

    legacy_prefix = f"{_LEGACY_GLOBAL_ASSETS_DIRNAME}/"
    current_prefix = f"{target_dir.relative_to(layout.root).as_posix()}/"
    rewritten = 0
    async with context.session_factory() as session:
        for table, column in (
            (Asset, Asset.image_path),
            (Asset, Asset.audio_path),
            (AssetDerivative, AssetDerivative.image_path),
        ):
            rows = (
                await session.execute(select(table.id, column).where(column.startswith(legacy_prefix, autoescape=True)))
            ).all()
            for row_id, stored in rows:
                legacy_file = layout.root / stored
                if legacy_file.exists() or legacy_file.is_symlink():
                    continue
                await session.execute(
                    update(table)
                    .where(table.id == row_id)
                    .values({column.key: current_prefix + stored.removeprefix(legacy_prefix)})
                )
                rewritten += 1
        await session.commit()
    if rewritten:
        logger.info("Data root layout migration: %d global asset paths moved to %s", rewritten, current_prefix)


#: Internal dir of the data root in the old layout (relative to the data root); ``users/`` under it is user data.
#: 旧布局的数据根内部目录（相对数据根），其下 ``users/`` 是用户数据。
_LEGACY_INTERNAL_DIR = ".arcreel"
#: Runtime state lying flat under the data root in the old layout (relative to the data root). / 旧布局平放在数据根下的运行时状态（相对数据根）。
_LEGACY_SESSION_IMPORT_MARKER = ".session_store_migration_done"
_LEGACY_PROJECT_MIGRATION_ERROR_LOG = "_migration_errors.log"
_LEGACY_GENERATION_ADMISSION_LOCKS_DIR = ".generation-admission-locks"


async def _move_user_data_to_users_dir(context: DataRootMigrationContext) -> None:
    """Move ``.arcreel/users/`` to ``users/``; does nothing when the old dir does not exist.

    ``.arcreel/users/`` 挪到 ``users/``；旧目录不存在时什么都不做。"""
    layout = context.layout
    legacy_users = layout.root / _LEGACY_INTERNAL_DIR / "users"
    if not legacy_users.is_dir():
        return
    _merge_dir_into(legacy_users, layout.users_dir)
    with contextlib.suppress(OSError):
        # data root layout migration: empty .arcreel/ after moving out
        legacy_users.parent.rmdir()  # hard-delete: infra -- 数据根布局迁移：迁走后的空 .arcreel/
    logger.info("Data root layout migration: user data moved into %s", layout.users_dir)


async def _move_runtime_state_to_runtime_dir(context: DataRootMigrationContext) -> None:
    """Collect runtime state lying flat under the data root into ``runtime/``; done markers at the old location are inherited by the new one.

    Generation admission locks only mean something while held, so the old lock dir is deleted outright.

    平放在数据根下的运行时状态收进 ``runtime/``；旧位置已完成的标记由新位置继承。

    生成准入锁只在持有期间有意义，旧锁目录直接删除。
    """
    layout = context.layout
    root = layout.root
    legacy_marker = root / _LEGACY_SESSION_IMPORT_MARKER
    legacy_error_log = root / _LEGACY_PROJECT_MIGRATION_ERROR_LOG
    legacy_locks = root / _LEGACY_GENERATION_ADMISSION_LOCKS_DIR
    if not (legacy_marker.exists() or legacy_error_log.exists() or legacy_locks.exists()):
        return
    layout.runtime_dir.mkdir(exist_ok=True)
    if legacy_marker.exists():
        if layout.session_import_marker_path.exists():
            legacy_marker.unlink()  # hard-delete: infra -- data root layout migration: duplicate session import marker / 数据根布局迁移：重复的会话导入标记
        else:
            legacy_marker.rename(layout.session_import_marker_path)
    if legacy_error_log.exists():
        if layout.project_migration_error_log_path.exists():
            with layout.project_migration_error_log_path.open("a", encoding="utf-8") as merged:
                merged.write(legacy_error_log.read_text(encoding="utf-8", errors="replace"))
            # data root layout migration: merged old migration error log
            legacy_error_log.unlink()  # hard-delete: infra -- 数据根布局迁移：已合并的旧迁移错误日志
        else:
            legacy_error_log.rename(layout.project_migration_error_log_path)
    # data root layout migration: old generation admission lock dir
    shutil.rmtree(legacy_locks, ignore_errors=True)  # hard-delete: infra -- 数据根布局迁移：旧的生成准入锁目录
    logger.info("Data root layout migration: runtime state moved into %s", layout.runtime_dir)


def _copy_into_place(source: Path, dest: Path) -> None:
    """Copy to a temp name, then swap into ``dest``: the old location may be another volume, and a crash midway leaves no half-written target.

    复制到临时名再换入 ``dest``：旧位置可能是另一个卷，中途崩溃也不会留下半个目标文件。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = dest.with_name(f"{dest.name}.migrating")
    shutil.copy2(source, staging)
    os.replace(staging, dest)


def _is_same_file(a: Path, b: Path) -> bool:
    try:
        return a.samefile(b)
    except OSError:
        return False


def _discard_legacy_file(source: Path) -> None:
    """Delete the old file already copied into the data root; the old volume may be mounted read-only, so if it can't be deleted it stays, without blocking migration.

    删除已复制进数据根的旧文件；旧卷可能是只读挂载，删不掉时留在原处，不阻断迁移。"""
    try:
        # data root layout migration: old credential file already copied to the new location
        source.unlink(missing_ok=True)  # hard-delete: infra -- 数据根布局迁移：已复制到新位置的旧凭证文件
    except OSError:
        logger.warning("Failed to delete old Vertex credential file, left in place: %s", source, exc_info=True)


def _place_recorded_vertex_credentials(
    layout: DataRootLayout, legacy_dir: Path, rows: list[tuple[int, str]]
) -> list[tuple[int, str]]:
    """Place the file a credential record points to at the location derived from its id; return ``(id, 记录路径)`` (record path) of files now in place.

    The source is the file at the record path; if absent, the same-named file under the old credential dir (the record
    holds a location the current process can't see, e.g. a path inside a container). If the derived location already has
    a file, no copy is made. Sources inside the old credential dir are deleted only after all records are processed, so
    records sharing one file each get a copy; sources outside the old credential dir are the user's own files, copied
    but never deleted. Records whose file is found in neither place are not returned and keep their value: a rerun before
    the done marker is written looks again, and afterwards credential reads fall back to the record path.

    把凭证记录指向的文件放到按 id 推导的位置，返回文件已就位的 ``(id, 记录路径)``。

    来源取记录路径处的文件；那里没有时取旧凭证目录下的同名文件（记录的是容器内路径等当前进程
    看不到的位置）。推导位置已有文件时不再复制。来源在旧凭证目录内的，全部记录处理完才删除，
    几条记录共用一个文件时每条都能拿到副本；旧凭证目录之外的来源是用户自己放的文件，只复制不删。
    两处都找不到文件的记录不返回，保持原值：写完成标记前的重跑会再找一次，之后读取凭证时回退到记录路径。
    """
    legacy_resolved = legacy_dir.resolve()
    placed: list[tuple[int, str]] = []
    consumed: dict[Path, None] = {}
    for cred_id, recorded in rows:
        dest = layout.vertex_credential_path(cred_id)
        recorded_path = Path(recorded)
        source = next(
            (
                candidate
                for candidate in (recorded_path, legacy_dir / recorded_path.name)
                if candidate.is_file() and not _is_same_file(candidate, dest)
            ),
            None,
        )
        if not dest.is_file():
            if source is None:
                logger.warning(
                    "File of Vertex credential %s not found, keeping the recorded path: %s", cred_id, recorded
                )
                continue
            _copy_into_place(source, dest)
        if source is not None and source.resolve().is_relative_to(legacy_resolved):
            consumed[source] = None
        placed.append((cred_id, recorded))
    for source in consumed:
        _discard_legacy_file(source)
    return placed


def _move_legacy_vertex_keys(legacy_dir: Path, keys_dir: Path) -> int:
    """Move remaining credential files in the old credential dir into the data root under their original names; when a same-named file exists, keep the old file.

    把旧凭证目录里剩下的凭证文件按原名搬进数据根；同名文件已在时保留旧文件。"""
    if legacy_dir == keys_dir or not legacy_dir.is_dir():
        return 0
    moved = 0
    for source in sorted(legacy_dir.glob("*.json")):
        if not source.is_file():
            continue
        target = keys_dir / source.name
        if target.exists():
            logger.warning(
                "The data root already has a Vertex credential file of this name, keeping the old file: %s", source
            )
            continue
        _copy_into_place(source, target)
        _discard_legacy_file(source)
        moved += 1
    return moved


async def _move_vertex_credentials_into_data_root(context: DataRootMigrationContext) -> None:
    """Move Vertex credential files from the data root's parent (a separate volume in Docker deployments) into the data root and clear the path column of credential records.

    Only records with a non-empty path column and files still in the old dir are processed, so a rerun has nothing to do.

    Vertex 凭证文件从数据根的上一级（Docker 部署里是单独的卷）搬进数据根，并清空凭证记录的路径列。

    只处理路径列还有值的记录与旧目录里还在的文件，重跑时没有可做的事。
    """
    layout = context.layout
    legacy_dir = layout.root.parent / "vertex_keys"
    async with context.session_factory() as session:
        rows = [
            (cred_id, recorded)
            for cred_id, recorded in (
                await session.execute(
                    select(ProviderCredential.id, ProviderCredential.credentials_path).where(
                        ProviderCredential.provider == "gemini-vertex",
                        ProviderCredential.credentials_path.is_not(None),
                        ProviderCredential.credentials_path != "",
                    )
                )
            ).all()
            if recorded
        ]
        placed = await asyncio.to_thread(_place_recorded_vertex_credentials, layout, legacy_dir, rows)
        for cred_id, recorded in placed:
            await session.execute(
                update(ProviderCredential)
                .where(ProviderCredential.id == cred_id, ProviderCredential.credentials_path == recorded)
                .values(credentials_path=None)
            )
        await session.commit()
    moved = await asyncio.to_thread(_move_legacy_vertex_keys, legacy_dir, layout.vertex_keys_dir)
    if placed or moved:
        logger.info(
            "Data root layout migration: %d Vertex credential records and %d old-dir credential files "
            "moved into the data root",
            len(placed),
            moved,
        )


#: Migration steps in execution order. / 按执行顺序排列的迁移步骤。
_STEPS: tuple[MigrationStep, ...] = (
    # Project moving comes before the system entry steps: users, runtime etc. are valid project names, so same-named old
    # projects are moved away first, and later steps of the same migration can then take their place.
    # 项目搬迁排在系统条目各步之前：users、runtime 等是合法项目名，同名旧项目先搬走，
    # 同一次迁移里的后续步骤才能就位。
    _move_projects_into_projects_dir,
    _rewrite_session_store_keys,
    _relativize_call_output_paths,
    _rename_global_assets_dir,
    _move_user_data_to_users_dir,
    _move_runtime_state_to_runtime_dir,
    _move_vertex_credentials_into_data_root,
)


async def migrate_data_root_layout(
    data_root: Path,
    *,
    session_factory: async_sessionmaker[AsyncSession],
    sdk_config_dir: Path,
) -> None:
    """Migrate ``data_root`` to the current layout; does nothing when the done marker exists. / 把 ``data_root`` 迁到当前布局；完成标记已在时什么都不做。"""
    layout = DataRootLayout(data_root)
    marker = layout.layout_migration_marker_path
    if await asyncio.to_thread(marker.is_file):
        return
    context = DataRootMigrationContext(layout=layout, session_factory=session_factory, sdk_config_dir=sdk_config_dir)
    for step in _STEPS:
        name = getattr(step, "__name__", repr(step))
        logger.info("Data root layout migration: running %s", name)
        try:
            await step(context)
        except Exception:
            logger.exception(
                "Data root layout migration failed at %s; done marker not written, reruns from the start",
                name,
            )
            raise
    await asyncio.to_thread(_write_marker, marker)
    logger.info("Data root layout migration complete: %s", marker)


def _write_marker(marker: Path) -> None:
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(datetime.now(UTC).isoformat() + "\n", encoding="utf-8")
