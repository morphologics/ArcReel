"""Deleted projects: projects deleted as a whole that can still be restored (``docs/adr/0107``).

Project deletion and overwrite import move the whole project directory (together with its project trash) to
``deleted_projects/<tombstone name>/`` under the data root. The directory name is the tombstone name the database
records were re-pointed to (``lib.db.repositories.project_records``), and restore uses it to point the records
back. Kept for 30 days from deletion; restore moves it back into the projects directory as a whole, adding a
suffix if the original name is taken, then runs the same migration chain as at startup.

Both restore and permanent deletion first rename the directory as a whole; whoever renames first wins, the other
gets "not found", so a half-deleted project is never moved back.

This is where deleted projects are actually deleted; the hard-delete check in ``scripts/audit_conventions.py``
exempts this module.
"""

from __future__ import annotations

import json
import logging
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lib.db.repositories.project_records import parse_deleted_project_name
from lib.infra.api_errors import NotFoundError
from lib.infra.data_root_layout import PROJECT_FILENAME, DataRootLayout
from lib.project.project_manager import project_names_lock
from lib.project.project_migrations.runner import RecordedEpisodeIds, migrate_project_with_verdict
from lib.project.project_migrations.staged_swap import tree_size
from lib.project.project_trash import RETENTION
from lib.script.source_loader.migration import migrate_project_source_encoding_once

logger = logging.getLogger(__name__)

__all__ = [
    "RETENTION",
    "DeletedProject",
    "list_entries",
    "migrate_restored",
    "move_in",
    "move_out",
    "purge",
    "purge_expired",
]

_PURGING_PREFIX = ".purging-"


@dataclass(frozen=True, slots=True)
class DeletedProject:
    """A deleted project. ``id`` is its tombstone name, ``name`` the project name before deletion, ``size`` the bytes
    used by the directory.
    """

    id: str
    name: str
    title: str
    deleted_at: datetime
    size: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "title": self.title,
            "deleted_at": self.deleted_at.isoformat(),
            "expires_at": (self.deleted_at + RETENTION).isoformat(),
            "size": self.size,
        }


def move_in(layout: DataRootLayout, project_dir: Path, tombstone: str) -> Path:
    """Move ``project_dir`` as a whole into deleted project ``tombstone`` and return its new location; error if a
    deleted project with the same name already exists.
    """
    target = layout.deleted_projects_dir / tombstone
    layout.deleted_projects_dir.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise FileExistsError(target)
    # If the rename fails (e.g. files in the project still open on Windows), re-raise as-is; the caller rolls back the
    # records and the project stays in place.
    project_dir.rename(target)
    return target


def move_back(layout: DataRootLayout, project_dir: Path, tombstone: str) -> None:
    """Undo :func:`move_in`: when the records could not be committed, move deleted project ``tombstone`` back to
    ``project_dir``; does nothing if it was never moved.
    """
    moved = layout.deleted_projects_dir / tombstone
    if moved.is_dir() and not (project_dir.exists() or project_dir.is_symlink()):
        moved.rename(project_dir)


def list_entries(layout: DataRootLayout) -> list[DeletedProject]:
    """All deleted projects, most recently deleted first.

    Walks each project directory to compute disk usage, which is blocking disk I/O: async callers run it in a thread.
    """
    try:
        children = list(layout.deleted_projects_dir.iterdir())
    except FileNotFoundError:
        return []
    entries: list[DeletedProject] = []
    for child in children:
        parsed = parse_deleted_project_name(child.name)
        if parsed is None or child.is_symlink() or not child.is_dir():
            continue
        name, deleted_at = parsed
        entries.append(
            DeletedProject(
                id=child.name,
                name=name,
                title=_title(child) or name,
                deleted_at=deleted_at,
                size=tree_size(child),
            )
        )
    return sorted(entries, key=lambda entry: (entry.deleted_at, entry.id), reverse=True)


def move_out(layout: DataRootLayout, entry_id: str) -> Path:
    """Move a deleted project back into the projects directory as a whole and return the restored project directory:
    keep the original name if free, otherwise add a ``-2``, ``-3`` suffix.
    """
    source, name = _require(layout, entry_id)
    suffix = 1
    while True:
        candidate = name if suffix == 1 else f"{name}-{suffix}"
        suffix += 1
        target = layout.projects_dir / candidate
        # exists() on a case-insensitive disk also recognizes existing projects that differ only in case.
        if target.exists() or target.is_symlink():
            continue
        with project_names_lock(layout):
            if target.exists() or target.is_symlink():
                continue
            try:
                return source.rename(target)
            except FileNotFoundError as exc:
                raise NotFoundError("deleted_project_not_found", id=entry_id) from exc


def migrate_restored(project_dir: Path, *, recorded_episode_ids: RecordedEpisodeIds | None = None) -> None:
    """Run the startup migration chain on a restored project: source encoding migration, then upgrade to the current
    schema.

    As at startup, migration failure is not raised: the verdict is stored beside the project, generation entry points
    refuse work based on it, and the UI shows that migration failed.
    """
    migrate_project_source_encoding_once(project_dir)
    migrate_project_with_verdict(project_dir, recorded_episode_ids=recorded_episode_ids)


def purge(layout: DataRootLayout, entry_id: str) -> None:
    """Permanently delete a deleted project."""
    source, _name = _require(layout, entry_id)
    claimed = layout.deleted_projects_dir / f"{_PURGING_PREFIX}{entry_id}"
    try:
        source.rename(claimed)
    except FileNotFoundError as exc:
        raise NotFoundError("deleted_project_not_found", id=entry_id) from exc
    shutil.rmtree(claimed)


def purge_expired(layout: DataRootLayout, *, now: datetime | None = None) -> list[str]:
    """彻底删除超过保留期的已删除项目，返回删除的墓碑名；顺带清掉上次中断的彻底删除留下的目录。"""
    cutoff = (now or datetime.now(UTC)) - RETENTION
    purged: list[str] = []
    for entry in list_entries(layout):
        if entry.deleted_at > cutoff:
            continue
        try:
            purge(layout, entry.id)
            purged.append(entry.id)
        except NotFoundError:
            continue
    for leftover in layout.deleted_projects_dir.glob(f"{_PURGING_PREFIX}*"):
        shutil.rmtree(leftover, ignore_errors=True)
    return purged


def _require(layout: DataRootLayout, entry_id: str) -> tuple[Path, str]:
    """A deleted project's directory and its name before deletion; ``entry_id`` is joined into the path only if it is a
    tombstone name, so it can't build any other location under the data root.
    """
    parsed = parse_deleted_project_name(entry_id)
    path = layout.deleted_projects_dir / entry_id
    if parsed is None or path.is_symlink() or not path.is_dir():
        raise NotFoundError("deleted_project_not_found", id=entry_id)
    return path, parsed[0]


def _title(project_dir: Path) -> str | None:
    try:
        title = json.loads((project_dir / PROJECT_FILENAME).read_text(encoding="utf-8")).get("title")
    except (OSError, ValueError, AttributeError):
        return None
    return title if isinstance(title, str) and title.strip() else None
