"""Project activity ledger: business write paths record the current time after writing to disk.

The project lobby's recent-activity time reads the latest of the ledger, `metadata.updated_at` and the content
files' modification times (`server.services.project.project_activity`). The ledger covers writes those two
sources cannot see: rewrites of JSON such as drafts and script plans (a JSON file's mtime can't tell business
writes from migration rewrites, so it isn't counted), and deletions (deleting the newest file makes the mtime go
backwards).

The ledger is `.last_activity` in the project root; its content is just one timezone-aware ISO 8601 timestamp.
Dot-files are excluded from content scans and archive export; project structure migration, artifact
back-registration and config sync do not record activity, so they don't advance the activity time.

A failure to record is only logged: the business write is already on disk, and failing to write the activity
time should not make that write fail.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

from lib.infra.json_io import atomic_write_bytes

logger = logging.getLogger(__name__)

ACTIVITY_FILENAME = ".last_activity"


def record_project_activity(project_dir: Path) -> None:
    """Record the current time as the project's most recent activity time (atomic full overwrite)."""
    stamp = datetime.now(UTC).isoformat()
    try:
        atomic_write_bytes(project_dir / ACTIVITY_FILENAME, stamp.encode("utf-8"), journal=False)
    except OSError as exc:
        logger.warning("Failed to record project activity time dir=%s err=%s", project_dir, exc)


def recorded_project_activity(project_dir: Path) -> datetime | None:
    """Most recent activity time in the ledger (UTC); None when there is no ledger or its content can't be parsed."""
    try:
        raw = (project_dir / ACTIVITY_FILENAME).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


__all__ = ["ACTIVITY_FILENAME", "record_project_activity", "recorded_project_activity"]
