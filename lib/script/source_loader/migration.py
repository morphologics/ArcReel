"""Encoding migration for legacy project source files.

Called by the server/app.py lifespan at startup: scans projects/<name>/source/*.{txt,md}, re-encodes non-UTF-8
files with SourceLoader and backs up the original file to source/raw/.
A single file failure is logged and does not affect other files / projects / server startup.

历史项目源文件编码迁移。

启动时由 server/app.py lifespan 调用：扫描 projects/<name>/source/*.{txt,md}，
非 UTF-8 文件用 SourceLoader 重编码并备份原文件到 source/raw/。
单文件失败被记录，不影响其它文件 / 项目 / server 启动。
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from lib.episode.episode_ledger import SOURCE_TEXT_SUFFIXES

from .errors import SourceDecodeError
from .txt import decode_txt

logger = logging.getLogger(__name__)


@dataclass
class MigrationSummary:
    migrated: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def migrate_project_source_encoding(project_dir: Path) -> MigrationSummary:
    summary = MigrationSummary()
    source_dir = project_dir / "source"
    if not source_dir.exists():
        return summary

    for file_path in sorted(source_dir.iterdir()):
        if not file_path.is_file():
            continue
        if file_path.suffix.lower() not in SOURCE_TEXT_SUFFIXES:
            continue

        raw_bytes = file_path.read_bytes()
        try:
            raw_bytes.decode("utf-8")
            summary.skipped.append(file_path.name)
            continue
        except UnicodeDecodeError:
            # expected branch: the file is not plain UTF-8, fall through to decode_txt below for multi-encoding fallback
            # 预期分支：文件不是纯 UTF-8，落到下面用 decode_txt 走多编码兜底
            pass

        try:
            text, used_enc = decode_txt(raw_bytes)
        except SourceDecodeError as exc:
            logger.warning(
                "Migration failed: could not decode %s (tried %s)",
                file_path,
                ", ".join(exc.tried_encodings),
            )
            summary.failed.append(file_path.name)
            continue

        backup_dir = source_dir / "raw"
        backup_dir.mkdir(exist_ok=True)
        backup_path = backup_dir / file_path.name
        if not backup_path.exists():
            shutil.copyfile(file_path, backup_path)
        file_path.write_text(text, encoding="utf-8")
        logger.info(
            "Migration succeeded: %s (%s → utf-8), original file backed up to %s",
            file_path,
            used_enc,
            backup_path,
        )
        summary.migrated.append(file_path.name)

    return summary


def migrate_project_source_encoding_once(
    project_dir: Path, *, migrate: Callable[[Path], MigrationSummary] = migrate_project_source_encoding
) -> dict:
    """Run the encoding migration once for one project, using the ``.arcreel/source_encoding_migrated`` marker to do it only once.

    Called per project at startup, and also when restoring a deleted project. Failures are caught and written to the
    log and ``.arcreel/migration_errors.log``, not raised.

    对一个项目执行一次编码迁移，以 ``.arcreel/source_encoding_migrated`` 标记只做一次。

    启动时逐项目调用，恢复已删除项目时也调用。失败被捕获并写日志与 ``.arcreel/migration_errors.log``，不抛出。
    """
    marker_dir = project_dir / ".arcreel"
    marker = marker_dir / "source_encoding_migrated"
    if marker.exists():
        return {"skipped": True}
    try:
        result = migrate(project_dir)
        marker_dir.mkdir(exist_ok=True)
        marker.touch()
        if result.failed:
            err_log = marker_dir / "migration_errors.log"
            err_log.write_text(
                "\n".join(f"FAILED: {name}" for name in result.failed) + "\n",
                encoding="utf-8",
            )
        return {
            "migrated": result.migrated,
            "skipped": result.skipped,
            "failed": result.failed,
        }
    except Exception as exc:
        logger.exception("Source file encoding migration failed project=%s, skipped", project_dir.name)
        try:
            marker_dir.mkdir(exist_ok=True)
            (marker_dir / "migration_errors.log").write_text(f"FATAL: {exc}\n", encoding="utf-8")
            marker.touch()
        except Exception:
            pass
        return {"error": str(exc)}
