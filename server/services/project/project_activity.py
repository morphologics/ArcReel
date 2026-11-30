"""
Most recent activity time of a project (computed at read time).

The project lobby uses it to put recently worked-on projects first. The most recent modification moment is computed
from the project ledger and recognizable content, taking the latest of these sources:

1. Business timestamps in the ledger: `metadata.updated_at` of `project.json` and of each episode script. Business
   writes refresh them, and project structure migrations keep the original values when rewriting these JSON files,
   so the modification times of these JSON files are not used.
2. The project activity ledger (`lib.project.project_activity`): business writes of other JSON such as drafts,
   script plans and edit timelines, as well as deletions such as deleting memory or deleting an edit timeline, with
   the moment recorded by the write exit. When missing, only the other two kinds of sources are used.
3. Modification times of the other content files: source, generated images and videos, project memory, etc.

Excluded files do not represent the creator's activity but are rewritten wholesale during startup or background
flows; counting them would make every project "just updated" at the same time:

- Files and directories whose names start with `.`: locks, artifact manifests, migration reports, Agent config
  copies, etc. Project memory is counted separately, and the activity ledger is taken as source 2.
- All `.json` files: project and scripts take the business time of source 1, and business writes of other JSON take
  source 2; their modification times cannot distinguish business writes from migration rewrites, so they are not
  counted.
- Migration backups (file name contains `.bak`) and lock files (ending in `.lock`).
- `CLAUDE.md` in the project root: the embedded Agent's config is rewritten by the config sync at startup.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lib.agent.agent_memory_paths import project_memory_dir
from lib.infra.project_write_journal import is_history_database_name
from lib.project.project_activity import recorded_project_activity
from lib.project.project_migrations.backups import is_kept_copy_name

logger = logging.getLogger(__name__)

_PROFILE_SYNCED_ROOT_FILES = frozenset({"CLAUDE.md"})


def project_last_activity_at(
    project_dir: Path,
    project: Mapping[str, Any],
    scripts: Iterable[Mapping[str, Any]],
) -> datetime | None:
    """The moment (UTC) the project content was last modified; None when there is no usable time."""
    candidates = [stamp for stamp in (_metadata_updated_at(doc) for doc in (project, *scripts)) if stamp is not None]
    recorded = recorded_project_activity(project_dir)
    if recorded is not None:
        candidates.append(recorded)
    content_mtime = _latest_content_mtime(project_dir)
    if content_mtime is not None:
        candidates.append(datetime.fromtimestamp(content_mtime, UTC))
    return max(candidates, default=None)


def _metadata_updated_at(doc: Mapping[str, Any]) -> datetime | None:
    metadata = doc.get("metadata")
    raw = metadata.get("updated_at") if isinstance(metadata, Mapping) else None
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed.astimezone(UTC)


def _latest_content_mtime(project_dir: Path) -> float | None:
    latest: float | None = None
    pending = [(project_dir, True), (project_memory_dir(project_dir), False)]
    while pending:
        directory, is_root = pending.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError as exc:
            logger.debug("Failed to read project directory dir=%s err=%s", directory, exc)
            continue
        for entry in entries:
            if not _counts_as_content(entry.name, is_root=is_root):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    pending.append((Path(entry.path), False))
                elif entry.is_file(follow_symlinks=False):
                    mtime = entry.stat(follow_symlinks=False).st_mtime
                    latest = mtime if latest is None else max(latest, mtime)
            except OSError:
                continue
    return latest


def _counts_as_content(name: str, *, is_root: bool) -> bool:
    if name.startswith("."):
        return False
    if name.endswith((".json", ".lock")) or ".bak" in name or is_kept_copy_name(name) or is_history_database_name(name):
        return False
    return not (is_root and name in _PROFILE_SYNCED_ROOT_FILES)
