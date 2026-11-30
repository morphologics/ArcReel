"""Runner: scan projects/ and run migrators in version order."""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from lib.episode.episode_ledger import parse_positive_episode_num
from lib.episode.episode_paths import episode_drafts_dir
from lib.infra.data_root_layout import DataRootLayout, list_project_dirs
from lib.infra.path_safety import try_safe_join
from lib.infra.project_write_journal import has_sqlite_history
from lib.project.project_migration_failure import (
    MigrationFailureRecord,
    ProjectMigrationError,
    clear_migration_failure,
    record_migration_failure,
)
from lib.project.project_migration_report import (
    ArtifactBackfillOutcome,
    MigrationAdjustment,
    build_migration_report,
    complete_migration_report,
    load_migration_report,
    merge_skipped,
    write_migration_report,
)
from lib.project.project_migrations.backups import (
    ensure_versioned_backup,
    versioned_backup_candidates,
    versioned_backup_name,
)
from lib.project.project_migrations.legacy_shapes import NORMALIZE_FROM_SCHEMA_VERSION, normalize_legacy_shapes
from lib.project.project_migrations.staged_swap import (
    cleanup_completed_swap_dirs,
    ensure_disk_headroom,
)
from lib.project.project_migrations.v0_to_v1_clues_to_scenes_props import migrate_v0_to_v1
from lib.project.project_migrations.v1_to_v2_normalize_providers import migrate_v1_to_v2
from lib.project.project_migrations.v2_to_v3_episode_ledger import migrate_v2_to_v3
from lib.project.project_migrations.v3_to_v4_text_tiers import migrate_v3_to_v4
from lib.project.project_migrations.v4_to_v5_generation_route import migrate_v4_to_v5
from lib.project.project_migrations.v5_to_v6_asset_namespace import migrate_v5_to_v6
from lib.project.project_migrations.v6_to_v7_ad_reference_video_units import migrate_v6_to_v7
from lib.project.project_migrations.v7_to_v8_artifact_manifest import migrate_v7_to_v8
from lib.project.project_migrations.v8_to_v9_reference_unit_text import migrate_v8_to_v9
from lib.project.project_migrations.v9_to_v10_script_plan_naming import DRAFT_FILE_RENAMES, migrate_v9_to_v10
from lib.project.project_migrations.v10_to_v11_character_voice_binding import migrate_v10_to_v11
from lib.project.project_migrations.v11_to_v12_character_derivatives import migrate_v11_to_v12
from lib.project.project_migrations.v12_to_v13_legacy_media_provenance import migrate_v12_to_v13
from lib.project.project_migrations.v13_to_v14_legacy_style_values import migrate_v13_to_v14
from lib.project.project_migrations.v14_to_v15_formal_script_truth import migrate_v14_to_v15
from lib.project.project_migrations.v15_to_v16_edit_decisions import RecordedEpisodeIds, migrate_v15_to_v16
from lib.project.project_migrations.v16_to_v17_retired_text_model_ids import migrate_v16_to_v17
from lib.project.project_migrations.v17_to_v18_timeline_agent_turn import (
    migrate_v17_to_v18,
    timeline_backup_sources,
)
from lib.project.project_migrations.v18_to_v19_item_id_high_water import migrate_v18_to_v19
from lib.project.project_migrations.v19_to_v20_bare_provider_models import BareProviderModels, migrate_v19_to_v20
from lib.project.project_migrations.v20_to_v21_retired_drafts import (
    activate_current_history,
    finish_history_upgrade,
    migrate_v20_to_v21,
    prepare_legacy_history,
)
from lib.project.project_schema import (
    CURRENT_PROJECT_SCHEMA_VERSION,
    SQLITE_HISTORY_SCHEMA_VERSION,
    parse_project_schema_version,
)

logger = logging.getLogger(__name__)

CURRENT_SCHEMA_VERSION = CURRENT_PROJECT_SCHEMA_VERSION

#: All file names under which migrations may leave backups in draft directories. Backups are named by the file name at
#: the moment of writing, and these drafts were renamed in v9->v10, so backups awaiting reclamation may remain on both
#: sides of the rename; reclamation therefore enumerates both sides.
_DRAFT_BACKUP_NAMES: tuple[str, ...] = (*DRAFT_FILE_RENAMES, *DRAFT_FILE_RENAMES.values())

#: Migrator return value: the steps that rewrite the artifact manifest return the artifacts registered and skipped in
#: that step, and the runner folds the last one on the chain into the migration report. Steps that changed user data by
#: deterministic rules (e.g. v6->v7 renumbering) append the changes to the ``record`` passed in by the runner, which go
#: into the report's "adjusted".
MIGRATORS: dict[int, Callable[[Path], ArtifactBackfillOutcome | None]] = {}
_MIGRATORS_WITH_OWNED_BACKUP = frozenset({7, 8, 9, 12, 14, 20})

# Read-only pre-check: runs before the runner writes any backup; on refusal not a single byte of the project directory
# has been touched.
_MIGRATOR_PREFLIGHTS: dict[int, Callable[[Path], None]] = {5: ensure_disk_headroom}


def _bound_script_sources(project_dir: Path) -> tuple[Path, ...]:
    """Resolve every script-shaped source a migration was allowed to back up.

    账本里绑定的剧集脚本，加上同集的 script_plan 草稿——草稿是同一份正文的上一形态，改写脚本的
    迁移同批改写它，备份因此成对出现，回收也必须成对，否则草稿备份没有任何清理路径。
    """

    try:
        project = json.loads((project_dir / "project.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return ()
    episodes = project.get("episodes") if isinstance(project, dict) else None
    if not isinstance(episodes, list):
        return ()
    sources: list[Path] = []
    for episode in episodes:
        if not isinstance(episode, dict):
            continue
        script_file = episode.get("script_file")
        if isinstance(script_file, str) and script_file:
            source = try_safe_join(project_dir, script_file)
            if source is not None:
                sources.append(source)
        episode_num = parse_positive_episode_num(episode.get("episode"))
        if episode_num is not None:
            drafts_dir = episode_drafts_dir(project_dir, episode_num)
            sources.extend(drafts_dir / name for name in _DRAFT_BACKUP_NAMES)
    return tuple(sources)


@dataclass
class MigrationSummary:
    migrated: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def _load_schema_version(project_dir: Path) -> int:
    pj = project_dir / "project.json"
    if not pj.exists():
        return -1
    try:
        data = json.loads(pj.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("project.json 必须包含对象")
        return parse_project_schema_version(data)
    except Exception as exc:
        logger.warning("project.json 损坏或 schema_version 不可解析，跳过：%s（%s）", project_dir, exc)
        return -1


def _backup_project_json(project_dir: Path, from_version: int) -> None:
    """For the same starting version and identical content, keep only one ``project.json`` backup."""

    ensure_versioned_backup(project_dir / "project.json", from_version)


def _hardlink_backup_clues(project_dir: Path, from_version: int) -> None:
    """v0->v1 only: back up clues/ to clues.bak.v0-<ts>/ via hard links, falling back to copytree on failure. Zero disk
    overhead and fully rollback-able.
    """
    src = project_dir / "clues"
    if not src.is_dir():
        return
    ts = int(time.time())
    bak = project_dir / versioned_backup_name("clues", from_version, ts)
    if bak.exists():
        return
    try:
        bak.mkdir()
        for entry in src.rglob("*"):
            rel = entry.relative_to(src)
            target = bak / rel
            if entry.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(entry, target)
            except OSError:
                shutil.copy2(entry, target)
    except OSError as exc:
        logger.warning("clues 备份失败（非阻塞）：%s: %s", project_dir, exc)


def _current_history_needs_activation(project_dir: Path) -> bool:
    return not has_sqlite_history(project_dir) or (project_dir / "versions/versions.json").exists()


def migrate_project_dir(
    project_dir: Path,
    *,
    recorded_episode_ids: RecordedEpisodeIds | None = None,
    bare_provider_models: BareProviderModels | None = None,
    restoring_snapshot: bool = False,
) -> bool:
    """将单个项目目录逐级升级到 CURRENT_SCHEMA_VERSION，返回是否实际迁移。

    供启动期 ``run_project_migrations`` 与项目导入路径共用：启动期 runner 只覆盖启动时已存在的
    项目，启动后导入的旧归档需在导入入口补跑此函数走完整迁移链，否则解析链（不再读 legacy
    字段）会让该项目静默回退到全局默认。非项目目录 / 已是最新版本返回 False。

    ``recorded_episode_ids`` 按项目名查任务与调用记录里出现过的最大集 ID，转交 v15→v16 覆盖进
    项目历史最高号；缺省时只看项目目录本身。``bare_provider_models`` 转交 v19→v20 补全裸供应商，缺省时用
    启动时装入的升级前推荐（归档导入传入导入这一刻的推荐）。"""
    version = _load_schema_version(project_dir)
    if version < 0:
        return False
    if version >= CURRENT_SCHEMA_VERSION:
        changed = False
        if (
            version == SQLITE_HISTORY_SCHEMA_VERSION
            and not restoring_snapshot
            and _current_history_needs_activation(project_dir)
        ):
            changed = activate_current_history(project_dir)
        _finish_unfinished_report(project_dir)
        return changed
    start_version = version
    outcome: ArtifactBackfillOutcome | None = None
    # Legacy shapes normalized by a chain that didn't finish last time are already on disk, and this normalization won't
    # find them again: continue recording from the unfinished report.
    carried = load_migration_report(project_dir)
    if carried is not None and not carried.complete:
        start_version = min(start_version, carried.from_schema_version)
        adjusted: list[MigrationAdjustment] = list(carried.adjusted)
    else:
        adjusted = []
    normalized = False
    try:
        initial_version = version
        while version < CURRENT_SCHEMA_VERSION:
            preflight = _MIGRATOR_PREFLIGHTS.get(version)
            if preflight:
                preflight(project_dir)
            if version == initial_version:
                prepare_legacy_history(project_dir, version, adjusted)
            if not normalized and version >= NORMALIZE_FROM_SCHEMA_VERSION:
                # Legacy shape normalization runs before the chain's first artifact target-state plan, which doesn't recognize these
                # shapes.
                normalize_legacy_shapes(project_dir, schema_version=version, record=adjusted)
                normalized = True
            if version not in _MIGRATORS_WITH_OWNED_BACKUP:
                _backup_project_json(project_dir, version)
            if version == 0:
                _hardlink_backup_clues(project_dir, version)
            migrator = MIGRATORS.get(version)
            if not migrator:
                raise RuntimeError(f"no migrator from v{version}")
            if migrator is migrate_v15_to_v16:
                step_outcome = migrate_v15_to_v16(project_dir, recorded_episode_ids=recorded_episode_ids)
            elif migrator is migrate_v5_to_v6:
                step_outcome = migrate_v5_to_v6(project_dir, record=adjusted)
            elif migrator is migrate_v6_to_v7:
                step_outcome = migrate_v6_to_v7(project_dir, record=adjusted)
            elif migrator is migrate_v19_to_v20:
                step_outcome = migrate_v19_to_v20(project_dir, bare_provider_models=bare_provider_models)
            elif migrator is migrate_v20_to_v21:
                step_outcome = migrate_v20_to_v21(project_dir, record=adjusted, restoring_snapshot=restoring_snapshot)
            else:
                step_outcome = migrator(project_dir)
            if step_outcome is not None:
                if step_outcome.preserve_previous_skips:
                    previous_report = load_migration_report(project_dir) if outcome is None else None
                    previous_skips = (
                        outcome.skipped
                        if outcome is not None
                        else (previous_report.skipped if previous_report is not None else ())
                    )
                    # For artifacts registered after this step, the earlier skip records no longer hold (e.g. v17->v18 back-registered
                    # artifacts skipped because of input gaps).
                    still_skipped = [skip for skip in previous_skips if skip.identity not in step_outcome.resolved]
                    step_outcome = ArtifactBackfillOutcome(
                        registered=step_outcome.registered,
                        skipped=merge_skipped(still_skipped, step_outcome.skipped),
                        resolved=step_outcome.resolved,
                    )
                outcome = step_outcome
            version += 1
        if outcome is not None or adjusted:
            # The last manifest rewrite on the chain describes the full manifest as of migration completion; the report keeps only
            # that one.
            write_migration_report(
                project_dir,
                build_migration_report(
                    outcome,
                    from_schema_version=start_version,
                    to_schema_version=CURRENT_SCHEMA_VERSION,
                    adjusted=adjusted,
                ),
            )
        finish_history_upgrade(project_dir)
    except BaseException:
        # If the final report write fails, or it fails only after the last step committed the current version, an unfinished
        # report is likewise left: on the next startup the project is seen at the current version, and
        # ``_finish_unfinished_report`` completes the report. When the chain has completed, ``outcome`` is the full manifest
        # and the skipped items stay with the report; on a mid-way failure the retry recomputes them.
        finished = outcome if version >= CURRENT_SCHEMA_VERSION else None
        if adjusted or finished is not None:
            _record_unfinished_report(project_dir, finished, adjusted, from_version=start_version, to_version=version)
        raise
    return True


def _finish_unfinished_report(project_dir: Path) -> None:
    """When the project is already at the current version but the report is still unfinished, complete it; if it can't be
    written, only log, and complete it on the next startup.

    When the chain fails only after committing the current version (an error after the last step committed, or the
    final report write failing), a rerun won't enter the chain again, and without completion the unfinished report would
    never be shown to the user.
    """

    try:
        finish_history_upgrade(project_dir)
        complete_migration_report(project_dir, to_schema_version=CURRENT_SCHEMA_VERSION)
    except OSError as exc:
        logger.warning("无法补写未完成的迁移报告：%s（%s）", project_dir, exc)


def _record_unfinished_report(
    project_dir: Path,
    outcome: ArtifactBackfillOutcome | None,
    adjusted: list[MigrationAdjustment],
    *,
    from_version: int,
    to_version: int,
) -> None:
    """When the chain fails, leave the normalization records already on disk (together with the manifest result if the
    chain completed); if it can't be written, only log, without masking the chain's own failure.
    """

    try:
        write_migration_report(
            project_dir,
            build_migration_report(
                outcome,
                from_schema_version=from_version,
                to_schema_version=to_version,
                adjusted=adjusted,
                complete=False,
            ),
        )
    except OSError as exc:
        logger.warning("无法记下未完成迁移的规整记录：%s（%s）", project_dir, exc)


def _append_error_log(project_dir: Path, tb: str) -> None:
    """Keep the full traceback out of the user-facing verdict but on disk for support."""

    error_log = DataRootLayout.for_project_dir(project_dir).project_migration_error_log_path
    try:
        error_log.parent.mkdir(parents=True, exist_ok=True)
        with error_log.open("a", encoding="utf-8") as handle:
            handle.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {project_dir.name}\n{tb}\n")
    except OSError as exc:
        logger.warning("无法写入迁移错误日志：%s（%s）", error_log, exc)


def migrate_project_with_verdict(
    project_dir: Path, *, recorded_episode_ids: RecordedEpisodeIds | None = None
) -> MigrationFailureRecord | None:
    """Run the chain for one project and persist the verdict beside its data.

    Returns ``None`` once the project sits at the current schema — the previous
    verdict, if any, is cleared — or the recorded failure. Idempotent: a project
    that is already current is a no-op success, so retrying costs nothing.
    """

    try:
        migrate_project_dir(project_dir, recorded_episode_ids=recorded_episode_ids)
    except Exception as exc:
        logger.error("迁移失败 %s: %s", project_dir.name, exc)
        # The persisted verdict is what the production status, the production plan
        # and every generation entry read to refuse work on this project.
        _append_error_log(project_dir, traceback.format_exc())
        return record_migration_failure(project_dir, exc, schema_version=_load_schema_version(project_dir))
    version = _load_schema_version(project_dir)
    if version != CURRENT_SCHEMA_VERSION:
        # ``migrate_project_dir`` returns without raising for a directory it cannot
        # place on the chain at all — no readable ``project.json``, or a version the
        # chain does not cover. Reaching the current schema is the only evidence the
        # project is repaired, so anything else keeps it blocked.
        return record_migration_failure(
            project_dir,
            ProjectMigrationError(
                f"schema version {version} did not reach v{CURRENT_SCHEMA_VERSION}",
                file="project.json",
            ),
            schema_version=version,
        )
    # A retry that finally lands clears the verdict, so the project stops being
    # reported as blocked without any further user action.
    clear_migration_failure(project_dir)
    return None


def run_project_migrations(
    projects_dir: Path, *, recorded_episode_ids: RecordedEpisodeIds | None = None
) -> MigrationSummary:
    """Scan every project under the projects directory and upgrade it to CURRENT_SCHEMA_VERSION."""
    summary = MigrationSummary()
    if not projects_dir.exists():
        return summary

    for child in list_project_dirs(projects_dir):
        version = _load_schema_version(child)
        if version < 0:
            continue
        # Persisting the verdict is itself disk work: one project whose directory
        # cannot be written must not abort the pass for every project after it.
        try:
            if version >= CURRENT_SCHEMA_VERSION and not (
                version == SQLITE_HISTORY_SCHEMA_VERSION and _current_history_needs_activation(child)
            ):
                # A project that reached the current schema by any route is not blocked;
                # a verdict left over from an earlier attempt would strand it forever.
                clear_migration_failure(child)
                _finish_unfinished_report(child)
                summary.skipped.append(child.name)
                continue

            if migrate_project_with_verdict(child, recorded_episode_ids=recorded_episode_ids) is None:
                summary.migrated.append(child.name)
            else:
                summary.failed.append(child.name)
        except OSError as exc:
            logger.error("迁移裁决无法落盘 %s：%s", child.name, exc)
            summary.failed.append(child.name)

    return summary


def cleanup_stale_backups(projects_dir: Path, max_age_days: int = 7) -> None:
    """Delete versioned backups and directory-swap intermediate directories older than max_age_days that can be attributed
    to migration inputs.
    """
    if not projects_dir.exists():
        return
    cutoff = time.time() - max_age_days * 86400
    cleanup_completed_swap_dirs(projects_dir, cutoff)
    for project_dir in list_project_dirs(projects_dir):
        # Each step's input backups are kept until that step's version bump is confirmed: while the project still sits at v<N>,
        # ``*.bak.v<N>-*`` is the only recovery clue after that step fails, so only backups whose starting version is already
        # below the current schema are reclaimed.
        schema_version = _load_schema_version(project_dir)
        project_backup_versions = tuple(
            version for version in range(CURRENT_SCHEMA_VERSION) if version < schema_version
        )
        sources = (
            (project_dir / "project.json", project_backup_versions),
            (
                project_dir / "versions" / "versions.json",
                (*project_backup_versions, SQLITE_HISTORY_SCHEMA_VERSION)
                if schema_version >= SQLITE_HISTORY_SCHEMA_VERSION
                else project_backup_versions,
            ),
            # The manifest isn't rewritten only in the activation step: v9->v10 changes its keys and draft paths, v12->v13
            # re-projects it entirely, v13->v14 rewrites entries affected by style value normalization and style description
            # back-fill, v14->v15 rewrites script registrations, v15->v16 rewrites presentation model registrations.
            (project_dir / ".arcreel_artifacts.json", project_backup_versions),
            *((source, project_backup_versions) for source in _bound_script_sources(project_dir)),
            # v17->v18 removes the Agent turn from edit timeline revisions; backups must still be reclaimed after timelines are
            # deleted.
            *((source, project_backup_versions) for source in timeline_backup_sources(project_dir)),
            *(
                (source, (20,))
                for folder in ("subtitles", "presentations")
                for source in project_dir.glob(f"{folder}/episode_*/*.use_tts.json")
                if schema_version > 20 and source.resolve() == source.absolute()
            ),
        )
        for source, versions in sources:
            for bak in versioned_backup_candidates(source, versions):
                if bak.is_symlink() or not bak.is_file():
                    continue
                try:
                    if bak.stat().st_mtime < cutoff:
                        bak.unlink()  # hard-delete: infra -- 过期的迁移备份
                except OSError:
                    logger.warning("无法删除备份：%s", bak)
        for bak_dir in versioned_backup_candidates(project_dir / "clues", (0,)):
            if bak_dir.is_symlink() or not bak_dir.is_dir():
                continue
            try:
                if bak_dir.stat().st_mtime < cutoff:
                    shutil.rmtree(bak_dir, ignore_errors=True)  # hard-delete: infra -- 过期的迁移备份目录
            except OSError:
                logger.warning("无法删除 clues 备份：%s", bak_dir)


MIGRATORS[0] = migrate_v0_to_v1
MIGRATORS[1] = migrate_v1_to_v2
MIGRATORS[2] = migrate_v2_to_v3
MIGRATORS[3] = migrate_v3_to_v4
MIGRATORS[4] = migrate_v4_to_v5
MIGRATORS[5] = migrate_v5_to_v6
MIGRATORS[6] = migrate_v6_to_v7
MIGRATORS[7] = migrate_v7_to_v8
MIGRATORS[8] = migrate_v8_to_v9
MIGRATORS[9] = migrate_v9_to_v10
MIGRATORS[10] = migrate_v10_to_v11
MIGRATORS[11] = migrate_v11_to_v12
MIGRATORS[12] = migrate_v12_to_v13
MIGRATORS[13] = migrate_v13_to_v14
MIGRATORS[14] = migrate_v14_to_v15
MIGRATORS[15] = migrate_v15_to_v16
MIGRATORS[16] = migrate_v16_to_v17
MIGRATORS[17] = migrate_v17_to_v18
MIGRATORS[18] = migrate_v18_to_v19
MIGRATORS[19] = migrate_v19_to_v20
MIGRATORS[20] = migrate_v20_to_v21
