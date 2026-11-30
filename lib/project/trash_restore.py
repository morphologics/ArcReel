"""Restore pipeline: deletion records with a structure snapshot are restored only through this one path
(``docs/adr/0107``).

1. In a temporary directory under the project trash directory, lay out the record's structure snapshot and the
   deleted files as a temporary project;
2. run the source encoding migration and the project migration chain (the same two steps as archive import; a no-op
   when the schema is the same). Archive import's tree repair, data validation and import activation target a
   complete project and would raise false alarms on a temporary project missing the other media, so they are not
   run here;
3. by the object type's landing rules, take the object from the migrated temporary project by identity (not by its
   original path at deletion);
4. take the domain locks declared by the rule, then the project lock, re-check that the record still exists, add the
   object back into the current project by the landing rules, and back-fill registrations for added-back artifacts.
   On landing failure, the files newly created this time are removed and the record is kept as-is.

On migration failure, or when the object can't be taken from the migrated temporary project, it degrades (records
without deleted files don't degrade; the record is kept). Read/write faults (``OSError``, except missing files)
don't degrade: disk full, insufficient permissions etc. can be fixed and retried; the error is raised as-is and
the record kept. When degrading, deleted media and other files are added back at their post-migration paths (or as
of the moment of failure when migration failed mid-way), following the rules for file-only records (back to the
original path if free, otherwise as a historical version or under a new name); deleted structure files are not
added back and remain in the record, download only.

Project-level state produced by migrating the temporary project (such as the episode ID high-water mark) stays in
the temporary directory and is discarded with it: the landing rules only add the taken objects back into the
current project.

A new object type registers a take function in :func:`_rules` that returns a :class:`Restoration` describing the
landing.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lib.artifacts.formal_write import project_metadata_lock
from lib.infra.api_errors import BadRequestError, ConflictError
from lib.infra.data_root_layout import DataRootLayout
from lib.infra.json_io import atomic_write_json
from lib.infra.project_write_journal import is_history_database_name
from lib.project import project_trash
from lib.project.project_migrations.backups import is_migration_copy_name
from lib.project.project_migrations.runner import migrate_project_dir
from lib.project.project_trash import RestoredFile, RestoreResult, TrashRecord
from lib.script.source_loader.migration import migrate_project_source_encoding

__all__ = ["Landing", "Restoration", "RestoreBlocked", "TakeRule", "restore_structural"]

logger = logging.getLogger(__name__)

#: Migration steps may rewrite text files in place; files with these suffixes are copied into the temporary project,
#: the rest (media) are hard-linked to avoid copying large files.
_COPIED_SUFFIXES = frozenset({".json", ".md", ".txt"})


class RestoreBlocked(ConflictError):
    """The object can't be restored right now but can later (e.g. its episode is also in the project trash): when a take
    rule raises it, there's no degradation and the record is kept as-is.
    """


class Landing:
    """Files and directories newly created in the current project by one restore; :meth:`rollback` removes them and the
    current project returns to its pre-restore state. Never overwrites existing files.
    """

    def __init__(self, project_dir: Path) -> None:
        self.project_dir = project_dir
        self.restored: list[RestoredFile] = []
        self._created: list[Path] = []

    def free(self, rel: str) -> bool:
        target = self.project_dir / rel
        return not (target.exists() or target.is_symlink())

    def place(self, staged: Path, rel: str, *, original: str) -> None:
        """Move ``staged`` from the temporary project to ``rel`` in the current project; ``rel`` must be free."""
        target = self._target(rel)
        from lib.infra.project_write_journal import track_write

        track_write(target)
        os.replace(staged, target)
        self._done(target, rel, original)

    def write_json(self, rel: str, data: Any, *, original: str) -> None:
        target = self._target(rel)
        atomic_write_json(target, data)
        self._done(target, rel, original)

    def rollback(self) -> None:
        for path in reversed(self._created):
            if path.is_dir() and not path.is_symlink():
                # Remove newly created directories too: a leftover empty directory would make a retry treat it as an identity
                # conflict. Directories that something else wrote content into meanwhile are kept.
                with suppress(OSError):
                    # only delete directories newly created this time that are still empty
                    path.rmdir()  # hard-delete: rollback -- 只删本次新建且仍为空的目录
            else:
                # on restore landing failure remove the files newly created this time; the originals in the record are untouched
                path.unlink(missing_ok=True)

    def _target(self, rel: str) -> Path:
        project_trash.check_restore_target(self.project_dir, rel)
        target = self.project_dir / rel
        if not self.free(rel):
            raise FileExistsError(rel)
        missing = [parent for parent in target.parents if not parent.exists()]
        target.parent.mkdir(parents=True, exist_ok=True)
        self._created.extend(reversed(missing))
        return target

    def _done(self, target: Path, rel: str, original: str) -> None:
        self._created.append(target)
        self.restored.append(RestoredFile(original, rel))


@dataclass(frozen=True, slots=True)
class Restoration:
    """One object taken from the temporary project, to be added back into the current project.

    ``land`` runs within ``locks`` and the project lock, writes files via :class:`Landing`, does artifact back-fill
    last, and returns the added-back object descriptor (when the name or identity changed); if it raises, the files
    newly created this time are removed. ``after`` runs outside the locks after a successful landing (sending domain
    refresh signals, etc.).
    """

    land: Callable[[Landing], Mapping[str, Any] | None]
    locks: Callable[[], AbstractContextManager[object]] = nullcontext
    after: Callable[[], None] = field(default=lambda: None)


#: ``(current project dir, migrated temporary project dir, object descriptor) -> Restoration``; raises
#: ``trash_restore_failed`` when the object is no longer in the temporary project.
TakeRule = Callable[[Path, Path, Mapping[str, Any]], Restoration]


def _rules() -> Mapping[str, TakeRule]:
    # The take and landing rules for each object depend on this module's Landing / Restoration; a top-level import would
    # create a cycle.
    from lib.edit_timeline.trash import EDIT_TIMELINE_KIND, take_edit_timeline
    from lib.episode.episode_trash import EPISODE_KIND, take_episode
    from lib.episode.source_trash import SOURCE_FILE_KIND, take_source_file
    from lib.project import media_trash
    from lib.project.asset_trash import ASSET_DERIVATIVE_KIND, ASSET_KIND, take_asset, take_asset_derivative
    from lib.project.script_entry_trash import SCRIPT_ENTRY_KIND, take_script_entry
    from lib.script.planning_draft_trash import PLANNING_DRAFT_KIND, take_planning_draft

    return {
        EDIT_TIMELINE_KIND: take_edit_timeline,
        EPISODE_KIND: take_episode,
        media_trash.GRID_KIND: media_trash.take_grid,
        media_trash.END_FRAME_KIND: media_trash.take_end_frame,
        media_trash.REFERENCE_AUDIO_KIND: media_trash.take_reference_audio,
        SCRIPT_ENTRY_KIND: take_script_entry,
        SOURCE_FILE_KIND: take_source_file,
        PLANNING_DRAFT_KIND: take_planning_draft,
        ASSET_KIND: take_asset,
        ASSET_DERIVATIVE_KIND: take_asset_derivative,
    }


def restore_structural(project_dir: Path, record: TrashRecord) -> RestoreResult:
    """Add a deletion record with a structure snapshot back into ``project_dir`` through the pipeline; on success the
    record disappears; on degradation the record keeps only the structure files. The caller holds no locks.
    """
    rule = _rules().get(str(record.object.get("kind")))
    if rule is None:
        raise BadRequestError("trash_restore_unsupported")
    record_dir = project_trash.trash_dir(project_dir) / record.id
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=record_dir.parent) as tmp:
        # The temporary project is laid out in the data-root layout so landing rules can run domain flows in it with
        # ProjectManager (e.g. the rename cascade for an asset rename).
        staged = DataRootLayout(Path(tmp)).projects_dir / project_dir.name
        with project_metadata_lock(project_dir):
            _require_unchanged(project_dir, record)
            _stage(record_dir, staged)
        try:
            migrate_project_source_encoding(staged)
            migrate_project_dir(staged, restoring_snapshot=True)
            restoration = rule(project_dir, staged, record.object)
        except RestoreBlocked:
            raise
        except Exception as exc:
            if isinstance(exc, OSError) and not isinstance(exc, FileNotFoundError):
                # After a read/write fault is fixed, a retry can restore in the original structure; degrading would consume the
                # record and lose the structure. A missing file is permanent and a retry won't succeed, so it degrades as usual.
                raise
            if not record.files:
                # An object that exists only in the structure has nothing to add back after degradation, and consuming the record
                # would lose it: keep the record so it can be retried later.
                logger.warning("Deletion record %s cannot be restored with its original structure, keeping the record", record.id, exc_info=True)
                raise ConflictError("trash_restore_unsupported") from exc
            logger.warning("Deletion record %s cannot be restored with its original structure, falling back to restoring files only", record.id, exc_info=True)
            return _restore_files_only(project_dir, record, staged)
        landing = Landing(project_dir)
        with restoration.locks(), project_metadata_lock(project_dir):
            # The lock was released during migration: a concurrent restore or expiry cleanup may have taken the record, and
            # landing now would leave an object without a record.
            _require_unchanged(project_dir, record)
            try:
                landed = restoration.land(landing)
                project_trash.consume(project_dir, record.id)
            except BaseException:
                landing.rollback()
                raise
    restoration.after()
    return RestoreResult(landed or record.object, landing.restored)


def _restore_files_only(project_dir: Path, record: TrashRecord, staged: Path) -> RestoreResult:
    """Degradation: deleted non-structure files in the temporary project are added back at their current paths; the
    structure files in the record remain, download only.
    """
    files = [(staged / rel, rel) for rel in _non_structure_files(staged)]
    kept = tuple(rel for rel in record.files if project_trash.is_structure_file(rel))

    def settle() -> None:
        if kept:
            project_trash.keep_for_download(project_dir, record.id, kept)
        else:
            project_trash.consume(project_dir, record.id)

    with project_metadata_lock(project_dir):
        _require_unchanged(project_dir, record)
        restored = project_trash.land_files(project_dir, files, record.object, then=settle)
    return RestoreResult(record.object, restored, degraded=True, download_only=kept)


def _require_unchanged(project_dir: Path, record: TrashRecord) -> None:
    """The record still exists and is still as this restore read it; the caller holds the project lock. Raises
    ``trash_record_not_found`` when it's gone.
    """
    if project_trash.require_record(project_dir, record.id) != record:
        raise ConflictError("trash_restore_download_only", id=record.id)


def _non_structure_files(staged: Path) -> list[str]:
    """Non-structure files in the temporary project: the structure snapshot only holds structure files, so these are all
    deleted files from the record (possibly moved by migration steps).

    Excludes hidden files such as the private area and migration records at the project root, migration backups and
    symlinks.
    """
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(staged):
        top = Path(dirpath) == staged
        dirnames[:] = sorted(
            name for name in dirnames if not (top and name.startswith(".")) and not is_migration_copy_name(name)
        )
        for name in sorted(filenames):
            path = Path(dirpath) / name
            rel = path.relative_to(staged).as_posix()
            if (
                (top and name.startswith("."))
                or (path.parent == staged / "versions" and is_history_database_name(name))
                or is_migration_copy_name(name)
                or path.is_symlink()
                or not path.is_file()
                or project_trash.is_structure_file(rel)
            ):
                continue
            found.append(rel)
    return found


def _stage(record_dir: Path, staged: Path) -> None:
    snapshot = record_dir / project_trash.SNAPSHOT_DIRNAME
    if snapshot.is_dir():
        shutil.copytree(snapshot, staged, symlinks=True, dirs_exist_ok=True)
    shutil.copytree(
        record_dir / project_trash.FILES_DIRNAME, staged, symlinks=True, dirs_exist_ok=True, copy_function=_link_or_copy
    )


def _link_or_copy(source: str, target: str) -> None:
    if Path(source).suffix.lower() not in _COPIED_SUFFIXES:
        try:
            os.link(source, target)
            return
        except OSError:
            pass
    shutil.copy2(source, target)
