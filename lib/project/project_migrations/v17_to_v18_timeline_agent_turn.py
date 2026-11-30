"""v17→v18 迁移：剪辑时间线修订删去 Agent 轮次字段；补录原先因生成缺口被跳过的产物。

消息排队后一轮里可能先后进入多条用户消息，修订记录的 ``agent_turn`` 不再有清晰含义，也没有
任何地方展示它；修订模型不接受多余字段，已落盘修订里的这个字段在此删去，其余内容原样保留。
剪辑时间线不进产物清单，删字段不改变任何登记。改写前逐个文件备份；不经过剪辑时间线存储的写入
出口，不推进项目的最近活动时间。``project.json`` 的备份由 runner 负责。

v18 起生成缺口只拦生成、依据照常投影（``docs/adr/0098``）。同一步按改前改后两次规划补录此前
因缺口没登记的产物，已登记条目不动，见 :mod:`lib.project.project_migrations.input_gap_backfill`。
之后给已登记的视频与配音补录内容指纹，正式文件与选中版本快照一致的才写，见
:mod:`lib.project.project_migrations.content_digest_backfill`。

同一步把 ``project.json`` 各模型字段里已改名的模型改写为后继模型（映射是本模块内冻结的副本）；
已下线而没有后继的引用原样保留，运行时报错由用户重选。产物依据不含模型字段，改写不改变任何已登记
产物的时效。
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from lib.artifacts.artifact_manifest import MANIFEST_FILENAME
from lib.artifacts.formal_write import project_metadata_lock
from lib.config.model_setting_keys import PROJECT_MODEL_SETTING_KEYS
from lib.infra.json_io import atomic_write_json
from lib.project.project_migration_report import ArtifactBackfillOutcome
from lib.project.project_migrations.backups import ensure_versioned_backup
from lib.project.project_migrations.content_digest_backfill import backfill_content_digests
from lib.project.project_migrations.input_gap_backfill import backfill_input_gap_artifacts
from lib.project.project_schema import parse_project_schema_version

TARGET_SCHEMA_VERSION = 18
_FROM_VERSION = TARGET_SCHEMA_VERSION - 1
_REMOVED_FIELD = "agent_turn"

_RETIRED_MODEL_REFERENCES: dict[str, str] = {
    "gemini-aistudio/gemini-3.1-flash-lite-preview": "gemini-aistudio/gemini-3.1-flash-lite",
    "gemini-vertex/gemini-3.1-flash-lite-preview": "gemini-vertex/gemini-3.1-flash-lite",
    "ark/doubao-seed-2-0-lite-260215": "ark/doubao-seed-2-1-lite-260915",
    "ark/doubao-seed-2-0-mini-260215": "ark/doubao-seed-2-0-mini-260428",
    "grok/grok-4-1-fast-reasoning": "grok/grok-4.3",
    "grok/grok-4-1-fast-non-reasoning": "grok/grok-4.3",
    "gemini-aistudio/gemini-3-pro-image-preview": "gemini-aistudio/gemini-3-pro-image",
    "gemini-aistudio/gemini-3.1-flash-image-preview": "gemini-aistudio/gemini-3.1-flash-image",
    "gemini-vertex/gemini-3-pro-image-preview": "gemini-vertex/gemini-3-pro-image",
    "gemini-vertex/gemini-3.1-flash-image-preview": "gemini-vertex/gemini-3.1-flash-image",
}


def _is_real_dir(path: Path) -> bool:
    return not path.is_symlink() and not path.is_junction() and path.is_dir()


def _episode_dirs(project_dir: Path) -> Iterator[Path]:
    """``edit_timelines/episode_*`` directories. Symlinks and junctions aren't followed, so files outside the project
    aren't rewritten.
    """

    root = Path(project_dir) / "edit_timelines"
    if not _is_real_dir(root):
        return
    yield from (directory for directory in sorted(root.glob("episode_*")) if _is_real_dir(directory))


def _timeline_names(directory: Path) -> set[str]:
    return {path.name for path in directory.glob("*.json") if not path.is_symlink() and path.is_file()}


def timeline_files(project_dir: Path) -> Iterator[Path]:
    """All edit timeline files in the project: ``edit_timelines/episode_*/*.json``, excluding symlinks."""

    for directory in _episode_dirs(project_dir):
        yield from (directory / name for name in sorted(_timeline_names(directory)))


def timeline_backup_sources(project_dir: Path) -> Iterator[Path]:
    """Source paths of edit timeline backups: existing timeline files, plus timelines whose source file was deleted and
    only the backup remains.
    """

    for directory in _episode_dirs(project_dir):
        names = _timeline_names(directory)
        names.update(
            path.name.partition(".bak.v")[0] for path in directory.glob("*.json.bak.v*") if not path.is_symlink()
        )
        yield from (directory / name for name in sorted(names))


def migrate_timeline_dict(document: Mapping[str, Any]) -> dict[str, Any]:
    """Pure function: remove ``agent_turn`` from each revision. Idempotent; values with unrecognized structure are kept
    as-is.
    """

    migrated = dict(document)
    revisions = migrated.get("revisions")
    if isinstance(revisions, list):
        migrated["revisions"] = [
            {key: value for key, value in revision.items() if key != _REMOVED_FIELD}
            if isinstance(revision, dict)
            else revision
            for revision in revisions
        ]
    return migrated


def migrate_project_model_references(project: Mapping[str, Any]) -> dict[str, Any]:
    """Pure function: rewrite exact retired-model references in ``project.json`` model fields to their successor models.
    Idempotent; non-string dirty values are kept as-is.

    ``model_settings`` is keyed by ``provider/model`` (e.g. resolution of image models); the retired model's item moves
    to the successor model's key accordingly, otherwise after the rename lookups by the successor model would miss and
    silently fall back to the default resolution. If the successor model's key already has settings, those win and the
    old key is left as-is.
    """

    migrated = dict(project)
    for key in PROJECT_MODEL_SETTING_KEYS:
        value = migrated.get(key)
        if isinstance(value, str):
            migrated[key] = _RETIRED_MODEL_REFERENCES.get(value, value)
    model_settings = migrated.get("model_settings")
    if isinstance(model_settings, dict):
        renamed: dict[str, Any] = {}
        for key, entry in model_settings.items():
            successor = _RETIRED_MODEL_REFERENCES.get(key, key) if isinstance(key, str) else key
            if successor != key and successor not in model_settings:
                renamed[successor] = entry
            else:
                renamed[key] = entry
        migrated["model_settings"] = renamed
    return migrated


def migrate_v17_to_v18(project_dir: Path) -> ArtifactBackfillOutcome | None:
    """v17->v18 file-level migration. Atomic write file by file, schema bumped last; crash-retryable mid-way."""

    project_dir = Path(project_dir)
    project_file = project_dir / "project.json"
    if not project_file.is_file():
        return None
    with project_metadata_lock(project_dir):
        project = json.loads(project_file.read_bytes())
        if not isinstance(project, dict):
            raise ValueError("project.json 必须是对象")
        if parse_project_schema_version(project) >= TARGET_SCHEMA_VERSION:
            return None
        # Keep a backup of the manifest before rewriting (version records are backed up earlier by the gap back-registration);
        # the internal backups of the two back-fills are de-duplicated accordingly.
        ensure_versioned_backup(project_dir / MANIFEST_FILENAME, _FROM_VERSION)
        outcome = backfill_input_gap_artifacts(project_dir, project)
        backfill_content_digests(project_dir)
        for path in timeline_files(project_dir):
            try:
                document = json.loads(path.read_bytes())
            except ValueError:
                # Files that were already unreadable are left as-is and handled as unparseable when read, as usual.
                continue
            if not isinstance(document, dict):
                continue
            migrated = migrate_timeline_dict(document)
            if migrated != document:
                ensure_versioned_backup(path, _FROM_VERSION)
                atomic_write_json(path, migrated)
        atomic_write_json(
            project_file, {**migrate_project_model_references(project), "schema_version": TARGET_SCHEMA_VERSION}
        )
    return outcome


__all__ = [
    "TARGET_SCHEMA_VERSION",
    "migrate_project_model_references",
    "migrate_timeline_dict",
    "migrate_v17_to_v18",
    "timeline_backup_sources",
    "timeline_files",
]
