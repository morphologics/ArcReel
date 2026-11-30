"""
Version management module

Manages historical versions of storyboard images, videos, character sheets, scene asset sheets, prop asset sheets
and grid images.
Supports version backup, switching the current version, recording and querying.
"""

import json
import logging
import os
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, ClassVar, assert_never

import portalocker

from lib.artifacts.formal_write import formal_write_transaction, project_metadata_lock
from lib.artifacts.sqlite_history import ResourceBatch, SQLiteHistory
from lib.generation.generation_admission import generation_admission_lock_sync
from lib.infra.api_errors import BadRequestError, ConflictError, NotFoundError
from lib.infra.content_digest import sha256_file
from lib.infra.json_io import atomic_write_bytes, atomic_write_json
from lib.infra.path_safety import PathTraversalError, safe_join
from lib.infra.project_write_journal import active_journal, scratch_directory, track_write
from lib.infra.schema_guards import is_bool
from lib.material.storage import (
    CONTENT_DIGEST,
    CONTENT_VERSION_ID,
    STORAGE,
    ContentVersion,
    LocalLocator,
    LocalMaterialStorage,
    MaterialRef,
    ObjectLocator,
    PersistedContent,
    active_new_content_storage,
    new_content_version_id,
    verify_content,
)
from lib.project.asset_types import resolve_asset_key
from lib.project.project_activity import record_project_activity
from lib.project.resource_paths import RESOURCE_TYPES as _RESOURCE_TYPES
from lib.project.resource_paths import (
    resource_extension,
    resource_id_segments,
    version_snapshot_dir,
    version_snapshot_relative_path,
)
from lib.project.task_project_claim import ensure_task_project_claim

if TYPE_CHECKING:
    from lib.project.project_trash import TrashRecord

_LOCKS_GUARD = threading.Lock()
_LOCKS_BY_VERSIONS_FILE: dict[str, threading.RLock] = {}
_PREVIOUS_CURRENT_VERSION = "_previous_current_version"
MANUAL_UPLOAD_VERSION_SOURCE = "manual_upload"
VERSION_CONTENT_DIGEST = CONTENT_DIGEST
#: A storyboard image's / video's version record: the shot's editable prompt (``image_prompt`` / ``video_prompt``
#: as in the script) it was generated from, so making the version current can restore the prompt too.
SCRIPT_PROMPT_VERSION_FIELD = "script_prompt"
#: A generated version's exact link to the attempt that produced it (generation records, API G16): the queue task id
#: and the usage ledger call id (``api_calls.id``). Written on every version a queue task commits since 2026-11; older
#: versions (and direct, taskless generations) don't have them and are matched to their call by time
#: (``lib.artifacts.version_generation``). Video versions of reference-video / i2v tasks also carry the checkpoint's
#: ``execution_task_id``.
GENERATION_TASK_VERSION_FIELD = "generation_task_id"
GENERATION_CALL_VERSION_FIELD = "generation_call_id"
logger = logging.getLogger(__name__)


class UnmanagedSnapshotPathError(BadRequestError):
    """A version record points outside its typed history bucket; the operation is refused."""

    def __init__(self, resource_type: str) -> None:
        super().__init__("version_snapshot_path_unmanaged", resource_type=resource_type)


def _content_version_of(resource_type: str, resource_id: str, record: Mapping[str, Any]) -> ContentVersion:
    """把一条版本记录读成内容版本；``file`` 须已由调用方确认是受管快照路径。"""

    content_version_id = record.get(CONTENT_VERSION_ID)
    digest = record.get(CONTENT_DIGEST)
    return ContentVersion(
        material=MaterialRef(resource_type, resource_id),
        version=record["version"],
        id=content_version_id if isinstance(content_version_id, str) else None,
        digest=digest if isinstance(digest, str) else None,
        locator=LocalLocator(record["file"]),
        stored=ObjectLocator.from_record(record.get(STORAGE)),
    )


def verify_version_snapshot(resource_type: str, resource_id: str, record: Mapping[str, Any], snapshot: Path) -> None:
    """Check a version snapshot against its recorded content digest before the snapshot is used.

    shortcut: a record without a digest is used unverified. Every version write records one; the
    schema 18 migration backfilled selected video and audio versions, so the records lacking one are
    image versions written before content versions and older unselected media versions.
    ``VersionManager.ensure_content_version`` records it for one of them once it is referenced.
    """

    verify_content(_content_version_of(resource_type, resource_id, record), snapshot)


def _new_version_record(
    *,
    version: int,
    rel_path: str,
    digest: str | None,
    prompt: str,
    created_at: str,
    metadata: Mapping[str, Any],
    previous_current_version: int,
    content_version_id: str | None = None,
    stored: ObjectLocator | None = None,
) -> dict[str, Any]:
    """Build one version record: a content version with its identity, digest and persistent locator.

    A fresh identity is minted unless ``content_version_id`` carries one forward (a version restored
    from the trash keeps its identity); identity, digest and storage keys in ``metadata`` never override
    them. ``digest`` is ``None`` only for a record without a persisted snapshot. ``stored`` records a
    remote persistent locator; without it ``rel_path`` is the local one.
    """

    record = {"version": version, "file": rel_path, "prompt": prompt, "created_at": created_at, **metadata}
    record[CONTENT_VERSION_ID] = content_version_id or new_content_version_id()
    record.pop(CONTENT_DIGEST, None)
    record.pop(STORAGE, None)
    if digest is not None:
        record[CONTENT_DIGEST] = digest
    if stored is not None:
        record[STORAGE] = stored.to_record()
    record[_PREVIOUS_CURRENT_VERSION] = previous_current_version
    return record


@dataclass(frozen=True, slots=True)
class PaidVersionCommit:
    """Outcome of recording paid media and optionally selecting it as current."""

    version: int
    selected: bool


@dataclass(frozen=True, slots=True)
class StagedVersionCommit:
    """One media selection participating in a multi-resource version commit."""

    resource_type: str
    resource_id: str
    prompt: str
    staged_file: Path
    current_file: Path
    metadata: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class InstalledVersionCommit:
    """One already-installed formal file participating in a multi-resource version commit."""

    resource_type: str
    resource_id: str
    prompt: str
    current_file: Path
    metadata: Mapping[str, Any]


def _get_versions_file_lock(versions_file: Path) -> threading.RLock:
    key = str(Path(versions_file).resolve())
    with _LOCKS_GUARD:
        lock = _LOCKS_BY_VERSIONS_FILE.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS_BY_VERSIONS_FILE[key] = lock
        return lock


def _unlink_paths(*paths: Path | None) -> list[tuple[Path, OSError]]:
    """Attempt every unlink and return failures without masking an active operation."""

    failures: list[tuple[Path, OSError]] = []
    for path in paths:
        if path is None:
            continue
        try:
            # snapshot files removed when staging, rollback or restore fails; data deletions all go through the project trash
            path.unlink(missing_ok=True)
        except OSError as exc:
            failures.append((path, exc))
    return failures


def _report_cleanup_failures(
    failures: list[tuple[Path, OSError]],
    *,
    active_failure: BaseException | None,
) -> None:
    for path, cleanup_failure in failures:
        message = f"failed to remove temporary version file {path}: {cleanup_failure}"
        if active_failure is not None:
            active_failure.add_note(message)
        else:
            logger.warning("failed to remove temporary version file %s: %s", path, cleanup_failure)


def _install_snapshot(snapshot: Path, current_file: Path) -> None:
    """Copy a version snapshot over the formal file via a durable temporary file and one atomic replace.

    An interruption leaves the formal file either wholly old or wholly restored, never half written.
    """

    fd, replacement_name = tempfile.mkstemp(
        prefix=f".{current_file.stem}.", suffix=current_file.suffix, dir=current_file.parent
    )
    os.close(fd)
    replacement = Path(replacement_name)
    try:
        shutil.copy2(snapshot, replacement)
        with replacement.open("r+b") as handle:
            os.fsync(handle.fileno())
        track_write(current_file)
        os.replace(replacement, current_file)
    except BaseException as failure:
        _report_cleanup_failures(_unlink_paths(replacement), active_failure=failure)
        raise


def _create_rollback_backup(current_file: Path) -> Path:
    """Copy current media to a valid rollback file, removing an incomplete candidate on failure."""

    fd, backup_name = tempfile.mkstemp(
        prefix=f".{current_file.stem}.",
        suffix=f"{current_file.suffix}.rollback",
        dir=scratch_directory(current_file),
    )
    os.close(fd)
    candidate = Path(backup_name)
    try:
        shutil.copy2(current_file, candidate)
    except BaseException as failure:
        _report_cleanup_failures(_unlink_paths(candidate), active_failure=failure)
        raise
    return candidate


class VersionManager:
    """Version manager

    Reading/writing version records, committing versions and copying files are all synchronous disk operations, and
    they hold a thread lock shared per versions.json; async callers only call these methods from worker threads, never
    waiting for the lock on the event loop thread. Construction itself does not touch the file system and may happen
    on the event loop.
    """

    # Supported resource types and extensions are all derived from the single source of truth lib.project.resource_paths, to avoid copies drifting apart.
    RESOURCE_TYPES = _RESOURCE_TYPES
    EXTENSIONS: ClassVar[dict[str, str]] = {rt: resource_extension(rt) for rt in _RESOURCE_TYPES}

    def __init__(self, project_path: Path):
        """
        Initialize the version manager

        Args:
            project_path: project root directory path


        Args:
        """
        self.project_path = Path(project_path)
        self.versions_dir = self.project_path / "versions"
        self.versions_file = self.versions_dir / "versions.json"
        self.sqlite = SQLiteHistory(self.project_path)
        self._versions_lock: threading.RLock | None = None

    @property
    def _lock(self):
        """Thread lock shared per canonical path of versions.json.

        Resolving the canonical path needs a stat, so it is deferred to the first lock acquisition: locking already happens
        in a worker thread, so construction does not block.
        """
        if self.sqlite.is_enabled():
            return project_metadata_lock(self.project_path)
        lock = self._versions_lock
        if lock is None:
            lock = self._versions_lock = _get_versions_file_lock(self.versions_file)
        return lock

    def _read_lock(self):
        """只读访问锁：SQLite WAL 下走并发无锁快照，旧 JSON 仍持版本锁。"""
        if self.sqlite.is_enabled():
            return nullcontext()
        return self._lock

    def _sqlite_rollback_scope(self):
        if self.sqlite.is_enabled():
            return self.sqlite.rollback_scope()
        return nullcontext()

    def _ensure_dirs(self) -> None:
        """Ensure the version directory structure exists.

        Called on demand by write paths, not created in ``__init__``: read-only use (including the rename ``dry_run``
        rehearsal) constructing this class should not leave an empty ``versions/`` tree in the project. If the project is
        deleted during a running task, the write path aborts here with ``ProjectDeletedDuringTaskError`` instead of writing
        into a new project with the same name.
        """
        ensure_task_project_claim(self.project_path.name)
        self.versions_dir.mkdir(parents=True, exist_ok=True)
        for resource_type in self.RESOURCE_TYPES:
            # Snapshot bucket directories come from the path source of truth: types with multi-segment ids (character derivatives) land in nested subdirectories.
            (self.project_path / version_snapshot_dir(resource_type)).mkdir(parents=True, exist_ok=True)

    def _persist_snapshot(
        self, resource_type: str, source: Path, rel_path: str, created_snapshots: list[Path]
    ) -> PersistedContent:
        """把 ``source`` 保存为新内容版本，返回保存后内容的摘要与持久定位。

        默认经本地素材存储保存为版本快照 ``rel_path``；正式提交入口指定了新内容版本的保存方式时
        （见 ``lib.material.storage.use_new_content_storage``）交给它，远端确认保存后才返回。
        快照路径先登记进 ``created_snapshots``，保存中途失败时调用方的回滚同样删除半截快照。
        """

        track_write(self.project_path / rel_path)
        created_snapshots.append(self.project_path / rel_path)
        self._ensure_dirs()
        storage = active_new_content_storage()
        if storage is not None:
            return storage.persist(self.project_path, resource_type, source, LocalLocator(rel_path))
        return PersistedContent(LocalMaterialStorage(self.project_path).persist(source, LocalLocator(rel_path)))

    def _retain_snapshot(
        self, source: Path, rel_path: str, created_snapshots: list[Path], stored: ObjectLocator, digest: str
    ) -> PersistedContent:
        """加回远端内容版本 ``stored``：快照位置写一份本地工作文件，字节与记录的摘要一致时沿用原持久定位。

        不重新上传，也不按正式提交的保存方式另存：加回的仍是原来那个对象上的内容版本。字节不一致时它不是那个
        对象的内容，按本地版本保存。
        """

        track_write(self.project_path / rel_path)
        created_snapshots.append(self.project_path / rel_path)
        self._ensure_dirs()
        actual = LocalMaterialStorage(self.project_path).persist(source, LocalLocator(rel_path))
        return PersistedContent(actual, stored if actual == digest else None)

    @classmethod
    def is_managed_snapshot_path(cls, resource_type: str, relative_path: object) -> bool:
        """Whether a record points to a canonical file in its typed history bucket."""

        if (
            resource_type not in cls.RESOURCE_TYPES
            or not isinstance(relative_path, str)
            or "\\" in relative_path
            or "\x00" in relative_path
        ):
            return False
        path = PurePosixPath(relative_path)
        bucket = PurePosixPath(version_snapshot_dir(resource_type)).parts
        return (
            relative_path == path.as_posix()
            and not path.is_absolute()
            and len(path.parts) == len(bucket) + resource_id_segments(resource_type)
            and path.parts[: len(bucket)] == bucket
            and all(part not in {"", ".", ".."} for part in path.parts[len(bucket) :])
            and path.suffix == cls.EXTENSIONS[resource_type]
        )

    @classmethod
    def resolve_snapshot_path(cls, project_path: Path, resource_type: str, relative_path: object) -> Path:
        """Return the recorded snapshot path under ``project_path`` once it is known to be managed.

        The record must name a canonical file in its typed history bucket and must
        still resolve inside the project after symlinks are followed.  Anything
        else raises :class:`UnmanagedSnapshotPathError` before the filesystem is
        touched; the caller refuses the operation and leaves its data unchanged.
        The returned path is the recorded one, not its symlink target, so unlink
        and rename act on the snapshot entry itself.
        """

        if isinstance(relative_path, str) and cls.is_managed_snapshot_path(resource_type, relative_path):
            try:
                safe_join(project_path, relative_path)
            except PathTraversalError as exc:
                raise UnmanagedSnapshotPathError(resource_type) from exc
            return Path(project_path) / relative_path
        raise UnmanagedSnapshotPathError(resource_type)

    def _resolve_snapshot(self, resource_type: str, record: Mapping[str, Any]) -> Path:
        return self.resolve_snapshot_path(self.project_path, resource_type, record.get("file"))

    def enable_sqlite_history(self, records: dict | None = None) -> None:
        """Initialize a fresh SQLite history, optionally seeded with logical records."""
        with project_metadata_lock(self.project_path):
            if self.versions_file.exists():
                raise FileExistsError(self.versions_file)
            self.sqlite.create(records or {})

    def _resources(self, keys: Iterable[tuple[str, str]]) -> dict:
        if self.sqlite.path.is_file():
            return self.sqlite.resources(keys)
        return self._load_versions()

    @contextmanager
    def locked_rows(self, *, remote_only: bool = False):
        with self._lock:
            if self.sqlite.path.is_file():
                yield self.sqlite.rows(remote_only=remote_only)
            else:
                yield self._history_rows(self._load_versions())

    @staticmethod
    def _history_rows(data: dict):
        for kind, bucket in data.items():
            if isinstance(bucket, dict):
                for name, history in bucket.items():
                    if isinstance(history, dict):
                        records = history.get("versions")
                        for record in records if isinstance(records, list) else ():
                            if isinstance(record, dict):
                                yield kind, name, history.get("current_version"), record

    def get_current_record(self, kind: str, name: str) -> dict | None:
        with self._read_lock():
            if self.sqlite.is_enabled():
                return self.sqlite.current_record((kind, name))
            bucket = self._load_versions().get(kind)
            history = bucket.get(name) if isinstance(bucket, dict) else None
            if not isinstance(history, dict):
                return None
            return next(
                (
                    r
                    for r in history.get("versions", [])
                    if isinstance(r, dict) and r.get("version") == history.get("current_version")
                ),
                None,
            )

    def _legacy_snapshot(self) -> bytes | None:
        if self.sqlite.path.is_file() or not self.versions_file.is_file():
            return None
        return self.versions_file.read_bytes()

    def _restore_legacy_snapshot(self, snapshot: bytes | None) -> None:
        if self.sqlite.path.is_file():
            return
        if snapshot is None:
            self.versions_file.unlink(missing_ok=True)  # hard-delete: rollback -- remove uncommitted history
        else:
            atomic_write_bytes(self.versions_file, snapshot)

    def _load_versions(self) -> dict:
        """Load version metadata"""
        if not self.versions_file.exists():
            return {rt: {} for rt in self.RESOURCE_TYPES}

        with open(self.versions_file, encoding="utf-8") as f:
            return json.load(f)

    def _save_versions(self, data: dict) -> None:
        """Save version metadata"""
        if isinstance(data, ResourceBatch):
            self.sqlite.save(data)
            return
        self._ensure_dirs()
        atomic_write_json(self.versions_file, data)

    def _generate_timestamp(self) -> str:
        """Generate a timestamp string (for file names)"""
        return datetime.now().strftime("%Y%m%dT%H%M%S")

    def _generate_iso_timestamp(self) -> str:
        """Generate an ISO-format timestamp (for metadata)"""
        return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def get_versions(self, resource_type: str, resource_id: str) -> dict:
        """
        Get all version info of a resource

        Args:
            resource_type: resource type (storyboards, videos, characters, clues)

        Returns:
            Version info dict containing current_version and the versions list


        Args:

        Returns:
        """
        if resource_type not in self.RESOURCE_TYPES:
            raise BadRequestError("unsupported_resource_type", resource_type=resource_type)

        with self._read_lock():
            data = self._resources([(resource_type, resource_id)])
            resource_data = data.get(resource_type, {}).get(resource_id)

            if not resource_data:
                return {"current_version": 0, "versions": []}

            versions = []
            for v in resource_data.get("versions", []):
                version_info = v.copy()
                version_info["is_current"] = v["version"] == resource_data["current_version"]
                version_info["file_url"] = f"/api/v1/files/{self.project_path.name}/{v['file']}"
                versions.append(version_info)

            return {"current_version": resource_data.get("current_version", 0), "versions": versions}

    def current_versions(self) -> dict[str, dict[str, int]]:
        """Every resource's current version, from one read of the history: ``{resource_type: {resource_id: n}}``.

        YouReel (owner 2026-11-22): a caller that needs many resources (an episode's shots) reads the file once instead
        of once per resource (``get_current_version`` loads and parses the whole file each time, under the lock).
        YouReel（所有者 2026-11-22）：需要很多资源的调用方（一集的全部镜头）只读一次文件，而不是每个资源读一次
        （``get_current_version`` 每次都在锁内加载并解析整个文件）。
        """
        # v0.38.0 keeps the history in SQLite (versions.json only before a project's first migration to it)
        if self.sqlite.path.is_file():
            return self.sqlite.current_versions()
        with self._lock:
            data = self._load_versions()
        return {rt: {rid: int(info.get("current_version", 0) or 0) for rid, info in (entries or {}).items()}
                for rt, entries in data.items() if isinstance(entries, dict)}

    def get_current_version(self, resource_type: str, resource_id: str) -> int:
        """
        Get the current version number

        Args:
            resource_type: resource type
            resource_id: resource ID

        Returns:
            Current version number, 0 when there are no versions


        Args:

        Returns:
        """
        info = self.get_versions(resource_type, resource_id)
        return info["current_version"]

    @contextmanager
    def locked_history(self) -> Generator[dict[str, Any]]:
        """Explicit complete logical snapshot for legacy callers."""
        with self._lock:
            if self.sqlite.path.is_file():
                yield self.sqlite.snapshot()
            else:
                yield self._load_versions()

    @contextmanager
    def locked_version_snapshot(self, resource_type: str, resource_id: str) -> Generator[dict[str, Any]]:
        """Keep one resource selection stable while a dependent read-model commit runs."""

        with self._lock:
            yield self.get_versions(resource_type, resource_id)

    def add_version(
        self, resource_type: str, resource_id: str, prompt: str, source_file: Path | None = None, **metadata
    ) -> int:
        """
        Add a new version record

        Args:
            resource_type: resource type
            resource_id: resource ID
            prompt: prompt used to generate this version
            source_file: source file path (copied into the version directory)
            **metadata: extra metadata (e.g. aspect_ratio, duration_seconds)

        Returns:
            New version number


        Args:

        Returns:
        """
        if resource_type not in self.RESOURCE_TYPES:
            raise ValueError(f"Unsupported resource type: {resource_type}")

        with self._lock:
            if self.sqlite.path.is_file():
                data = None
                previous_current_version, new_version = self.sqlite.allocation((resource_type, resource_id))
            else:
                data = self._resources([(resource_type, resource_id)])

                if resource_type not in data:
                    data[resource_type] = {}

                if resource_id not in data[resource_type]:
                    data[resource_type][resource_id] = {"current_version": 0, "versions": []}

                resource_data = data[resource_type][resource_id]
                existing_versions = resource_data.get("versions", [])
                previous_current_version = resource_data.get("current_version", 0)
                if not isinstance(previous_current_version, int) or isinstance(previous_current_version, bool):
                    previous_current_version = 0
                max_version = max(
                    (item.get("version", 0) for item in existing_versions),
                    default=0,
                )
                new_version = max_version + 1

            timestamp = self._generate_timestamp()
            version_rel_path = version_snapshot_relative_path(
                resource_type, resource_id, version=new_version, timestamp=timestamp
            )

            persisted: PersistedContent | None = None
            if source_file and Path(source_file).exists():
                persisted = self._persist_snapshot(resource_type, Path(source_file), version_rel_path, [])

            version_record = _new_version_record(
                version=new_version,
                rel_path=version_rel_path,
                digest=persisted.digest if persisted else None,
                stored=persisted.stored if persisted else None,
                prompt=prompt,
                created_at=self._generate_iso_timestamp(),
                metadata=metadata,
                previous_current_version=previous_current_version,
            )

            if data is None:
                self.sqlite.append_selected((resource_type, resource_id), version_record)
            else:
                resource_data = data[resource_type][resource_id]
                resource_data["versions"].append(version_record)
                resource_data["current_version"] = new_version

                self._save_versions(data)
            record_project_activity(self.project_path)
            return new_version

    def commit_staged_version(
        self,
        resource_type: str,
        resource_id: str,
        prompt: str,
        *,
        staged_file: Path,
        current_file: Path,
        on_commit: Callable[[], None] | None = None,
        **metadata,
    ) -> int:
        """Atomically activate staged media with its version record.

        The caller may append one final synchronous registration through
        ``on_commit``.  If activation, metadata persistence, or that registration
        fails (including cancellation raised by the callback), the prior formal
        file and current-version pointer are restored.  An untracked prior formal
        file is first copied into history in the same transaction.
        """

        if resource_type not in self.RESOURCE_TYPES:
            raise ValueError(f"Unsupported resource type: {resource_type}")
        staged_file = Path(staged_file)
        current_file = Path(current_file)
        if not staged_file.is_file():
            raise FileNotFoundError(f"staged version file does not exist: {staged_file}")

        with self._lock, self._sqlite_rollback_scope():
            versions_snapshot = self._legacy_snapshot()
            data = self._resources([(resource_type, resource_id)])
            bucket = data.setdefault(resource_type, {})
            resource_data = bucket.setdefault(resource_id, {"current_version": 0, "versions": []})
            created_snapshots: list[Path] = []
            current_backup: Path | None = None
            current_existed = current_file.is_file()
            activation_succeeded = False

            try:
                current_file.parent.mkdir(parents=True, exist_ok=True)
                if current_existed:
                    current_backup = _create_rollback_backup(current_file)
                    if not resource_data.get("current_version"):
                        self._append_selected_snapshot(
                            resource_type, resource_id, resource_data, current_file, "", {}, created_snapshots
                        )

                new_version = self._append_selected_snapshot(
                    resource_type, resource_id, resource_data, staged_file, prompt, metadata, created_snapshots
                )
                track_write(current_file)
                os.replace(staged_file, current_file)
                self._save_versions(data)
                if on_commit is not None:
                    on_commit()
                activation_succeeded = True
                record_project_activity(self.project_path)
                return new_version
            except BaseException as failure:
                rollback_errors: list[OSError] = []
                try:
                    if current_backup is None:
                        if not current_existed:
                            # remove the current file newly created by this commit when the commit fails
                            current_file.unlink(missing_ok=True)
                    else:
                        os.replace(current_backup, current_file)
                except OSError as exc:
                    rollback_errors.append(exc)
                try:
                    self._restore_legacy_snapshot(versions_snapshot)
                except OSError as exc:
                    rollback_errors.append(exc)
                for path in created_snapshots:
                    try:
                        # remove the snapshot newly created by this commit when the commit fails
                        path.unlink(missing_ok=True)  # hard-delete: rollback -- 提交失败时移除本次新建的快照
                    except OSError as exc:
                        rollback_errors.append(exc)
                if rollback_errors:
                    rollback_errors[0].__cause__ = failure
                    raise RuntimeError(
                        "version activation failed and durable rollback was incomplete"
                    ) from rollback_errors[0]
                raise
            finally:
                if activation_succeeded:
                    _report_cleanup_failures(_unlink_paths(current_backup), active_failure=sys.exception())

    def _append_selected_snapshot(
        self,
        resource_type: str,
        resource_id: str,
        resource_data: dict,
        source: Path,
        prompt: str,
        metadata: dict,
        created_snapshots: list[Path],
        *,
        content_version_id: str | None = None,
        retained: tuple[ObjectLocator, str] | None = None,
    ) -> int:
        """Snapshot ``source`` into history as a new record and select it in ``resource_data``.

        The snapshot path is appended to ``created_snapshots`` before copying so
        the caller's rollback also removes a partially written snapshot. ``retained`` is the remote
        persistent locator and digest of a content version being added back (see :meth:`_retain_snapshot`).
        """

        records = resource_data.setdefault("versions", [])
        previous_current_version = resource_data.get("current_version", 0)
        if not isinstance(previous_current_version, int) or isinstance(previous_current_version, bool):
            previous_current_version = 0
        new_version = max((item.get("version", 0) for item in records), default=0) + 1
        rel_path = version_snapshot_relative_path(
            resource_type, resource_id, version=new_version, timestamp=self._generate_timestamp()
        )
        persisted = (
            self._persist_snapshot(resource_type, source, rel_path, created_snapshots)
            if retained is None
            else self._retain_snapshot(source, rel_path, created_snapshots, *retained)
        )
        records.append(
            _new_version_record(
                version=new_version,
                rel_path=rel_path,
                digest=persisted.digest,
                stored=persisted.stored,
                prompt=prompt,
                created_at=self._generate_iso_timestamp(),
                metadata=metadata,
                previous_current_version=previous_current_version,
                content_version_id=content_version_id,
            )
        )
        resource_data["current_version"] = new_version
        return new_version

    def commit_installed_version(
        self,
        resource_type: str,
        resource_id: str,
        prompt: str,
        *,
        current_file: Path,
        on_commit: Callable[[], None] | None = None,
        **metadata,
    ) -> int:
        """Record a formal file the caller already installed as the new selected version.

        Single-resource form of :meth:`commit_installed_versions`.
        """

        commit = InstalledVersionCommit(
            resource_type=resource_type,
            resource_id=resource_id,
            prompt=prompt,
            current_file=Path(current_file),
            metadata=metadata,
        )
        return self.commit_installed_versions((commit,), on_commit=on_commit)[(resource_type, resource_id)]

    def commit_installed_versions(
        self,
        commits: Sequence[InstalledVersionCommit],
        *,
        on_commit: Callable[[], None] | None = None,
    ) -> dict[tuple[str, str], int]:
        """Record formal files the caller already installed as new selected versions, all or none.

        The caller owns the formal bytes and their rollback; this method snapshots
        each of them into history, selects those versions, then runs ``on_commit``.
        If any snapshot, the metadata write, or ``on_commit`` fails, the version
        metadata and every new snapshot are restored to their prior state.  An
        empty batch returns ``{}`` without running ``on_commit``.
        """

        batch = tuple(commits)
        if not batch:
            return {}
        identities: set[tuple[str, str]] = set()
        for commit in batch:
            if commit.resource_type not in self.RESOURCE_TYPES:
                raise ValueError(f"Unsupported resource type: {commit.resource_type}")
            identity = (commit.resource_type, commit.resource_id)
            if identity in identities:
                raise ValueError(f"duplicate installed version identity: {identity!r}")
            identities.add(identity)
            if not Path(commit.current_file).is_file():
                raise FileNotFoundError(f"installed version file does not exist: {commit.current_file}")

        with self._lock, self._sqlite_rollback_scope():
            versions_snapshot = self._legacy_snapshot()
            data = self._resources(identities)
            created_snapshots: list[Path] = []
            result: dict[tuple[str, str], int] = {}
            try:
                for commit in batch:
                    resource_data = data.setdefault(commit.resource_type, {}).setdefault(
                        commit.resource_id, {"current_version": 0, "versions": []}
                    )
                    result[(commit.resource_type, commit.resource_id)] = self._append_selected_snapshot(
                        commit.resource_type,
                        commit.resource_id,
                        resource_data,
                        Path(commit.current_file),
                        commit.prompt,
                        dict(commit.metadata),
                        created_snapshots,
                    )
                self._save_versions(data)
                if on_commit is not None:
                    on_commit()
                record_project_activity(self.project_path)
                return result
            except BaseException as failure:
                rollback_errors: list[OSError] = []
                try:
                    self._restore_legacy_snapshot(versions_snapshot)
                except OSError as exc:
                    rollback_errors.append(exc)
                rollback_errors.extend(cleanup_failure for _path, cleanup_failure in _unlink_paths(*created_snapshots))
                if rollback_errors:
                    rollback_errors[0].__cause__ = failure
                    raise RuntimeError(
                        "installed version commit failed and durable rollback was incomplete"
                    ) from rollback_errors[0]
                raise

    def commit_staged_versions(
        self,
        commits: Sequence[StagedVersionCommit],
        *,
        on_commit: Callable[[], None] | None = None,
    ) -> dict[tuple[str, str], int]:
        """Atomically select a batch of staged media files and version pointers.

        The complete ``versions.json`` plus every canonical file is restored if
        any activation or the final sidecar hook fails. Resource identities and
        canonical paths must be unique so rollback has one unambiguous owner.
        """

        batch = tuple(commits)
        if not batch:
            return {}
        identities: set[tuple[str, str]] = set()
        current_paths: set[Path] = set()
        for commit in batch:
            if commit.resource_type not in self.RESOURCE_TYPES:
                raise ValueError(f"Unsupported resource type: {commit.resource_type}")
            identity = (commit.resource_type, commit.resource_id)
            if identity in identities:
                raise ValueError(f"duplicate staged version identity: {identity!r}")
            identities.add(identity)
            staged_file = Path(commit.staged_file)
            current_file = Path(commit.current_file)
            if not staged_file.is_file():
                raise FileNotFoundError(f"staged version file does not exist: {staged_file}")
            normalized_current = current_file.resolve(strict=False)
            if normalized_current in current_paths:
                raise ValueError(f"duplicate staged version target: {current_file}")
            current_paths.add(normalized_current)

        with self._lock, self._sqlite_rollback_scope():
            versions_snapshot = self._legacy_snapshot()
            data = self._resources(identities)
            created_snapshots: list[Path] = []
            current_states: list[tuple[Path, bool, Path | None]] = []
            result: dict[tuple[str, str], int] = {}
            activation_succeeded = False

            def _append_version(
                *,
                commit: StagedVersionCommit,
                resource_data: dict[str, Any],
                source: Path,
                prompt: str,
                metadata: Mapping[str, Any],
            ) -> int:
                records = resource_data.setdefault("versions", [])
                previous = resource_data.get("current_version", 0)
                if not isinstance(previous, int) or isinstance(previous, bool) or previous < 0:
                    previous = 0
                version = max((item.get("version", 0) for item in records), default=0) + 1
                timestamp = self._generate_timestamp()
                rel_path = version_snapshot_relative_path(
                    commit.resource_type, commit.resource_id, version=version, timestamp=timestamp
                )
                persisted = self._persist_snapshot(commit.resource_type, source, rel_path, created_snapshots)
                records.append(
                    _new_version_record(
                        version=version,
                        rel_path=rel_path,
                        digest=persisted.digest,
                        stored=persisted.stored,
                        prompt=prompt,
                        created_at=self._generate_iso_timestamp(),
                        metadata=metadata,
                        previous_current_version=previous,
                    )
                )
                resource_data["current_version"] = version
                return version

            try:
                for commit in batch:
                    staged_file = Path(commit.staged_file)
                    current_file = Path(commit.current_file)
                    current_file.parent.mkdir(parents=True, exist_ok=True)
                    bucket = data.setdefault(commit.resource_type, {})
                    resource_data = bucket.setdefault(
                        commit.resource_id,
                        {"current_version": 0, "versions": []},
                    )
                    current_existed = current_file.is_file()
                    backup = _create_rollback_backup(current_file) if current_existed else None
                    current_states.append((current_file, current_existed, backup))
                    if current_existed and not resource_data.get("current_version"):
                        _append_version(
                            commit=commit,
                            resource_data=resource_data,
                            source=current_file,
                            prompt="",
                            metadata={},
                        )
                    version = _append_version(
                        commit=commit,
                        resource_data=resource_data,
                        source=staged_file,
                        prompt=commit.prompt,
                        metadata=commit.metadata,
                    )
                    track_write(current_file)
                    os.replace(staged_file, current_file)
                    result[(commit.resource_type, commit.resource_id)] = version

                self._save_versions(data)
                if on_commit is not None:
                    on_commit()
                activation_succeeded = True
                record_project_activity(self.project_path)
                return result
            except BaseException as failure:
                rollback_errors: list[OSError] = []
                for current_file, current_existed, backup in reversed(current_states):
                    try:
                        if backup is None:
                            if not current_existed:
                                # remove the current file newly created by this commit when the commit fails
                                current_file.unlink(missing_ok=True)
                        else:
                            os.replace(backup, current_file)
                    except OSError as exc:
                        rollback_errors.append(exc)
                try:
                    self._restore_legacy_snapshot(versions_snapshot)
                except OSError as exc:
                    rollback_errors.append(exc)
                for path in created_snapshots:
                    try:
                        # remove the snapshot newly created by this commit when the commit fails
                        path.unlink(missing_ok=True)  # hard-delete: rollback -- 提交失败时移除本次新建的快照
                    except OSError as exc:
                        rollback_errors.append(exc)
                if rollback_errors:
                    rollback_errors[0].__cause__ = failure
                    raise RuntimeError(
                        "batch version activation failed and durable rollback was incomplete"
                    ) from rollback_errors[0]
                raise
            finally:
                if activation_succeeded:
                    _report_cleanup_failures(
                        _unlink_paths(*(backup for _path, _existed, backup in current_states)),
                        active_failure=sys.exception(),
                    )

    def commit_staged_paid_version(
        self,
        resource_type: str,
        resource_id: str,
        prompt: str,
        *,
        staged_file: Path,
        current_file: Path,
        select_current: bool | Callable[[], bool],
        expected_current_version: int | None = None,
        on_select: Callable[[], None] | None = None,
        **metadata,
    ) -> PaidVersionCommit:
        """Record paid output and decide current selection inside one version lock.

        A non-selected result is copied into history without changing the formal
        file or current pointer. A callable selection guard runs after the paid
        snapshot is durable and while the version lock remains held. When
        selection is requested, the formal file, pointer, and ``on_select``
        registration form one guarded transition. A selection failure restores
        the old formal selection while retaining the paid result as a
        non-current historical version.
        """

        if resource_type not in self.RESOURCE_TYPES:
            raise ValueError(f"Unsupported resource type: {resource_type}")
        if not isinstance(select_current, bool) and not callable(select_current):
            assert_never(select_current)
        if expected_current_version is not None and (
            type(expected_current_version) is not int or expected_current_version < 0
        ):
            raise ValueError("expected_current_version must be a non-negative integer or null")
        staged_file = Path(staged_file)
        current_file = Path(current_file)
        if not staged_file.is_file():
            raise FileNotFoundError(f"staged version file does not exist: {staged_file}")

        with self._lock:
            versions_snapshot = self._legacy_snapshot()
            data = self._resources([(resource_type, resource_id)])
            bucket = data.setdefault(resource_type, {})
            resource_data = bucket.setdefault(resource_id, {"current_version": 0, "versions": []})
            records = resource_data.setdefault("versions", [])
            created_snapshots: list[Path] = []

            def _append_snapshot(source: Path, version_prompt: str, version_metadata: dict) -> int:
                previous = resource_data.get("current_version", 0)
                if not isinstance(previous, int) or isinstance(previous, bool) or previous < 0:
                    previous = 0
                version = max((item.get("version", 0) for item in records), default=0) + 1
                timestamp = self._generate_timestamp()
                rel_path = version_snapshot_relative_path(
                    resource_type, resource_id, version=version, timestamp=timestamp
                )
                persisted = self._persist_snapshot(resource_type, source, rel_path, created_snapshots)
                records.append(
                    _new_version_record(
                        version=version,
                        rel_path=rel_path,
                        digest=persisted.digest,
                        stored=persisted.stored,
                        prompt=version_prompt,
                        created_at=self._generate_iso_timestamp(),
                        metadata=version_metadata,
                        previous_current_version=previous,
                    )
                )
                return version

            try:
                submitted_current = resource_data.get("current_version", 0)
                if (
                    not isinstance(submitted_current, int)
                    or isinstance(submitted_current, bool)
                    or submitted_current < 0
                ):
                    submitted_current = 0
                if current_file.is_file() and not resource_data.get("current_version"):
                    tracked = _append_snapshot(current_file, "", {})
                    resource_data["current_version"] = tracked
                prior_current = resource_data.get("current_version", 0)
                if not isinstance(prior_current, int) or isinstance(prior_current, bool) or prior_current < 0:
                    prior_current = 0
                    resource_data["current_version"] = 0
                version = _append_snapshot(staged_file, prompt, metadata)
                if isinstance(data, ResourceBatch):
                    journal = active_journal(self.project_path)
                    if journal is not None and staged_file != current_file:
                        journal.discard_staged(staged_file)
                    self.sqlite.save(data, durable_snapshots=created_snapshots)
                else:
                    # Persist paid history before any selection callback can fail.
                    self._save_versions(data)
            except BaseException as failure:
                history_rollback_errors: list[OSError] = []
                try:
                    self._restore_legacy_snapshot(versions_snapshot)
                except OSError as exc:
                    history_rollback_errors.append(exc)
                history_rollback_errors.extend(
                    cleanup_failure for _path, cleanup_failure in _unlink_paths(*created_snapshots, staged_file)
                )
                if history_rollback_errors:
                    history_rollback_errors[0].__cause__ = failure
                    raise RuntimeError(
                        "paid version history commit failed and rollback was incomplete"
                    ) from history_rollback_errors[0]
                raise

            # Paid history is already persisted; even if the selection fails afterwards, the history content is still added.
            record_project_activity(self.project_path)
            try:
                should_select = (
                    False
                    if expected_current_version is not None and submitted_current != expected_current_version
                    else select_current()
                    if callable(select_current)
                    else select_current
                )
                if not is_bool(should_select):
                    raise TypeError("select_current callback must return a boolean")
            except BaseException as failure:
                _report_cleanup_failures(_unlink_paths(staged_file), active_failure=failure)
                raise

            if not should_select:
                _report_cleanup_failures(_unlink_paths(staged_file), active_failure=None)
                return PaidVersionCommit(version=version, selected=False)

            current_backup: Path | None = None
            current_existed = current_file.is_file()
            selection_succeeded = False
            try:
                current_file.parent.mkdir(parents=True, exist_ok=True)
                if current_existed:
                    current_backup = _create_rollback_backup(current_file)
                track_write(current_file)
                os.replace(staged_file, current_file)
                resource_data["current_version"] = version
                self._save_versions(data)
                if on_select is not None:
                    on_select()
                selection_succeeded = True
                return PaidVersionCommit(version=version, selected=True)
            except BaseException as failure:
                selection_rollback_errors: list[OSError] = []
                try:
                    if current_backup is None:
                        if not current_existed:
                            # remove the current file newly created by this selection when the selection fails
                            current_file.unlink(missing_ok=True)
                    else:
                        os.replace(current_backup, current_file)
                except OSError as exc:
                    selection_rollback_errors.append(exc)
                resource_data["current_version"] = prior_current
                try:
                    self._save_versions(data)
                except OSError as exc:
                    selection_rollback_errors.append(exc)
                if selection_rollback_errors:
                    selection_rollback_errors[0].__cause__ = failure
                    raise RuntimeError(
                        "paid version selection failed and durable rollback was incomplete"
                    ) from selection_rollback_errors[0]
                raise
            finally:
                cleanup_failures = _unlink_paths(staged_file, current_backup if selection_succeeded else None)
                _report_cleanup_failures(cleanup_failures, active_failure=sys.exception())

    def reject_current_version(
        self,
        resource_type: str,
        resource_id: str,
        *,
        rejected_version: int,
        restore_version: int | None = None,
        current_file: Path,
        on_reject: Callable[[], None] | None = None,
        record_activity: bool = True,
    ) -> bool:
        """Keep a rejected paid result in history while restoring its prior selection.

        New records retain the current-version coordinate that was selected when
        they were appended.  This matters when a user restored an older version
        before regenerating: numeric adjacency is not the same as the selected
        predecessor.  ``restore_version`` may override that recorded coordinate
        for callers that captured it explicitly.

        ``on_reject`` extends the rollback boundary to a final synchronous
        registration update. If it raises, media and the version pointer return
        to the rejected result.

        ``record_activity=False`` leaves the activity stamp to an enclosing
        batch, which records once after the whole batch commits.

        """

        if resource_type not in self.RESOURCE_TYPES:
            raise ValueError(f"Unsupported resource type: {resource_type}")
        current_file = Path(current_file)
        with self._lock, self._sqlite_rollback_scope():
            data = self._resources([(resource_type, resource_id)])
            resource_data = data.get(resource_type, {}).get(resource_id)
            if not isinstance(resource_data, dict) or resource_data.get("current_version") != rejected_version:
                return False
            records = resource_data.get("versions")
            if not isinstance(records, list):
                return False
            rejected_record = next(
                (
                    record
                    for record in records
                    if isinstance(record, dict) and record.get("version") == rejected_version
                ),
                None,
            )
            if rejected_record is None:
                return False
            if restore_version is None:
                recorded_previous = rejected_record.get(_PREVIOUS_CURRENT_VERSION)
                if (
                    isinstance(recorded_previous, int)
                    and not isinstance(recorded_previous, bool)
                    and recorded_previous >= 0
                ):
                    restore_version = recorded_previous
                else:
                    legacy_previous = max(
                        (
                            record["version"]
                            for record in records
                            if isinstance(record, dict)
                            and isinstance(record.get("version"), int)
                            and not isinstance(record.get("version"), bool)
                            and record["version"] < rejected_version
                        ),
                        default=0,
                    )
                    restore_version = legacy_previous
            if not isinstance(restore_version, int) or isinstance(restore_version, bool) or restore_version < 0:
                raise ValueError("restore_version must be a non-negative integer")
            previous = next(
                (record for record in records if isinstance(record, dict) and record.get("version") == restore_version),
                None,
            )
            if restore_version > 0 and previous is None:
                raise ValueError(f"restore version does not exist: {restore_version}")
            previous_file = self._resolve_snapshot(resource_type, previous) if previous is not None else None
            versions_snapshot = self._legacy_snapshot()
            current_backup: Path | None = None
            current_existed = current_file.is_file()
            rejection_succeeded = False
            try:
                current_file.parent.mkdir(parents=True, exist_ok=True)
                if current_existed:
                    current_backup = _create_rollback_backup(current_file)
                if previous is None or previous_file is None:
                    track_write(current_file)
                    # rejecting the only version: the rejected version's snapshot stays in the version history, the current file is just a copy of it
                    current_file.unlink(missing_ok=True)
                    resource_data["current_version"] = 0
                else:
                    if not previous_file.is_file():
                        raise FileNotFoundError(f"Version file does not exist: {previous_file}")
                    verify_version_snapshot(resource_type, resource_id, previous, previous_file)
                    _install_snapshot(previous_file, current_file)
                    resource_data["current_version"] = previous["version"]
                self._save_versions(data)
                if on_reject is not None:
                    on_reject()
                rejection_succeeded = True
                if record_activity:
                    record_project_activity(self.project_path)
                return True
            except BaseException as failure:
                rollback_errors: list[OSError] = []
                try:
                    if current_backup is None:
                        if not current_existed:
                            # remove the current file newly created by this rejection when the rejection fails
                            current_file.unlink(missing_ok=True)
                    else:
                        os.replace(current_backup, current_file)
                except OSError as exc:
                    rollback_errors.append(exc)
                try:
                    self._restore_legacy_snapshot(versions_snapshot)
                except OSError as exc:
                    rollback_errors.append(exc)
                if rollback_errors:
                    rollback_errors[0].__cause__ = failure
                    raise RuntimeError(
                        "version rejection failed and durable rollback was incomplete"
                    ) from rollback_errors[0]
                raise
            finally:
                cleanup_failures = _unlink_paths(current_backup if rejection_succeeded else None)
                _report_cleanup_failures(cleanup_failures, active_failure=sys.exception())

    def reject_current_versions(
        self,
        rejections: Mapping[tuple[str, str], tuple[int, Path]],
        *,
        on_reject: Callable[[frozenset[tuple[str, str]]], None] | None = None,
    ) -> frozenset[tuple[str, str]]:
        """Atomically reject the requested selections that are still current."""

        with self._lock:
            data = self._resources(rejections)
            current = frozenset(
                identity
                for identity, (version, _path) in rejections.items()
                if isinstance(data.get(identity[0], {}).get(identity[1]), dict)
                and data[identity[0]][identity[1]].get("current_version") == version
            )
            if not current:
                return current
            # The ledger is project-global and not in the rollback set: individual rejections are not recorded, the whole batch is recorded once after commit
            with formal_write_transaction(
                self.versions_file,
                *(Path(rejections[identity][1]) for identity in current),
            ):
                for resource_type, resource_id in sorted(current):
                    version, current_file = rejections[(resource_type, resource_id)]
                    if not self.reject_current_version(
                        resource_type,
                        resource_id,
                        rejected_version=version,
                        current_file=current_file,
                        record_activity=False,
                    ):
                        raise RuntimeError("version selection changed during batch rejection")
                if on_reject is not None:
                    on_reject(current)
            record_project_activity(self.project_path)
            return current

    def rename_resource(self, resource_type: str, old_id: str, new_id: str, *, dry_run: bool = False) -> int:
        """Move a resource's whole version history to a new id: re-key the metadata, rename snapshot files, rewrite paths inside records.

        The version time-machine migration entry point for asset renames. resource_id and snapshot file names are both
        prefixed with the asset name (``{name}_v{n}_{timestamp}{ext}``); name equality uses the comparison coordinate
        system (NFC), since existing records and file names may be stored as NFD. Returns the number of snapshot files
        involved; returns 0 when the old id has no version records (idempotent: safe to rerun after a cascade transaction
        fails midway). ``dry_run=True`` only counts, without migrating.

        Rejected entirely when the new id already has someone else's version history: even when the asset bucket has no
        matching entry, version records and snapshots may remain, and migrating onto them would irrecoverably overwrite
        them. The rejection happens before the ``dry_run`` branch, so the cascade transaction's scan phase can already
        stop it, keeping the zero-write promise.

        Raises:
            AssetRenameHistoryCollisionError: the new id already has version history belonging to another asset.




        Raises:
        """
        if resource_type not in self.RESOURCE_TYPES:
            raise ValueError(f"Unsupported resource type: {resource_type}")

        from lib.project.asset_rename import AssetRenameHistoryCollisionError
        from lib.project.asset_types import normalize_asset_name, rekey_equivalent_entries

        with self._lock:
            keys = self.sqlite.equivalent_keys(resource_type, old_id, new_id) if self.sqlite.is_enabled() else ()
            data = self._resources(keys)
            bucket = data.get(resource_type)
            if not isinstance(bucket, dict):
                return 0
            key = resolve_asset_key(bucket, old_id)
            if key is None or not isinstance(bucket.get(key), dict):
                return 0
            record = bucket[key]
            # Resolving to the key itself means only the encoding form or case changed; that is the same history, allow it.
            existing_new_key = resolve_asset_key(bucket, new_id)
            if existing_new_key is not None and existing_new_key != key:
                raise AssetRenameHistoryCollisionError(new_id)
            versions = [v for v in record.get("versions", []) if isinstance(v, dict) and isinstance(v.get("file"), str)]
            sources = [self._resolve_snapshot(resource_type, version) for version in versions]
            if dry_run:
                return len(versions)

            self._ensure_dirs()
            # Snapshot file names only carry the last segment of the id (leading segments of a multi-segment id are directory levels), so both prefix and new name use the last segment.
            old_stem = normalize_asset_name(old_id).rpartition("/")[2]
            new_parent, _, new_stem = new_id.rpartition("/")
            bucket_dir = self.project_path / version_snapshot_dir(resource_type)
            new_dir = bucket_dir / new_parent if new_parent else bucket_dir
            prefix = f"{old_stem}_v"
            for version, src in zip(versions, sources, strict=True):
                basename = normalize_asset_name(PurePosixPath(version["file"]).name)
                if not basename.startswith(prefix):
                    continue
                new_basename = f"{new_stem}_v{basename[len(prefix) :]}"
                dst = new_dir / new_basename
                if src.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    track_write(src, dst)
                    src.replace(dst)
                version["file"] = dst.relative_to(self.project_path).as_posix()
            # Visually identical equivalent keys (NFC / NFD coexisting) are folded under the new id too; leaving one would keep a
            # leftover under the old name for a later recreated asset of the same name to pick up. The snapshot files of the
            # merged-away record stay on disk, to avoid silently deleting the user's history.
            rekey_equivalent_entries(bucket, old_id, new_id)
            self._save_versions(data)
            record_project_activity(self.project_path)
            return len(versions)

    def backup_current(
        self, resource_type: str, resource_id: str, current_file: Path, prompt: str, **metadata
    ) -> int | None:
        """
        Back up the current file into the version directory

        Does nothing if the current file does not exist.

        Args:
            resource_type: resource type
            resource_id: resource ID
            current_file: current file path
            prompt: prompt of the current version
            **metadata: extra metadata

        Returns:
            The backed-up version number, or None if nothing was backed up



        Args:

        Returns:
        """
        current_file = Path(current_file)
        if not current_file.exists():
            return None

        return self.add_version(
            resource_type=resource_type, resource_id=resource_id, prompt=prompt, source_file=current_file, **metadata
        )

    def ensure_current_tracked(
        self, resource_type: str, resource_id: str, current_file: Path, prompt: str, **metadata
    ) -> int | None:
        """
        Ensure the "current file" has at least one version record

        For upgrade/migration scenarios: current_file already exists on disk but versions.json has no record yet.
        Nothing is written again if the resource already has version records (current_version > 0).

        Args:
            resource_type: resource type
            resource_id: resource ID
            current_file: current file path
            prompt: prompt of the current file (for the record)
            **metadata: extra metadata

        Returns:
            The newly added version number; None if nothing needed to be added or the file does not exist



        Args:

        Returns:
        """
        current_file = Path(current_file)
        if not current_file.exists():
            return None

        if resource_type not in self.RESOURCE_TYPES:
            raise ValueError(f"Unsupported resource type: {resource_type}")

        with self._lock:
            if self.get_current_version(resource_type, resource_id) > 0:
                return None
            return self.add_version(
                resource_type=resource_type,
                resource_id=resource_id,
                prompt=prompt,
                source_file=current_file,
                **metadata,
            )

    @contextmanager
    def history_transaction(self) -> Generator[None]:
        """When a batch restore fails, undo the newly added history snapshots and version registrations; the caller holds the project lock; the current file is not changed."""

        if self.sqlite.is_enabled():
            with self._lock:
                before = {
                    self._resolve_snapshot(kind, record)
                    for kind, _name, _current, record in self.sqlite.rows()
                    if kind in self.RESOURCE_TYPES
                }
                with self.sqlite.rollback_scope():
                    try:
                        yield
                    except BaseException as failure:
                        after = {
                            self._resolve_snapshot(kind, record)
                            for kind, _name, _current, record in self.sqlite.rows()
                            if kind in self.RESOURCE_TYPES
                        }
                        cleanup = _unlink_paths(*(after - before))
                        if cleanup:
                            raise RuntimeError("history restore rollback was incomplete") from failure
                        raise
            return

        def snapshots() -> set[Path]:
            data = self._load_versions()
            return {
                self._resolve_snapshot(resource_type, version)
                for resource_type in self.RESOURCE_TYPES
                for resource in data.get(resource_type, {}).values()
                for version in resource.get("versions", [])
            }

        with self._lock:
            before = snapshots()
            with formal_write_transaction(self.versions_file):
                try:
                    yield
                except BaseException as failure:
                    cleanup = _unlink_paths(*(snapshots() - before))
                    if cleanup:
                        raise RuntimeError("history restore rollback was incomplete") from failure
                    raise

    def add_history_version(
        self,
        resource_type: str,
        resource_id: str,
        source_file: Path,
        *,
        current_file: Path,
        prompt: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> str:
        """把 ``source_file`` 作为资源的一条历史版本加回，当前版本不变；返回新版本快照的项目内相对路径。

        ``metadata`` 是被删版本原有的元数据（生成依据等），随版本一起加回，加回的版本才能照常选回；
        其中的内容版本身份沿用到加回的版本上，加回的仍是同一个内容版本。远端内容版本（带持久定位与摘要）
        的字节与摘要一致时沿用原持久定位，``source_file`` 只成为它的工作文件。

        恢复删除记录时用：原路径已有当前文件，被恢复的文件不覆盖它。当前文件还没有版本记录时
        先补录成当前版本，否则加回的版本会成为唯一一条、看起来像是当前版本。
        """
        if resource_type not in self.RESOURCE_TYPES:
            raise ValueError(f"Unsupported resource type: {resource_type}")

        with self._lock:
            self.ensure_current_tracked(resource_type, resource_id, current_file, prompt)
            data = self._resources([(resource_type, resource_id)])
            resource_data = data.setdefault(resource_type, {}).setdefault(
                resource_id, {"current_version": 0, "versions": []}
            )
            current_version = resource_data.get("current_version", 0)
            created: list[Path] = []
            restored_metadata = dict(metadata or {})
            content_version_id = restored_metadata.pop(CONTENT_VERSION_ID, None)
            stored = ObjectLocator.from_record(restored_metadata.pop(STORAGE, None))
            digest = restored_metadata.pop(CONTENT_DIGEST, None)
            retained = (stored, digest) if stored is not None and isinstance(digest, str) else None
            try:
                self._append_selected_snapshot(
                    resource_type,
                    resource_id,
                    resource_data,
                    Path(source_file),
                    prompt,
                    restored_metadata,
                    created,
                    content_version_id=content_version_id if isinstance(content_version_id, str) else None,
                    retained=retained,
                )
                resource_data["current_version"] = current_version
                self._save_versions(data)
            except BaseException as exc:
                _report_cleanup_failures(_unlink_paths(*created), active_failure=exc)
                raise
            record_project_activity(self.project_path)
            return resource_data["versions"][-1]["file"]

    def delete_history_version(self, snapshot_path: str) -> "TrashRecord":
        """把快照路径为 ``snapshot_path`` 的一条历史版本移进项目回收站，返回删除记录；当前版本不能这样删除。

        调用方持有项目锁（``project_metadata_lock``）。资源选择与结算期间拒绝删除，保留回退目标。
        恢复时它作为该资源的一条历史版本加回。
        """
        # The trash module depends on this module (it adds historical versions back on restore), so it can only be imported here.
        from lib.project import project_trash

        with self._lock, self._sqlite_rollback_scope():
            data = self._resources(self.sqlite.lookup(file=snapshot_path) if self.sqlite.is_enabled() else ())
            for resource_type, resources in data.items():
                for resource_id, resource_data in resources.items() if isinstance(resources, dict) else ():
                    versions = resource_data.get("versions", []) if isinstance(resource_data, dict) else []
                    for index, record in enumerate(versions):
                        if not isinstance(record, dict) or record.get("file") != snapshot_path:
                            continue
                        if record.get("version") == resource_data.get("current_version"):
                            raise ConflictError("version_delete_current", path=snapshot_path)
                        with ExitStack() as admission:
                            try:
                                admission.enter_context(
                                    generation_admission_lock_sync(
                                        project_name=self.project_path.name,
                                        script_file="",
                                        resource_id=resource_id,
                                        blocking=False,
                                    )
                                )
                            except portalocker.AlreadyLocked as exc:
                                raise ConflictError("version_delete_in_use", path=snapshot_path) from exc
                            self._resolve_snapshot(resource_type, record)
                            original = self._legacy_snapshot()
                            del versions[index]
                            self._save_versions(data)
                            obj = {
                                "kind": "version",
                                "path": snapshot_path,
                                "resource_type": resource_type,
                                "resource_id": resource_id,
                                "version": record.get("version"),
                                "prompt": record.get("prompt", ""),
                                "metadata": {
                                    key: value
                                    for key, value in record.items()
                                    if key not in {"version", "file", "prompt", _PREVIOUS_CURRENT_VERSION}
                                },
                            }
                            try:
                                trashed = project_trash.record_deletion(self.project_path, obj, [snapshot_path])
                            except BaseException:
                                self._restore_legacy_snapshot(original)
                                raise
                            record_project_activity(self.project_path)
                            return trashed
        raise NotFoundError("version_not_found", version=snapshot_path)

    def resource_records(self, resources: Iterable[tuple[str, str]]) -> dict[str, dict[str, Any]]:
        """Version records of these resources (bucketed by resource type); resources without records do not appear."""
        resources = tuple(resources)
        data = self._resources(resources)
        found: dict[str, dict[str, Any]] = {}
        for resource_type, resource_id in resources:
            record = data.get(resource_type, {}).get(resource_id)
            if isinstance(record, dict):
                found.setdefault(resource_type, {})[resource_id] = record
        return found

    def snapshot_files(self, records: Mapping[str, Mapping[str, Any]]) -> list[str]:
        """Project-relative paths of each version snapshot in the version records (snapshot files may no longer be on disk)."""
        return [
            version["file"]
            for resource_type, bucket in records.items()
            for record in bucket.values()
            for version in record.get("versions", [])
            if isinstance(version, dict) and self.is_managed_snapshot_path(resource_type, version.get("file"))
        ]

    def detach_resources(self, resources: Iterable[tuple[str, str]]) -> None:
        """Remove these resources' records from the version history without touching snapshot files: they have already moved into the project trash with the deletion record. The caller holds the project lock."""
        with self._lock:
            resources = tuple(resources)
            data = self._resources(resources)
            removed = [data[rt].pop(rid) for rt, rid in resources if rid in data.get(rt, {})]
            if removed:
                self._save_versions(data)
                record_project_activity(self.project_path)

    def attach_resources(self, records: Mapping[str, Mapping[str, Any]]) -> None:
        """When restoring a deletion record, add the whole set of version records back; snapshot files are already back in place; resources that already have records stay as they are. The caller holds the project lock."""
        with self._lock:
            data = self._resources(((kind, name) for kind, bucket in records.items() for name in bucket))
            added = False
            for resource_type, bucket in records.items():
                target = data.setdefault(resource_type, {})
                for resource_id, record in bucket.items():
                    if resource_id not in target:
                        target[resource_id] = dict(record)
                        added = True
            if added:
                self._save_versions(data)
                record_project_activity(self.project_path)

    def restore_version(
        self,
        resource_type: str,
        resource_id: str,
        version: int,
        current_file: Path,
        *,
        on_restore: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict:
        """
        Switch to the given version

        Copies the given version to the current path and points current_version at it.

        Args:
            resource_type: resource type
            resource_id: resource ID
            version: version number to restore
            current_file: current file path

        Returns:
            Switch info containing restored_version, current_version, prompt



        Args:

        Returns:
        """
        if resource_type not in self.RESOURCE_TYPES:
            raise BadRequestError("unsupported_resource_type", resource_type=resource_type)

        current_file = Path(current_file)

        with self._lock, self._sqlite_rollback_scope():
            data = self._resources([(resource_type, resource_id)])
            resource_data = data.get(resource_type, {}).get(resource_id)

            if not resource_data:
                raise NotFoundError("version_resource_not_found", resource_type=resource_type, resource_id=resource_id)

            target_version = None
            for v in resource_data["versions"]:
                if v["version"] == version:
                    target_version = v
                    break

            if not target_version:
                raise NotFoundError("version_not_found", version=version)

            self._resolve_snapshot(resource_type, target_version)
            target_file = LocalMaterialStorage(self.project_path).open(
                _content_version_of(resource_type, resource_id, target_version)
            )

            versions_snapshot = self._legacy_snapshot()
            current_backup: Path | None = None
            current_existed = current_file.is_file()
            restore_succeeded = False
            try:
                current_file.parent.mkdir(parents=True, exist_ok=True)
                if current_existed:
                    current_backup = _create_rollback_backup(current_file)
                _install_snapshot(target_file, current_file)
                resource_data["current_version"] = version
                self._save_versions(data)
                if on_restore is not None:
                    on_restore(dict(target_version))
                restore_succeeded = True
                record_project_activity(self.project_path)
            except BaseException as failure:
                rollback_errors: list[OSError] = []
                try:
                    if current_backup is None:
                        if not current_existed:
                            # remove the current file newly created by this restore when the restore fails
                            current_file.unlink(missing_ok=True)
                    else:
                        os.replace(current_backup, current_file)
                except OSError as exc:
                    rollback_errors.append(exc)
                try:
                    self._restore_legacy_snapshot(versions_snapshot)
                except OSError as exc:
                    rollback_errors.append(exc)
                if rollback_errors:
                    rollback_errors[0].__cause__ = failure
                    raise RuntimeError(
                        "version restore failed and durable rollback was incomplete"
                    ) from rollback_errors[0]
                raise
            finally:
                if restore_succeeded:
                    _report_cleanup_failures(_unlink_paths(current_backup), active_failure=sys.exception())

        restored_prompt = target_version.get("prompt", "")
        return {
            "restored_version": version,
            "current_version": version,
            "prompt": restored_prompt,
        }

    def verify_snapshots(self, resource_type: str, snapshot_paths: Collection[str]) -> None:
        """Verify the version snapshots at ``snapshot_paths`` (project-relative) against their recorded digests.

        For a consumer about to read the snapshots directly (final cut).  Raises
        :class:`VersionSnapshotCorruptedError` for the first mismatch; paths no record names are left alone.
        """

        with self._read_lock():
            keys = (
                (key for file in snapshot_paths for key in self.sqlite.lookup(file=file))
                if self.sqlite.is_enabled()
                else ()
            )
            bucket = self._resources(keys).get(resource_type)
        for resource_id, history in bucket.items() if isinstance(bucket, dict) else ():
            records = history.get("versions") if isinstance(history, dict) else None
            for record in records if isinstance(records, list) else ():
                if isinstance(record, dict) and record.get("file") in snapshot_paths:
                    verify_version_snapshot(resource_type, resource_id, record, self.project_path / record["file"])

    def ensure_content_version(self, resource_type: str, resource_id: str, version: int) -> ContentVersion:
        """返回一条版本记录的内容版本，记录还没有身份或摘要时先补写。

        补写只发生在早于内容版本身份的记录上：身份新生成，摘要取自此刻的快照，之后不再改变。
        已有身份与摘要的记录不写盘。

        Raises:
            NotFoundError: 资源或版本不存在。
            UnmanagedSnapshotPathError: 记录指向受管快照桶之外。
            FileNotFoundError: 需要补写摘要而快照不在盘上。
        """

        if resource_type not in self.RESOURCE_TYPES:
            raise BadRequestError("unsupported_resource_type", resource_type=resource_type)

        with self._lock:
            data = self._resources([(resource_type, resource_id)])
            resource_data = data.get(resource_type, {}).get(resource_id)
            if not isinstance(resource_data, dict):
                raise NotFoundError("version_resource_not_found", resource_type=resource_type, resource_id=resource_id)
            record = next(
                (
                    item
                    for item in resource_data.get("versions", [])
                    if isinstance(item, dict) and item.get("version") == version
                ),
                None,
            )
            if record is None:
                raise NotFoundError("version_not_found", version=version)
            snapshot = self._resolve_snapshot(resource_type, record)
            changed = False
            if not isinstance(record.get(CONTENT_VERSION_ID), str):
                record[CONTENT_VERSION_ID] = new_content_version_id()
                changed = True
            if not isinstance(record.get(CONTENT_DIGEST), str):
                record[CONTENT_DIGEST] = sha256_file(snapshot)
                changed = True
            if changed:
                self._save_versions(data)
            return _content_version_of(resource_type, resource_id, record)

    def find_content_version(self, resource_type: str, content_version_id: str) -> ContentVersion | None:
        """按内容版本身份查找它此刻的版本记录；资源改名会移动快照并改写记录，身份不变。

        找不到（版本历史已删除）时返回 ``None``。

        Raises:
            UnmanagedSnapshotPathError: 记录指向受管快照桶之外。
        """

        if resource_type not in self.RESOURCE_TYPES:
            raise BadRequestError("unsupported_resource_type", resource_type=resource_type)

        with self._read_lock():
            bucket = self._resources(
                self.sqlite.lookup(content_id=content_version_id) if self.sqlite.is_enabled() else ()
            ).get(resource_type)
        for resource_id, history in bucket.items() if isinstance(bucket, dict) else ():
            records = history.get("versions") if isinstance(history, dict) else None
            for record in records if isinstance(records, list) else ():
                if isinstance(record, dict) and record.get(CONTENT_VERSION_ID) == content_version_id:
                    self._resolve_snapshot(resource_type, record)
                    return _content_version_of(resource_type, resource_id, record)
        return None

    def update_version_metadata(self, resource_type: str, resource_id: str, version: int, **metadata) -> bool:
        """Backfill metadata keys onto an existing version record (overwriting keys of the same name).

        Lets generation finalize backfill metadata that is only known at finalize time after the version is stored (e.g.
        the source signature of reference unit artifacts). Returns False without raising when the target record does not
        exist: record backfill is best-effort, and a miss only degrades to that metadata being unavailable on a later restore.

        Args:
            resource_type: resource type
            resource_id: resource ID
            version: version number
            **metadata: metadata keys and values to write

        Returns:
            Whether the record was found and written



        Args:

        Returns:
        """
        if resource_type not in self.RESOURCE_TYPES:
            raise ValueError(f"Unsupported resource type: {resource_type}")
        protected = {CONTENT_VERSION_ID, CONTENT_DIGEST, STORAGE} & metadata.keys()
        if protected:
            raise ValueError(f"version metadata cannot overwrite {sorted(protected)}")

        with self._lock:
            data = self._resources([(resource_type, resource_id)])
            resource_data = data.get(resource_type, {}).get(resource_id)
            if not resource_data:
                return False
            for record in resource_data.get("versions", []):
                if record.get("version") == version:
                    record.update(metadata)
                    self._save_versions(data)
                    record_project_activity(self.project_path)
                    return True
            return False

    def get_version_metadata(self, resource_type: str, resource_id: str, version: int, key: str) -> Any | None:
        """Read a metadata key on the given version record; None when the record or key does not exist."""
        info = self.get_versions(resource_type, resource_id)
        for v in info["versions"]:
            if v["version"] == version:
                return v.get(key)
        return None

    def get_version_file_url(self, resource_type: str, resource_id: str, version: int) -> str | None:
        """
        Get the file URL of the given version

        Args:
            resource_type: resource type
            resource_id: resource ID
            version: version number

        Returns:
            File URL, None when it does not exist


        Args:

        Returns:
        """
        info = self.get_versions(resource_type, resource_id)
        for v in info["versions"]:
            if v["version"] == version:
                return v.get("file_url")
        return None

    def get_version_prompt(self, resource_type: str, resource_id: str, version: int) -> str | None:
        """
        Get the prompt of the given version

        Args:
            resource_type: resource type
            resource_id: resource ID
            version: version number

        Returns:
            Prompt text, None when it does not exist


        Args:

        Returns:
        """
        info = self.get_versions(resource_type, resource_id)
        for v in info["versions"]:
            if v["version"] == version:
                return v.get("prompt")
        return None

    def get_version_created_at(self, resource_type: str, resource_id: str, version: int) -> str | None:
        """
        Get the storage time of the given version (ISO8601)

        When restoring a historical version, used to write that version's original generation time back into
        generated_assets instead of stamping "now": what is restored is old content, so derived checks such as voice must
        hold against the old time.

        Args:
            resource_type: resource type
            resource_id: resource ID
            version: version number

        Returns:
            ISO8601 timestamp, None when it does not exist



        Args:

        Returns:
        """
        value = self.get_version_metadata(resource_type, resource_id, version, "created_at")
        return value if isinstance(value, str) else None

    def has_versions(self, resource_type: str, resource_id: str) -> bool:
        """
        Check whether the resource has version records

        Args:
            resource_type: resource type
            resource_id: resource ID

        Returns:
            Whether there are version records


        Args:

        Returns:
        """
        return self.get_current_version(resource_type, resource_id) > 0


def selected_manual_upload_snapshot(history: object, resource_type: str) -> str | None:
    """The managed snapshot of a resource's selected version when that version is a manual upload.

    ``history`` is one resource's entry in ``versions.json``.  Returns ``None``
    when nothing is selected, the selected record is not a manual upload, or its
    snapshot path lies outside the resource type's history bucket.  Whether the
    snapshot still matches the formal file is the caller's comparison.
    """

    if not isinstance(history, Mapping):
        return None
    selected_version = history.get("current_version")
    if type(selected_version) is not int or selected_version <= 0:
        return None
    records = history.get("versions")
    if not isinstance(records, list):
        return None
    selected = next(
        (record for record in records if isinstance(record, Mapping) and record.get("version") == selected_version),
        None,
    )
    if selected is None or selected.get("source") != MANUAL_UPLOAD_VERSION_SOURCE:
        return None
    snapshot_rel = selected.get("file")
    if not isinstance(snapshot_rel, str) or not VersionManager.is_managed_snapshot_path(resource_type, snapshot_rel):
        return None
    return snapshot_rel
