"""Project trash: the single exit for every deletion within a project (``docs/adr/0107``).

Only these operations are exposed: :func:`record_deletion` records a deletion, :func:`list_records` lists,
:func:`restore` restores, :func:`purge` permanently deletes, :func:`empty` empties, :func:`purge_expired` cleans
up expired records. A deletion record is ``<project>/.arcreel/trash/<record ID>/``: ``record.json`` holds the
object descriptor, deleted files, schema version, deletion time, initiator and bytes used; deleted files are placed
under ``files/`` at their original relative paths; a structural deletion additionally copies the project's
pre-deletion structure files (:func:`structure_files`) under ``snapshot/`` at their original relative paths, which
the pipeline in :mod:`lib.project.trash_restore` handles on restore. After a degraded restore by the pipeline, the
record keeps only the structure files that couldn't be added back and becomes a download-only record
(``download_only``). The directory is in the project's private area, so it isn't archived, isn't data-validated
and isn't listed by the file view; when a deleted project is moved as a whole, it goes along with the project.

This is where project data is actually deleted; the hard-delete check in ``scripts/audit_conventions.py`` exempts
this module.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Literal

from lib.agent.agent_memory_paths import ARCREEL_DIRNAME
from lib.artifacts.formal_write import project_metadata_lock
from lib.artifacts.version_manager import VersionManager
from lib.episode.episode_ledger import SOURCE_TEXT_SUFFIXES
from lib.infra.api_errors import ConflictError, NotFoundError
from lib.infra.json_io import atomic_write_bytes, atomic_write_json
from lib.infra.project_write_journal import active_journal, track_write
from lib.project.project_change_hints import (
    emit_project_change_batch,
    emit_project_change_hint,
    get_project_change_source,
)
from lib.project.project_schema import CURRENT_PROJECT_SCHEMA_VERSION
from lib.project.resource_paths import resource_of_path, resource_relative_path

__all__ = [
    "FILES_DIRNAME",
    "RETENTION",
    "SCRIPT_ENTRY_KIND",
    "SCRIPT_OVERWRITE_KIND",
    "SNAPSHOT_DIRNAME",
    "TRASH_DIRNAME",
    "TRASH_ENTITY_TYPE",
    "RestoreResult",
    "RestoredFile",
    "TrashRecord",
    "archived_remote_file",
    "empty",
    "is_structure_file",
    "keep_for_download",
    "land_files",
    "list_records",
    "open_record_file",
    "purge",
    "purge_expired",
    "record_deletion",
    "restore",
    "structure_files",
    "trash_dir",
    "withdraw",
]

TRASH_DIRNAME = "trash"
RETENTION = timedelta(days=30)
#: Format version of the deletion record itself; unrelated to the project schema version (``schema_version``).
RECORD_FORMAT = 1

_RECORD_FILE = "record.json"
FILES_DIRNAME = "files"
SNAPSHOT_DIRNAME = "snapshot"
SCRIPT_ENTRY_KIND = "script_entry"
SCRIPT_OVERWRITE_KIND = "script_overwrite"
_RECORD_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")

Origin = Literal["user", "agent", "migration"]

#: Project change entry for trash changes: like task terminal states and billing settlement it is a refresh signal,
#: not a notification or focus target.
TRASH_ENTITY_TYPE = "trash"


def trash_dir(project_dir: Path) -> Path:
    return project_dir / ARCREEL_DIRNAME / TRASH_DIRNAME


@dataclass(frozen=True, slots=True)
class TrashRecord:
    """One deletion record. ``object`` is the object descriptor, containing at least ``kind``; ``files`` are the deleted
    files' project-relative paths before deletion.
    """

    id: str
    object: Mapping[str, Any]
    files: tuple[str, ...]
    schema_version: int
    deleted_at: datetime
    origin: Origin
    size: int
    has_snapshot: bool = False
    download_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "object": dict(self.object),
            "files": list(self.files),
            "schema_version": self.schema_version,
            "deleted_at": self.deleted_at.isoformat(),
            "origin": self.origin,
            "size": self.size,
            "has_snapshot": self.has_snapshot,
            "download_only": self.download_only,
        }


@dataclass(frozen=True, slots=True)
class RestoredFile:
    """Where one restored file landed: when ``as_history`` is true it became a historical version of ``resource``."""

    original: str
    path: str
    as_history: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"original": self.original, "path": self.path, "as_history": self.as_history}


@dataclass(frozen=True, slots=True)
class RestoreResult:
    """Result of one restore. ``object`` is the added-back object descriptor (differs from the record's when the name or
    ID changed).

    When ``degraded`` is true the object couldn't be restored in its original structure and only its files were added
    back; ``download_only`` are the structure files left in the record, download only.
    """

    object: Mapping[str, Any]
    restored: list[RestoredFile]
    degraded: bool = False
    download_only: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "object": dict(self.object),
            "restored": [item.to_dict() for item in self.restored],
            "degraded": self.degraded,
            "download_only": list(self.download_only),
        }


#: Single files captured by the structure snapshot: ``project.json``, the artifact manifest and the version history
#: record.
_STRUCTURE_FILES = ("project.json", ".arcreel_artifacts.json", "versions/versions.json")
#: Directories captured by the structure snapshot and the file suffixes within them: scripts, planning drafts, edit
#: timelines and source text.
_STRUCTURE_TREES: Mapping[str, frozenset[str]] = {
    "scripts": frozenset({".json"}),
    "drafts": frozenset({".json", ".md", ".txt"}),
    "edit_timelines": frozenset({".json"}),
    "source": frozenset(SOURCE_TEXT_SUFFIXES),
}


def is_structure_file(rel: str) -> bool:
    """Whether project-relative POSIX path ``rel`` is a structure file (same basis as :func:`structure_files`)."""
    if rel in _STRUCTURE_FILES:
        return True
    top, *rest = rel.split("/")
    suffixes = _STRUCTURE_TREES.get(top)
    return (
        suffixes is not None
        and bool(rest)
        and not any(part.startswith(".") for part in rest)
        and PurePosixPath(rel).suffix.lower() in suffixes
    )


def structure_files(project_dir: Path) -> list[str]:
    """The project's current structure files (project-relative POSIX paths): the content of a structure snapshot,
    excluding other media.

    Only regular files, without following symlinks; locks and hidden files starting with ``.`` are excluded.
    """
    found = [rel for rel in _STRUCTURE_FILES if _is_plain_file(project_dir / rel)]
    for top, suffixes in _STRUCTURE_TREES.items():
        root = project_dir / top
        if root.is_symlink() or not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(name for name in dirnames if not name.startswith("."))
            for name in sorted(filenames):
                path = Path(dirpath) / name
                if not name.startswith(".") and path.suffix.lower() in suffixes and _is_plain_file(path):
                    found.append(path.relative_to(project_dir).as_posix())
    return found


def _store_snapshot(
    project_dir: Path,
    destination: Path,
    deleted: Sequence[str],
    before: Mapping[str, bytes],
    shared: dict[str, Path] | None,
) -> int:
    """A script replacement can link the immutable copies made for the first removed entry."""
    names = shared.keys() if shared else structure_files(project_dir)
    members = sorted(rel for rel in set(names).union(before).difference(deleted) if is_structure_file(rel))
    journal = active_journal(project_dir)
    if journal:
        journal.track_new_files(destination, members)
    size = 0
    for rel in members:
        target = destination / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if rel in before:
            target.write_bytes(before[rel])
        elif shared is not None and rel in shared:
            try:
                os.link(shared[rel], target)
            except OSError:
                shutil.copy2(shared[rel], target)
        else:
            shutil.copy2(project_dir / rel, target)
            if shared is not None:
                shared[rel] = target
        size += target.stat().st_size
    return size


def record_deletion(
    project_dir: Path,
    obj: Mapping[str, Any],
    files: Sequence[str],
    *,
    snapshot: bool = False,
    notify: bool = True,
    origin: Origin | None = None,
    sources: Mapping[str, Path] | None = None,
    before: Mapping[str, bytes] | None = None,
    histories: Mapping | None = None,
    archived_bytes: Mapping[str, bytes] | None = None,
    remote_files: Sequence[str] = (),
    download_only: bool = False,
    shared_snapshot: dict[str, Path] | None = None,
) -> TrashRecord:
    """Move ``files`` (project-relative POSIX paths, must be regular files) into a new deletion record.

    The caller holds the project lock and has confirmed in the same critical section that these files may be deleted;
    the initiator is taken from the current change source. When ``snapshot`` is true, the pre-deletion structure files
    are first copied into the record (for structural deletion; deleted files themselves aren't copied twice), and on
    restore the object is taken from them by identity. When a file isn't actually at that path (e.g. a staged file of
    a generation result), ``sources`` gives its location, and the record still stores the original path. Structure
    files the caller already rewrote in the same critical section (e.g. ``project.json`` when deleting an episode)
    get their pre-deletion content from ``before``. The object of a structural deletion may have no deleted files (it
    exists only in the structure files). If moving any file fails, files already moved are moved back, leaving no
    half record; if committing fails after the record is created, withdraw it with :func:`withdraw`.
    """
    if "kind" not in obj or not (files or snapshot or archived_bytes):
        raise ValueError("A deletion record needs an object kind and at least one deleted file")
    record_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}"
    record_dir = trash_dir(project_dir) / record_id
    stored = record_dir / FILES_DIRNAME
    moved: list[tuple[Path, Path]] = []
    try:
        size = 0
        # a structural deletion without deleted files also has this directory: the restore pipeline lays out from here
        stored.mkdir(parents=True)
        if snapshot:
            store = VersionManager(project_dir).sqlite
            if store.path.is_file():
                before = dict(before or {})
                before["versions/versions.json"] = json.dumps(histories or {}).encode()
            size += _store_snapshot(project_dir, record_dir / SNAPSHOT_DIRNAME, files, before or {}, shared_snapshot)
        moves: list[tuple[Path, Path]] = []
        for rel in files:
            rel = _checked_rel(rel)
            source = (sources or {}).get(rel) or project_dir / rel
            if source.is_symlink() or not source.is_file():
                raise FileNotFoundError(rel)
            target = stored / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            size += source.stat().st_size
            moves.append((source, target))
        if moves:
            track_write(*(path for move in moves for path in move))
        for source, target in moves:
            os.replace(source, target)
            moved.append((target, source))
        for rel, data in (archived_bytes or {}).items():
            target = stored / _checked_rel(rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(target, data)
            size += len(data)
        record = TrashRecord(
            id=record_id,
            object=dict(obj),
            files=tuple(dict.fromkeys([*files, *(archived_bytes or {}), *remote_files])),
            download_only=download_only,
            schema_version=CURRENT_PROJECT_SCHEMA_VERSION,
            deleted_at=datetime.now(UTC),
            origin=origin or ("user" if get_project_change_source() == "webui" else "agent"),
            size=size,
            has_snapshot=snapshot,
        )
        # record.json is written last: a directory without it isn't a record and is skipped when listing.
        atomic_write_json(record_dir / _RECORD_FILE, {"format": RECORD_FORMAT, **record.to_dict()})
    except BaseException:
        for target, source in reversed(moved):
            source.parent.mkdir(parents=True, exist_ok=True)
            os.replace(target, source)
        shutil.rmtree(record_dir, ignore_errors=True)
        raise
    if notify:
        _notify(project_dir)
    return record


def _track_tree(project_dir: Path, directory: Path) -> None:
    if active_journal(project_dir) is None or not directory.is_dir():
        return
    for path in directory.rglob("*"):
        if path.is_file():
            track_write(path)


def withdraw(project_dir: Path, record_id: str, *, moved_files: Sequence[str] | None = None) -> None:
    """Withdraw a deletion record just created in the same critical section: deleted files move back and the record
    disappears. Used as compensation when committing a deletion fails; the caller holds the project lock.
    """
    record = require_record(project_dir, record_id)
    record_dir = trash_dir(project_dir) / record.id
    for rel in record.files if moved_files is None else moved_files:
        source = record_dir / FILES_DIRNAME / rel
        target = project_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        track_write(source, target)
        os.replace(source, target)
    _track_tree(project_dir, record_dir)
    shutil.rmtree(record_dir)
    _notify(project_dir)


def list_records(project_dir: Path) -> list[TrashRecord]:
    """All deletion records, newest deletions first. Unreadable records are skipped."""
    root = trash_dir(project_dir)
    if not root.is_dir():
        return []
    records = [record for entry in root.iterdir() if (record := _load(entry)) is not None]
    return sorted(records, key=lambda record: record.deleted_at, reverse=True)


def restore(project_dir: Path, record_id: str) -> RestoreResult:
    """Add a deletion record back into the project; on success the record disappears; on failure both project and record
    stay as before the restore.

    Records with a structure snapshot go through the restore pipeline (:mod:`lib.project.trash_restore`), degrading to
    adding back only the files when the object can't be restored in its original structure. File-only records are
    added back by the rules of :func:`land_files`. Download-only records can't be restored.
    """
    record = require_record(project_dir, record_id)
    if record.download_only:
        raise ConflictError("trash_restore_download_only", id=record.id)
    if record.has_snapshot:
        # The restore pipeline depends on domain modules through each object's landing rules; a top-level import would
        # create a cycle.
        from lib.project.trash_restore import restore_structural

        result = restore_structural(project_dir, record)
        _notify(project_dir)
        return result
    with project_metadata_lock(project_dir):
        record = require_record(project_dir, record_id)
        record_dir = trash_dir(project_dir) / record.id
        restored = land_files(
            project_dir,
            [(record_dir / FILES_DIRNAME / rel, rel) for rel in record.files],
            record.object,
            then=lambda: consume(project_dir, record_id),
        )
    _notify(project_dir)
    return RestoreResult(record.object, restored)


def land_files(
    project_dir: Path, files: Sequence[tuple[Path, str]], obj: Mapping[str, Any], *, then: Callable[[], None]
) -> list[RestoredFile]:
    """Add ``(file to add back, project-relative path)`` pairs back into the project one by one, then run ``then`` after
    all succeed; the caller holds the project lock.

    Back to the original path if free; if a file is already at the original path and it is some resource's current
    file, add it back as a historical version of that resource, otherwise use a new file name. Never overwrites
    existing files. If any step fails, files already landed are moved back and the project returns to its state before
    adding back.
    """
    for _source, rel in files:
        check_restore_target(project_dir, rel)
    moved: list[tuple[Path, Path]] = []
    with VersionManager(project_dir).history_transaction():
        try:
            restored = [_land_file(project_dir, source, rel, obj, moved) for source, rel in files]
            then()
        except BaseException:
            for source, target in reversed(moved):
                os.replace(target, source)
            raise
    return restored


def keep_for_download(project_dir: Path, record_id: str, files: Sequence[str]) -> None:
    """After a degraded restore, change the record to contain only ``files`` (the structure files in the record), download
    only; the caller holds the project lock.
    """
    record = require_record(project_dir, record_id)
    record_dir = trash_dir(project_dir) / record.id
    stored = record_dir / FILES_DIRNAME
    kept = replace(
        record,
        files=tuple(files),
        size=sum((stored / rel).stat().st_size for rel in files),
        has_snapshot=False,
        download_only=True,
    )
    # record.json is changed first: if cleanup is interrupted afterwards, the record still lists only the remaining
    # files.
    atomic_write_json(record_dir / _RECORD_FILE, {"format": RECORD_FORMAT, **kept.to_dict()})
    snapshot_dir = record_dir / SNAPSHOT_DIRNAME
    _track_tree(project_dir, snapshot_dir)
    shutil.rmtree(snapshot_dir, ignore_errors=True)
    for rel in record.files:
        if rel not in kept.files:
            removed = stored / rel
            track_write(removed)
            removed.unlink(missing_ok=True)


def open_record_file(project_dir: Path, record_id: str, rel: str) -> tuple[BinaryIO, os.stat_result]:
    """Open one deleted file in a record without following symlinks, for download; the caller closes the handle."""
    from lib.project.file_view import open_project_file

    record = require_record(project_dir, record_id)
    if rel not in record.files:
        raise NotFoundError("file_not_found", path=rel)
    try:
        return open_project_file(trash_dir(project_dir) / record.id / FILES_DIRNAME, rel)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise NotFoundError("file_not_found", path=rel) from exc


def archived_remote_file(project_dir: Path, record_id: str, rel: str):
    """覆盖剧本记录里的远端素材在本地缓存已逐出时，返回其归档版本记录里的远端定位。"""
    record = require_record(project_dir, record_id)
    if record.object.get("kind") != SCRIPT_OVERWRITE_KIND or rel not in record.files:
        return None
    with open_record_file(project_dir, record_id, "versions/versions.json")[0] as history:
        from lib.material.work_files import archived_remote_files

        return archived_remote_files(json.load(history)).get(rel)


def consume(project_dir: Path, record_id: str) -> None:
    """Delete the record after the restore pipeline lands successfully; the caller holds the project lock. Raises
    ``trash_record_not_found`` when a concurrent restore or cleanup already took the record.
    """
    directory = trash_dir(project_dir) / require_record(project_dir, record_id).id
    _track_tree(project_dir, directory)
    shutil.rmtree(directory)


def purge(project_dir: Path, record_id: str) -> None:
    """Permanently delete one record."""
    with project_metadata_lock(project_dir):
        record = require_record(project_dir, record_id)
        shutil.rmtree(trash_dir(project_dir) / record.id)
    _notify(project_dir)


def empty(project_dir: Path) -> int:
    """Empty the project trash and return the number of records deleted."""
    with project_metadata_lock(project_dir):
        records = list_records(project_dir)
        shutil.rmtree(trash_dir(project_dir), ignore_errors=True)
    _notify(project_dir)
    return len(records)


def purge_expired(project_dir: Path, *, now: datetime | None = None) -> int:
    """Purge records whose deletion time is older than the retention period; return the number purged."""
    if not trash_dir(project_dir).is_dir():
        return 0
    cutoff = (now or datetime.now(UTC)) - RETENTION
    with project_metadata_lock(project_dir):
        expired = [record for record in list_records(project_dir) if record.deleted_at <= cutoff]
        for record in expired:
            shutil.rmtree(trash_dir(project_dir) / record.id)
    if expired:
        _notify(project_dir)
    return len(expired)


def _notify(project_dir: Path) -> None:
    """Broadcast the trash change, first sending one hint with the same source for the project files deleted or added
    back.

    This batch describes only the trash itself; project changes caused by deleted files (drafts disappearing,
    registration changes) are found by the event service's disk rescan or polling, with the source settled from hints
    that arrived before the disk read. The hint must arrive before this batch, otherwise a web-client deletion would be
    rescanned as an external change.
    """
    emit_project_change_hint(project_dir.name)
    change = {"entity_type": TRASH_ENTITY_TYPE, "action": "updated", "entity_id": "trash", "label": "trash"}
    emit_project_change_batch(project_dir.name, [{**change, "focus": None, "important": False}])


def _checked_rel(rel: str) -> str:
    path = PurePosixPath(rel)
    if not rel or "\\" in rel or path.is_absolute() or any(part in {"", ".", ".."} for part in rel.split("/")):
        raise ValueError(f"Invalid project-relative path: {rel!r}")
    return rel


def _load(record_dir: Path) -> TrashRecord | None:
    if not _RECORD_ID_RE.match(record_dir.name) or record_dir.is_symlink():
        return None
    try:
        data = json.loads((record_dir / _RECORD_FILE).read_text(encoding="utf-8"))
        return TrashRecord(
            id=record_dir.name,
            object=data["object"],
            files=tuple(_checked_rel(rel) for rel in data["files"]),
            schema_version=int(data["schema_version"]),
            deleted_at=datetime.fromisoformat(data["deleted_at"]),
            origin=data["origin"],
            size=int(data["size"]),
            has_snapshot=bool(data.get("has_snapshot", False)),
            download_only=bool(data.get("download_only", False)),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def require_record(project_dir: Path, record_id: str) -> TrashRecord:
    """Read one deletion record by ID; raise ``trash_record_not_found`` when it doesn't exist."""
    record = _load(trash_dir(project_dir) / record_id) if _RECORD_ID_RE.match(record_id) else None
    if record is None:
        raise NotFoundError("trash_record_not_found", id=record_id)
    return record


def _is_plain_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def check_restore_target(project_dir: Path, rel: str) -> None:
    """Directories along the restore destination ``rel`` must not be symlinks, otherwise raise
    ``trash_restore_target_blocked``.
    """
    target = project_dir / rel
    if any(parent.is_symlink() for parent in target.parents if parent.is_relative_to(project_dir)):
        # Someone replaced a directory along the path with a symlink after deletion: don't follow it and write elsewhere.
        raise ConflictError("trash_restore_target_blocked", path=rel)


def _land_file(
    project_dir: Path, stored: Path, rel: str, obj: Mapping[str, Any], moved: list[tuple[Path, Path]]
) -> RestoredFile:
    """Add back one file; the ``(location in record, destination)`` moved out of the record is appended to ``moved`` so it
    can be moved back on failure.
    """
    target = project_dir / rel
    if obj.get("kind") == "version" and obj.get("resource_type") in VersionManager.RESOURCE_TYPES:
        # A deleted historical version is re-registered in version history: only putting the snapshot back at its original
        # path wouldn't put it in version history.
        resource_type, resource_id = str(obj["resource_type"]), str(obj["resource_id"])
        path = VersionManager(project_dir).add_history_version(
            resource_type,
            resource_id,
            stored,
            current_file=project_dir / resource_relative_path(resource_type, resource_id),
            prompt=str(obj.get("prompt") or ""),
            metadata=obj["metadata"] if isinstance(obj.get("metadata"), dict) else None,
        )
        return RestoredFile(rel, path, as_history=True)
    if not (target.exists() or target.is_symlink()):
        target.parent.mkdir(parents=True, exist_ok=True)
        track_write(stored, target)
        os.replace(stored, target)
        moved.append((stored, target))
        return RestoredFile(rel, rel)
    resource = resource_of_path(rel)
    if resource is not None and target.is_file() and not target.is_symlink():
        path = VersionManager(project_dir).add_history_version(*resource, stored, current_file=target)
        return RestoredFile(rel, path, as_history=True)
    path = PurePosixPath(rel)
    for n in range(1, 1000):
        suffix = f" ({n}){path.suffix}"
        stem = path.stem
        if obj.get("kind") == "memory":
            # Memory storage depends on the trash; the file-name constraints are read at landing time to avoid a top-level
            # circular dependency.
            from lib.agent.agent_memory_store import FILENAME_MAX_LENGTH

            stem = stem[: FILENAME_MAX_LENGTH - len(suffix)]
        candidate = path.with_name(f"{stem}{suffix}").as_posix()
        if not ((project_dir / candidate).exists() or (project_dir / candidate).is_symlink()):
            track_write(stored, project_dir / candidate)
            os.replace(stored, project_dir / candidate)
            moved.append((stored, project_dir / candidate))
            return RestoredFile(rel, candidate)
    raise FileExistsError(rel)
