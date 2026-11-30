"""Service commands for registering episode source and whole-source files (ADR 0031, 0097).

- Whole source: an uploaded or newly created source file is appended to the end of the manifest
  (:func:`register_whole_source_file`); on deletion it is removed from the manifest.
- Per-episode source: each file is registered as an episode with its own source at the end of the episode order,
  with a new episode ID (:func:`add_own_source_episode`).
- Filling in on the episode page: an episode without source becomes an episode with its own source once source is
  filled in; an episode with its own source has its source rewritten; a cut episode's episode file is derived and is
  not rewritten here (:func:`set_episode_source_text`).
- Source kind (ADR 0036): drama projects record the kind together with the source when registering it, defaulting
  to novel; the kind of a whole-source file can be changed separately (:func:`set_whole_source_file_kind`).
  Changing the kind does not change the source fingerprint or touch the ledger; if it would make episodes with an
  existing script plan stale, it is confirmed first.

Writing the source and changing ``project.json`` are done under the same project lock
(``ProjectManager.locked_source_registration``).
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from lib.episode.episode_ids import allocate_episode_ids
from lib.episode.episode_ledger import SOURCE_TEXT_SUFFIXES, normalize_source_text, parse_positive_episode_num
from lib.episode.episode_paths import episode_script_relpath, episode_source_path, episode_source_relpath
from lib.episode.episode_sources import (
    SOURCE_ORIGIN_FIELD,
    SourceOrigin,
    append_whole_source_file,
    archive_episode_file_path,
    changed_outside_service,
    discover_sources,
    episode_source_origin,
    is_episode_source_file,
    is_whole_source_file_path,
    remove_whole_source_file,
    whole_source_files,
)
from lib.episode.source_kinds import (
    DEFAULT_SOURCE_KIND,
    SourceKind,
    entry_source_kind,
    episodes_from_whole_source_file,
    record_episode_kind,
    record_whole_source_file_kind,
    source_kind_applies,
    whole_source_file_kind,
)
from lib.infra.path_safety import PathTraversalError, safe_join
from lib.script import script_review

if TYPE_CHECKING:
    from lib.project.project_manager import ProjectManager


class EpisodeSourceError(ValueError):
    """Episode source registration rejected; ``code`` is a stable reason code that entry points map to status codes and copy."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def register_whole_source_file(
    project: dict[str, Any], rel: str, *, index: int | None = None, source_kind: SourceKind | None = None
) -> bool:
    """Register a source file directly under ``source/`` into the whole source; returns whether it was added.

    ``index`` is the file's index in the manifest after registration; appended at the end by default. Not registered
    when already registered, not a source file name (dot / underscore prefix, extension not .txt / .md), or it is the
    episode file of some episode in the ledger. Newly registered files in drama projects record ``source_kind``,
    defaulting to novel; already registered files keep their kind.
    """
    if not is_whole_source_file_path(rel) or is_episode_source_file(project, rel):
        return False
    added = append_whole_source_file(project, rel, index=index)
    if added:
        record_whole_source_file_kind(project, rel, source_kind)
    return added


def unregister_source_file(project: dict[str, Any], rel: str) -> None:
    """Registration handling before deleting a source file: remove it from the whole-source manifest; when it is the episode file of an episode with its own source, that episode becomes one without source.

    Episode files of cut episodes are derived by episode planning; their deletion is refused.
    """
    raw_episodes = project.get("episodes")
    owners = [
        entry
        for entry in (raw_episodes if isinstance(raw_episodes, list) else [])
        if isinstance(entry, dict)
        and (episode := parse_positive_episode_num(entry.get("episode"))) is not None
        and episode_source_relpath(episode) == rel
    ]
    if any(episode_source_origin(entry) is SourceOrigin.WHOLE_SOURCE for entry in owners):
        raise EpisodeSourceError("episode_source_derived", f"{rel} is the episode file of a cut episode, derived by episode planning; it cannot be deleted directly")
    remove_whole_source_file(project, rel)
    for entry in owners:
        if episode_source_origin(entry) is SourceOrigin.OWN:
            entry[SOURCE_ORIGIN_FIELD] = SourceOrigin.NONE.value


def _restore_file(path: Path, content: bytes | None) -> None:
    """Restore ``path`` to ``content``; ``content`` being None means the file did not exist before."""
    if content is None:
        # on undo, remove a file that did not exist before the transaction
        path.unlink(missing_ok=True)  # hard-delete: rollback -- 撤销时移除事务前不存在的文件
    else:
        path.write_bytes(content)


def write_episode_source_file(
    project_dir: Path, episode: int, text: str, *, archive_existing: bool, undo: ExitStack
) -> None:
    """Write the episode file and register the undo in ``undo``. With ``archive_existing``, a same-named file already on disk is not this episode's source and is renamed as a backup before writing."""
    path = episode_source_path(project_dir, episode)
    if path.is_symlink():
        raise EpisodeSourceError("episode_source_symlink", f"Episode (id={episode}) file is a symlink; refusing to write")
    previous: bytes | None = None
    if archive_existing and path.exists():
        archived = archive_episode_file_path(path)
        path.rename(archived)
        undo.callback(archived.rename, path)
    elif path.exists():
        previous = path.read_bytes()
    undo.callback(_restore_file, path, previous)
    path.write_text(text, encoding="utf-8", newline="\n")


def _require_text(text: str) -> str:
    normalized = normalize_source_text(text)
    if not normalized.strip():
        raise EpisodeSourceError("episode_source_empty", "Episode source text cannot be empty")
    return normalized


def add_own_source_episode(
    project_dir: Path,
    project: dict[str, Any],
    text: str,
    *,
    undo: ExitStack,
    title: str = "",
    source_kind: SourceKind | None = None,
) -> int:
    """Within a ``locked_source_registration`` block, register an episode with its own source: allocate a new episode ID, write the episode file, append it to the end of the episode order.

    An unregistered ``episode_N.txt`` on disk with the same name as the new episode ID is first renamed as a backup, not
    overwritten. Entries in drama projects record ``source_kind``, defaulting to novel. Returns the new episode ID.
    """
    normalized = _require_text(text)
    (episode,) = allocate_episode_ids(project, 1)
    write_episode_source_file(project_dir, episode, normalized, archive_existing=True, undo=undo)
    raw_episodes = project.get("episodes")
    episodes = list(raw_episodes) if isinstance(raw_episodes, list) else []
    entry: dict[str, Any] = {
        "episode": episode,
        "title": title,
        "script_file": episode_script_relpath(episode),
        SOURCE_ORIGIN_FIELD: SourceOrigin.OWN.value,
    }
    record_episode_kind(project, entry, source_kind)
    episodes.append(entry)
    project["episodes"] = episodes
    return episode


@dataclass(frozen=True)
class EpisodeSourceWrite:
    """Result of writing this episode's source from the episode page."""

    #: Written. False means the kind change still needs confirmation; neither the source nor the kind was written.
    applied: bool
    origin: SourceOrigin
    #: Episodes whose script plan would become stale because of the kind change: this episode when it already has a script plan and the kind changed.
    affected_episodes: list[int]


def set_episode_source_text(
    pm: ProjectManager,
    project_name: str,
    episode: int,
    text: str,
    *,
    source_kind: SourceKind | None = None,
    confirm: bool = False,
) -> EpisodeSourceWrite:
    """Fill in or rewrite this episode's source from the episode page: write the episode file; an episode without source becomes one with its own source.

    A cut episode's episode file is derived from the ledger, changes must go through episode planning, so it is
    refused here. When an episode without source happens to have a same-named file on disk, that file is not this
    episode's source and is renamed as a backup before writing. Drama projects also record ``source_kind``: when
    omitted the existing kind is kept, and novel is recorded when there is none. When changing the kind would make the
    script plan of this episode, already in production (has a script plan), stale, nothing is written if ``confirm`` is
    False.
    """
    normalized = _require_text(text)
    project_dir = pm.get_project_path(project_name)
    with pm.locked_source_registration(project_name) as (_source_dir, project, undo):
        raw_episodes = project.get("episodes")
        entry = next(
            (
                item
                for item in (raw_episodes if isinstance(raw_episodes, list) else [])
                if isinstance(item, dict) and parse_positive_episode_num(item.get("episode")) == episode
            ),
            None,
        )
        if entry is None:
            raise EpisodeSourceError("episode_not_found", f"Episode (id={episode}) is not in the ledger")
        origin = episode_source_origin(entry)
        if origin is SourceOrigin.WHOLE_SOURCE:
            raise EpisodeSourceError(
                "episode_source_derived",
                f"Episode (id={episode}) is cut from the whole source; its text is derived by episode planning and cannot be rewritten directly",
            )
        affected = (
            [episode]
            if source_kind is not None
            and source_kind_applies(project)
            and (entry_source_kind(project, entry) or DEFAULT_SOURCE_KIND) != source_kind
            and (plan := script_review.script_plan_path(project_dir, project, episode)) is not None
            and plan.is_file()
            else []
        )
        if affected and not confirm:
            return EpisodeSourceWrite(applied=False, origin=origin, affected_episodes=affected)
        write_episode_source_file(
            project_dir, episode, normalized, archive_existing=origin is SourceOrigin.NONE, undo=undo
        )
        entry[SOURCE_ORIGIN_FIELD] = SourceOrigin.OWN.value
        record_episode_kind(project, entry, source_kind)
    return EpisodeSourceWrite(applied=True, origin=SourceOrigin.OWN, affected_episodes=affected)


def _unregistered_source_path(project_dir: Path, project: dict[str, Any], filename: str) -> Path:
    """An unregistered text file under ``source/``; rejected when the file name is invalid, the file does not exist or is already registered."""
    path = PurePosixPath(filename)
    rel = f"source/{filename}"
    if (
        len(path.parts) != 1
        or filename in {".", ".."}
        or filename.startswith(".")
        or "\\" in filename
        or path.suffix.lower() not in SOURCE_TEXT_SUFFIXES
    ):
        raise EpisodeSourceError("source_file_not_found", f"No such source file: {filename}")
    try:
        # On Windows a single-segment name with a drive letter like "C:x.txt" would join outside the project; leave it to safe_join to detect escaping
        safe_join(project_dir / "source", filename)
    except PathTraversalError as exc:
        raise EpisodeSourceError("source_file_not_found", f"No such source file: {filename}") from exc
    source_path = project_dir / "source" / filename
    if source_path.is_symlink() or not source_path.is_file():
        raise EpisodeSourceError("source_file_not_found", f"No such source file: {filename}")
    if rel in whole_source_files(project) or is_episode_source_file(project, rel):
        raise EpisodeSourceError("source_file_registered", f"Source file is already registered: {filename}")
    return source_path


def _read_source_bytes(path: Path) -> tuple[bytes, str]:
    """Read a source file's raw bytes and UTF-8 text; rejected when it cannot be read or is not UTF-8."""
    try:
        raw = path.read_bytes()
        return raw, raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise EpisodeSourceError("source_file_unreadable", f"Source file is not readable UTF-8 text: {path.name}") from exc


def adopt_source_file_as_whole_source(pm: ProjectManager, project_name: str, filename: str) -> None:
    """Add an unregistered file under ``source/`` to the whole source, appended to the end of the manifest."""
    project_dir = pm.get_project_path(project_name)
    with pm.locked_source_registration(project_name) as (_source_dir, project, _undo):
        path = _unregistered_source_path(project_dir, project, filename)
        rel = f"source/{filename}"
        if not is_whole_source_file_path(rel):
            raise EpisodeSourceError("source_name_not_whole_source", f"This file name cannot be used as a whole source: {filename}")
        _read_source_bytes(path)
        append_whole_source_file(project, rel)
        record_whole_source_file_kind(project, rel, None)


def adopt_source_file_as_episode(pm: ProjectManager, project_name: str, filename: str, episode: int | None) -> int:
    """Use an unregistered file under ``source/`` as an episode's source; returns that episode's episode ID.

    When ``episode`` is None it is registered as a new episode with its own source at the end of the episode order;
    otherwise it fills this episode, which must be an episode without source.
    After the file content is written into the episode file, the original file is deleted; if the registration is not
    written back, the episode file is undone and the original file is put back with its original bytes.
    """
    project_dir = pm.get_project_path(project_name)
    with pm.locked_source_registration(project_name) as (_source_dir, project, undo):
        path = _unregistered_source_path(project_dir, project, filename)
        original, decoded = _read_source_bytes(path)
        text = _require_text(decoded)
        entry: dict[str, Any] | None = None
        if episode is not None:
            raw_episodes = project.get("episodes")
            entry = next(
                (
                    item
                    for item in (raw_episodes if isinstance(raw_episodes, list) else [])
                    if isinstance(item, dict) and parse_positive_episode_num(item.get("episode")) == episode
                ),
                None,
            )
            if entry is None:
                raise EpisodeSourceError("episode_not_found", f"Episode (id={episode}) is not in the ledger")
            if episode_source_origin(entry) is not SourceOrigin.NONE:
                raise EpisodeSourceError("episode_source_present", f"Episode (id={episode}) already has source text")
        # Delete the original file before writing the episode file: when the original file happens to have the same name as the target episode file, the write is not treated as a placeholder file to be renamed as a backup
        # source file adopted as episode source: the full text is written into that episode's source file with NFC and unified line breaks, no text is lost, equivalent to a move
        path.unlink()  # hard-delete: derived -- 源文件作为集原文采纳：全文按 NFC 与统一换行写入该集的原文文件，文本不丢，等同移动
        undo.callback(_restore_file, path, original)
        if entry is None or episode is None:
            return add_own_source_episode(project_dir, project, text, undo=undo)
        write_episode_source_file(project_dir, episode, text, archive_existing=True, undo=undo)
        entry[SOURCE_ORIGIN_FIELD] = SourceOrigin.OWN.value
        record_episode_kind(project, entry, None)
        return episode


@dataclass(frozen=True)
class SourceKindChange:
    """Result of changing the kind of a whole-source file."""

    changed: bool
    applied: bool
    #: Cut episodes whose script plan would become stale because of the kind change (source range starts in this file, script plan exists), in episode order.
    affected_episodes: list[int]


def set_whole_source_file_kind(
    pm: ProjectManager, project_name: str, filename: str, source_kind: SourceKind, *, confirm: bool
) -> SourceKindChange:
    """Change the kind of the whole-source file ``source/<filename>``.

    Only the record on the manifest item is changed, not the source fingerprint, and the ledger is untouched. Rejected
    when the file was changed outside the service and the episode ledger has not been updated yet. When it would make
    the script plan of episodes already in production (with a script plan) stale, nothing is written if ``confirm`` is
    False and only those episodes are returned; when there are none it is written directly. Only drama projects have
    kinds.
    """
    project_dir = pm.get_project_path(project_name)
    rel = f"source/{filename}"
    with pm.locked_source_registration(project_name) as (_source_dir, project, _undo):
        if not source_kind_applies(project):
            raise EpisodeSourceError("source_kind_not_applicable", "Only drama projects have source file kinds")
        if rel not in whole_source_files(project):
            raise EpisodeSourceError("source_file_not_found", f"The whole source has no such file: {filename}")
        if whole_source_file_kind(project, rel) == source_kind:
            return SourceKindChange(changed=False, applied=False, affected_episodes=[])
        if any(
            doc.rel_path == rel and changed_outside_service(project_dir, project, doc)
            for doc in discover_sources(project_dir, project)
        ):
            raise EpisodeSourceError("source_changed_outside", f"Source file was changed outside the service: {filename}")
        affected = [
            episode
            for episode in episodes_from_whole_source_file(project, rel)
            if (plan := script_review.script_plan_path(project_dir, project, episode)) is not None and plan.is_file()
        ]
        if affected and not confirm:
            return SourceKindChange(changed=True, applied=False, affected_episodes=affected)
        record_whole_source_file_kind(project, rel, source_kind)
    return SourceKindChange(changed=True, applied=True, affected_episodes=affected)


__all__ = [
    "EpisodeSourceError",
    "EpisodeSourceWrite",
    "SourceKindChange",
    "add_own_source_episode",
    "adopt_source_file_as_episode",
    "adopt_source_file_as_whole_source",
    "register_whole_source_file",
    "set_episode_source_text",
    "set_whole_source_file_kind",
    "unregister_source_file",
    "write_episode_source_file",
]
