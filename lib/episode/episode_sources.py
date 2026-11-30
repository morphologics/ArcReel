"""Episode source origins and the whole-source file manifest: registered explicitly by the project, not inferred from the contents of the ``source/`` directory (ADR 0031, 0097).

- Each ledger entry records where its episode source comes from in :data:`SOURCE_ORIGIN_FIELD`: cut from the whole
  source, own source, or no source.
  The episode file ``source/episode_N.txt`` of an episode cut from the whole source is derived from the ledger; the
  episode file of an episode with its own source is that episode's source; an episode without source has no episode
  file, even if ``source/`` happens to contain a same-named file.
- The top-level ``project.json`` field :data:`WHOLE_SOURCE_FILES_KEY` lists the files of the whole source in the
  order set by the creator; new files are appended at the end. Files in ``source/`` that are not registered are not
  part of the whole source and are not the source of any episode.
- The start of continued planning is derived from the ledger: the end of the last cut episode by source position
  (file order in the manifest, then in-file offset); no separate cursor is stored.
- Files on which cut episodes are registered keep a normalized text snapshot under ``source/snapshots/``, the
  alignment baseline when a file is changed outside the service.

This module only reads and writes the in-memory form of ``project.json`` and the snapshot files, and takes no lock;
callers use it under the project lock.
"""

from __future__ import annotations

import json
import logging
import unicodedata
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Any, TypeGuard

from lib.episode.episode_ledger import (
    SOURCE_FINGERPRINTS_KEY,
    SOURCE_TEXT_SUFFIXES,
    SourceDoc,
    SourceSpan,
    compute_source_fingerprints,
    discover_episode_file_aliases,
    is_derived_episode_name,
    mismatched_source_fingerprints,
    normalize_source_text,
    parse_positive_episode_num,
    parse_source_range,
)
from lib.episode.episode_paths import episode_source_relpath

logger = logging.getLogger(__name__)

SOURCE_ORIGIN_FIELD = "source_origin"

#: Top-level ``project.json`` field: the whole-source file manifest, with elements like ``{"source_file": "source/novel.txt"}``.
WHOLE_SOURCE_FILES_KEY = "whole_source_files"

SOURCE_SNAPSHOTS_DIR = "source/snapshots"

#: Top-level ``project.json`` field: whether the whole source still has source not yet planned into episodes (the conclusion of :func:`source_remaining`).
#: ``ProjectManager`` records it from the source at the time it writes ``project.json``; the project list uses it to decide "completed" without reading the source;
#: when the source is changed outside ArcReel and the ledger has not been updated yet, it may briefly disagree with the workflow status.
SOURCE_REMAINING_KEY = "source_remaining"


class SourceOrigin(StrEnum):
    """一集的集原文来源。"""

    WHOLE_SOURCE = "whole_source"
    #: A source uploaded per episode or typed in directly by the creator; the episode file is that episode's source.
    OWN = "own"
    NONE = "none"


SOURCE_ORIGINS: tuple[str, ...] = tuple(origin.value for origin in SourceOrigin)


def episode_source_origin(entry: Mapping[str, Any]) -> SourceOrigin:
    """The episode source origin recorded on the entry.

    When the field is missing or has an invalid value, entries with a ``source_range`` field (whether its structure is
    complete or not) are treated as cut from the whole source, and the rest as without source; whether an episode file
    exists on disk is not considered. A structurally corrupt source range therefore still falls under the cut episode
    checks and is not let through as an episode without source.
    """
    raw = entry.get(SOURCE_ORIGIN_FIELD)
    if isinstance(raw, str) and raw in SOURCE_ORIGINS:
        return SourceOrigin(raw)
    return SourceOrigin.WHOLE_SOURCE if entry.get("source_range") is not None else SourceOrigin.NONE


def is_cut_episode(entry: Mapping[str, Any]) -> bool:
    """Whether the entry is an episode cut from the whole source (including leftover episodes from the old split flow without a source range record)."""
    return episode_source_origin(entry) is SourceOrigin.WHOLE_SOURCE


def legacy_cut_episode_ids(project: Mapping[str, Any]) -> list[int]:
    """Episode IDs cut from the whole source but without a source range record (leftover episodes from the old split flow), in episode order.

    Such episodes are consumed as usual, but continued planning cannot be based on them: episode planning refuses to run
    when it meets them, and replanning has to start from episode 1. Episodes with their own source and episodes without
    source do not occupy the whole source in the first place and are not included.
    """
    ids: list[int] = []
    for entry in _entries(project):
        episode_id = parse_positive_episode_num(entry.get("episode"))
        if episode_id is not None and is_cut_episode(entry) and parse_source_range(entry) is None:
            ids.append(episode_id)
    return ids


def first_cut_episode_id(project: Mapping[str, Any]) -> int | None:
    """Episode ID of the first cut episode in episode order; resetting from it is a full reset."""
    return next(
        (parse_positive_episode_num(entry.get("episode")) for entry in _entries(project) if is_cut_episode(entry)),
        None,
    )


def episode_entry(project: Mapping[str, Any], episode_id: int) -> Mapping[str, Any] | None:
    """The first entry in the ledger whose episode ID is ``episode_id``."""
    return next(
        (entry for entry in _entries(project) if parse_positive_episode_num(entry.get("episode")) == episode_id),
        None,
    )


def is_episode_source_file(project: Mapping[str, Any], rel: str) -> bool:
    """Whether ``rel`` is the episode file ``source/episode_N.txt`` of some episode in the ledger (derived or own source).

    An episode without source has no episode file; a same-named file on disk does not count.
    """
    return any(
        (episode_id := parse_positive_episode_num(entry.get("episode"))) is not None
        and rel == episode_source_relpath(episode_id)
        and episode_source_origin(entry) is not SourceOrigin.NONE
        for entry in _entries(project)
    )


def _entries(project: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    raw = project.get("episodes")
    return [entry for entry in raw if isinstance(entry, Mapping)] if isinstance(raw, list) else []


def is_whole_source_file_path(value: object) -> TypeGuard[str]:
    """A project-relative POSIX path directly under ``source/``, with a valid extension and no dot / underscore prefix.

    ``episode_N.txt`` is reserved for episode files: planning writes cut episodes' episode files by episode ID, so a
    whole-source file with that name would be overwritten.
    """
    if not isinstance(value, str) or "\\" in value:
        return False
    path = PurePosixPath(value)
    return (
        len(path.parts) == 2
        and path.parts[0] == "source"
        and not path.name.startswith((".", "_"))
        and path.suffix.lower() in SOURCE_TEXT_SUFFIXES
        and not is_derived_episode_name(path.name)
    )


def whole_source_files(project: Mapping[str, Any]) -> list[str]:
    """Files of the whole source (project-relative paths), in manifest order; malformed or duplicate elements are skipped."""
    raw = project.get(WHOLE_SOURCE_FILES_KEY)
    files: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        rel = item.get("source_file") if isinstance(item, Mapping) else None
        if is_whole_source_file_path(rel) and rel not in files:
            files.append(rel)
    return files


def append_whole_source_file(project: dict[str, Any], rel: str, *, index: int | None = None) -> bool:
    """Register a file in the whole-source manifest; left as is when already in the manifest; returns whether it was added.

    ``index`` is the file's index in :func:`whole_source_files` after registration; appended at the end when omitted or
    past the end, negative values are treated as 0.
    """
    if not is_whole_source_file_path(rel):
        raise ValueError(f"Whole-source files must sit directly under source/ and be .txt / .md: {rel}")
    files = whole_source_files(project)
    if rel in files:
        return False
    raw = project.get(WHOLE_SOURCE_FILES_KEY)
    items = list(raw) if isinstance(raw, list) else []
    position = len(items)
    if index is not None and index < len(files):
        # The manifest may contain malformed or duplicate elements; locate the insertion point in the original list by the valid files
        anchor = files[max(index, 0)]
        position = next(
            i for i, item in enumerate(items) if isinstance(item, Mapping) and item.get("source_file") == anchor
        )
    items.insert(position, {"source_file": rel})
    project[WHOLE_SOURCE_FILES_KEY] = items
    return True


def remove_whole_source_file(project: dict[str, Any], rel: str) -> bool:
    """Remove a file from the whole-source manifest; returns whether it was removed."""
    raw = project.get(WHOLE_SOURCE_FILES_KEY)
    if not isinstance(raw, list):
        return False
    kept = [item for item in raw if not (isinstance(item, Mapping) and item.get("source_file") == rel)]
    if len(kept) == len(raw):
        return False
    project[WHOLE_SOURCE_FILES_KEY] = kept
    return True


def _read_text_or_none(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("failed to read source file, treating it as missing: %s: %s", path, exc)
        return None


def discover_sources(project_dir: Path, project: Mapping[str, Any]) -> list[SourceDoc]:
    """The files of the whole source, giving the normalized full text in manifest order.

    Unreadable files (missing, symlink, not UTF-8) are skipped; when the ``source/`` directory itself is a symlink or
    directory junction, it is treated as having no source.
    """
    source_dir = project_dir / "source"
    if source_dir.is_symlink() or source_dir.is_junction() or not source_dir.is_dir():
        return []
    docs: list[SourceDoc] = []
    for rel in whole_source_files(project):
        path = project_dir / rel
        if path.is_symlink() or not path.is_file():
            continue
        text = _read_text_or_none(path)
        if text is not None:
            docs.append(SourceDoc(rel_path=rel, text=normalize_source_text(text)))
    return docs


def planning_start(project: Mapping[str, Any], docs: list[SourceDoc]) -> tuple[str, int] | None:
    """Start of continued planning: the end of the last cut episode by source position; the start of the first file when there are no cut episodes yet.

    Cut episodes whose source range end file is not in ``docs`` do not take part in the derivation; files are matched by
    their NFC-normalized paths. Returns None when the whole source has no files.
    """
    order = {unicodedata.normalize("NFC", doc.rel_path): index for index, doc in enumerate(docs)}
    last: tuple[int, int] | None = None
    for entry in _entries(project):
        if not is_cut_episode(entry):
            continue
        span = parse_source_range(entry)
        index = None if span is None else order.get(unicodedata.normalize("NFC", span.end_file))
        if span is None or index is None:
            continue
        if last is None or (index, span.end) > last:
            last = (index, span.end)
    if last is not None:
        return docs[last[0]].rel_path, last[1]
    return (docs[0].rel_path, 0) if docs else None


@dataclass(frozen=True)
class CutPlacement:
    """A cut episode's position in the whole source: start ``(file_index, start)``, end ``(end_file_index, end)`` (exclusive).

    Indices refer to files in ``docs``; offsets are indices within each file. A source range may span files; the files
    in between belong entirely to this episode.
    """

    episode: int
    file_index: int
    start: int
    end_file_index: int
    end: int

    @property
    def position(self) -> tuple[int, int]:
        """Sort key by source position: the start's file order, then in-file offset."""
        return self.file_index, self.start

    @property
    def end_position(self) -> tuple[int, int]:
        """Key of the end by source position."""
        return self.end_file_index, self.end

    @property
    def crosses_files(self) -> bool:
        return self.end_file_index != self.file_index

    def portion(self, file_index: int, length: int) -> tuple[int, int] | None:
        """The part ``[start, end)`` of this episode within file number ``file_index`` (length ``length``); None when it does not pass through this file."""
        if not self.file_index <= file_index <= self.end_file_index:
            return None
        return (
            self.start if file_index == self.file_index else 0,
            self.end if file_index == self.end_file_index else length,
        )


def placement_text(docs: Sequence[SourceDoc], placement: CutPlacement) -> str:
    """A cut episode's source: the text from start to end, joined along file order."""
    parts: list[str] = []
    for index in range(placement.file_index, placement.end_file_index + 1):
        text = docs[index].text
        portion = placement.portion(index, len(text))
        if portion is not None:
            parts.append(text[portion[0] : portion[1]])
    return "".join(parts)


def span_text(texts: Mapping[str, str], order: Sequence[str], span: SourceSpan) -> str | None:
    """The text of a source range in the ledger: ``texts`` are the files' normalized full texts, ``order`` is the whole-source file order.

    A range within a single file ignores ``order``. Across files, returns None when the start or end file is not in
    ``order``, they are in reverse order, or the file text is missing or an offset is out of bounds.
    """
    if not span.crosses_files:
        text = texts.get(span.source_file)
        return text[span.start : span.end] if text is not None and 0 <= span.start <= span.end <= len(text) else None
    if span.source_file not in order or span.end_file not in order:
        return None
    first, last = order.index(span.source_file), order.index(span.end_file)
    if last < first:
        return None
    parts: list[str] = []
    for index in range(first, last + 1):
        text = texts.get(order[index])
        if text is None:
            return None
        lo = span.start if index == first else 0
        hi = span.end if index == last else len(text)
        if not 0 <= lo <= hi <= len(text):
            return None
        parts.append(text[lo:hi])
    return "".join(parts)


def cut_episode_placements(project: Mapping[str, Any], docs: list[SourceDoc]) -> dict[int, CutPlacement]:
    """Cut episodes that can be placed in the whole source, indexed by episode ID.

    Not placed when the start or end file is not in ``docs``, the end file comes before the start file, or the start is
    out of bounds; files are matched by their NFC-normalized paths. Sorted by source position; those overlapping the
    previous episode are not placed. An end beyond the file length is clipped to the end of the file. The "Episodes"
    view and manual split identify episodes by the same placement.
    """
    order = {unicodedata.normalize("NFC", doc.rel_path): index for index, doc in enumerate(docs)}
    candidates: list[CutPlacement] = []
    for entry in _entries(project):
        episode = parse_positive_episode_num(entry.get("episode"))
        span = parse_source_range(entry)
        if episode is None or span is None or not is_cut_episode(entry):
            continue
        first = order.get(unicodedata.normalize("NFC", span.source_file))
        last = order.get(unicodedata.normalize("NFC", span.end_file))
        if first is None or last is None or last < first:
            continue
        if span.start < 0 or span.start > len(docs[first].text) or span.end < 0:
            continue
        if first == last and span.end < span.start:
            continue
        candidates.append(
            CutPlacement(
                episode=episode,
                file_index=first,
                start=span.start,
                end_file_index=last,
                end=min(span.end, len(docs[last].text)),
            )
        )
    placed: dict[int, CutPlacement] = {}
    cursor = (0, 0)
    for item in sorted(candidates, key=lambda p: (p.position, p.end_position)):
        if item.position < cursor or item.episode in placed:
            continue
        placed[item.episode] = item
        cursor = item.end_position
    return placed


def unsplit_range_ending_at(
    placements: Mapping[int, CutPlacement], *, file_index: int, end: int
) -> tuple[int, int] | None:
    """The unsplit stretch ``[start, end)`` ending at ``end`` in the file: starting from the end of the nearest preceding cut episode in this file (from the file start when there is none).

    Returns None when ``end`` falls within some cut episode's source.
    """
    ends_before = 0
    for p in placements.values():
        if not p.file_index <= file_index <= p.end_file_index:
            continue
        low = p.start if p.file_index == file_index else 0
        high = p.end if p.end_file_index == file_index else None
        if low < end and (high is None or end < high):
            return None
        if high is not None and high <= end:
            ends_before = max(ends_before, high)
    return ends_before, end


def cut_insert_index(
    entries: Sequence[object], placements: Mapping[int, CutPlacement], position: tuple[int, int]
) -> int:
    """Insertion index in the ledger for a new cut episode at source position ``position``.

    Placed after the nearest preceding cut episode by source position; when there is none before, before the nearest
    following cut episode; when no cut episode is placed at all, after the last cut episode; when the ledger has no cut
    episodes yet, at the end.
    """
    ordered = sorted(placements.values(), key=lambda p: p.position)
    before = [p for p in ordered if p.position < position]
    after = [p for p in ordered if p.position >= position]

    def _index(episode: int) -> int:
        return next(
            i
            for i, entry in enumerate(entries)
            if isinstance(entry, Mapping) and parse_positive_episode_num(entry.get("episode")) == episode
        )

    if before:
        return _index(before[-1].episode) + 1
    if after:
        return _index(after[0].episode)
    return next(
        (
            i + 1
            for i in range(len(entries) - 1, -1, -1)
            if isinstance(entry := entries[i], Mapping) and is_cut_episode(entry)
        ),
        len(entries),
    )


def unplanned_text_remains(project: Mapping[str, Any], docs: list[SourceDoc]) -> bool:
    """Whether there is still non-whitespace source after the planning start."""
    start = planning_start(project, docs)
    if start is None:
        return False
    rel, offset = start
    index = next(i for i, doc in enumerate(docs) if doc.rel_path == rel)
    if docs[index].text[offset:].strip():
        return True
    return any(doc.text.strip() for doc in docs[index + 1 :])


def source_fingerprints_diverged(project: Mapping[str, Any], docs: list[SourceDoc]) -> bool:
    """The source was changed after episode planning: the recorded source fingerprints do not match the current source."""
    return bool(mismatched_source_fingerprints(project.get(SOURCE_FINGERPRINTS_KEY), docs))


def source_remaining(project: Mapping[str, Any], docs: list[SourceDoc]) -> bool:
    """The whole source still has source not yet planned into episodes; the next step is to continue episode planning.

    There is non-whitespace whole source, and either the source was changed after planning (planning turns into a
    reset), or there is still non-whitespace source after the planning start.
    Ad projects have no episode planning, so it is always False. Both "continue episode planning" in the workflow status
    and "completed" in the project list use this decision.
    """
    if project.get("content_mode") == "ad" or not any(doc.text.strip() for doc in docs):
        return False
    return source_fingerprints_diverged(project, docs) or unplanned_text_remains(project, docs)


def source_planning_inputs(project: Mapping[str, Any]) -> str:
    """All inputs of :func:`source_remaining` in ``project.json``, serialized as a comparable string.

    Writers use it to decide whether a change could alter the conclusion; if not, the source need not be reread.
    """
    episodes = [
        {key: entry.get(key) for key in ("episode", SOURCE_ORIGIN_FIELD, "source_range")} for entry in _entries(project)
    ]
    return json.dumps(
        [
            project.get("content_mode"),
            project.get(WHOLE_SOURCE_FILES_KEY),
            project.get(SOURCE_FINGERPRINTS_KEY),
            episodes,
        ],
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )


def record_source_remaining(project_dir: Path, project: dict[str, Any]) -> None:
    """Write the conclusion of :func:`source_remaining`, based on the whole source on disk, into :data:`SOURCE_REMAINING_KEY` of ``project``."""
    project[SOURCE_REMAINING_KEY] = source_remaining(project, discover_sources(project_dir, project))


def stored_source_remaining(project: Mapping[str, Any]) -> bool:
    """:data:`SOURCE_REMAINING_KEY` recorded in ``project.json``; missing or non-boolean counts as no remaining source."""
    return project.get(SOURCE_REMAINING_KEY) is True


def archive_episode_file_path(path: Path) -> Path:
    """Backup path of an episode file: underscore prefix + ``.bak`` suffix, with a sequence number appended on name clashes.

    The underscore prefix and ``.bak`` suffix make the backup file neither a whole-source file name nor a match for
    ``episode_N.txt``.
    """
    base = f"_{path.name}"
    candidate = path.with_name(f"{base}.bak")
    index = 1
    # exists() returns False for dangling symlinks, and the backup path itself may be a dangling link, so it must also count as taken
    while candidate.exists() or candidate.is_symlink():
        candidate = path.with_name(f"{base}.{index}.bak")
        index += 1
    return candidate


@dataclass
class EpisodeFileArchives:
    project_dir: Path
    episode_ids: Collection[int]
    other_paths: Collection[Path]
    source_files: Collection[str] = ()
    targets: dict[Path, Path] = field(default_factory=dict, init=False)
    _prepared: bool = field(default=False, init=False)

    def prepare_protected_paths(self) -> list[Path]:
        self._prepared = True
        self.targets = {}
        snapshot_paths = source_snapshot_transaction_paths(self.project_dir, self.source_files)
        source_dir = self.project_dir / "source"
        if not self.episode_ids or source_dir.is_symlink() or source_dir.is_junction():
            return [*self.other_paths, *snapshot_paths]
        aliases = discover_episode_file_aliases(self.project_dir)
        self.targets = {
            path: archive_episode_file_path(path) for episode in self.episode_ids for path in aliases.get(episode, ())
        }
        return [*self.other_paths, *snapshot_paths, *self.targets, *self.targets.values()]

    def apply(self) -> None:
        if not self._prepared:
            raise RuntimeError("EpisodeFileArchives.prepare_protected_paths() must be called under the lock before apply()")
        for path, target in self.targets.items():
            path.rename(target)


def source_snapshot_path(project_dir: Path, rel: str) -> Path:
    """Snapshot path of the whole-source file ``rel``."""
    return project_dir / SOURCE_SNAPSHOTS_DIR / PurePosixPath(rel).name


def source_snapshot_transaction_paths(project_dir: Path, source_files: Iterable[str]) -> list[Path]:
    """``sync_source_snapshots`` 可能改写或清理的全部快照路径（须在项目锁内收集）。"""
    paths: list[Path] = []
    snapshot_dir = project_dir / SOURCE_SNAPSHOTS_DIR
    if snapshot_dir.is_dir() and not snapshot_dir.is_symlink():
        paths.extend(path for path in snapshot_dir.iterdir() if path.is_file() or path.is_symlink())
    paths.extend(source_snapshot_path(project_dir, rel) for rel in source_files)
    return paths


def cut_episode_source_files(project: Mapping[str, Any]) -> list[str]:
    """Whole-source files on which cut episodes are registered, deduplicated in order of first appearance in episode order; intermediate files passed by episodes spanning files count too."""
    order = whole_source_files(project)
    files: list[str] = []
    for entry in _entries(project):
        span = parse_source_range(entry) if is_cut_episode(entry) else None
        if span is None:
            continue
        if span.source_file in order and span.end_file in order:
            covered = order[order.index(span.source_file) : order.index(span.end_file) + 1] or [span.source_file]
        else:
            covered = [span.source_file, span.end_file]
        for rel in covered:
            if is_whole_source_file_path(rel) and rel not in files:
                files.append(rel)
    return files


def sync_source_snapshots(
    project_dir: Path,
    project: Mapping[str, Any],
    texts: Mapping[str, str],
    *,
    refreshed: Collection[str] | None = None,
) -> None:
    """Bring the snapshots in line with the ledger: files on which cut episodes are registered get the normalized full text from ``texts``, other snapshots are deleted.

    Files not in ``texts`` keep their existing snapshot. When ``refreshed`` is given, only the files in it may overwrite
    the snapshot of a file changed outside the service; other changed files keep their snapshot, to serve as the old
    text for alignment when the episode ledger is updated. The source fingerprints in ``project`` must still be the
    records from before this write.
    """
    wanted = cut_episode_source_files(project)
    snapshot_dir = project_dir / SOURCE_SNAPSHOTS_DIR
    for rel in wanted:
        text = texts.get(rel)
        if text is None:
            continue
        if (
            refreshed is not None
            and rel not in refreshed
            and changed_outside_service(project_dir, project, SourceDoc(rel_path=rel, text=text))
        ):
            continue
        path = source_snapshot_path(project_dir, rel)
        if path.is_symlink():
            raise ValueError(f"Source snapshot must not be a symlink: {path.name}")
        if path.is_file() and _read_text_or_none(path) == text:
            continue
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    if not snapshot_dir.is_dir() or snapshot_dir.is_symlink():
        return
    keep = {PurePosixPath(rel).name for rel in wanted}
    for path in snapshot_dir.iterdir():
        if path.name not in keep and (path.is_file() or path.is_symlink()):
            # outdated whole-source snapshot; can be regenerated from the ledger
            path.unlink(missing_ok=True)  # hard-delete: derived -- 过期的整本源文快照，可由账本重新生成


def read_source_snapshot(project_dir: Path, rel: str) -> str | None:
    """Snapshot text of the whole-source file ``rel``; None when there is no snapshot, the snapshot is a symlink, or it cannot be read."""
    path = source_snapshot_path(project_dir, rel)
    if path.is_symlink() or not path.is_file():
        return None
    return _read_text_or_none(path)


def changed_outside_service(project_dir: Path, project: Mapping[str, Any], doc: SourceDoc) -> bool:
    """A readable whole-source file was changed outside the service: the recorded source fingerprint or snapshot does not match the current normalized text.

    A file with neither a recorded fingerprint nor a snapshot cannot be compared and does not count as changed.
    """
    raw = project.get(SOURCE_FINGERPRINTS_KEY)
    recorded = raw.get(doc.rel_path) if isinstance(raw, Mapping) else None
    if isinstance(recorded, str) and recorded != compute_source_fingerprints([doc])[doc.rel_path]:
        return True
    snapshot = read_source_snapshot(project_dir, doc.rel_path)
    return snapshot is not None and snapshot != doc.text


__all__ = [
    "SOURCE_ORIGINS",
    "SOURCE_ORIGIN_FIELD",
    "SOURCE_REMAINING_KEY",
    "SOURCE_SNAPSHOTS_DIR",
    "WHOLE_SOURCE_FILES_KEY",
    "CutPlacement",
    "EpisodeFileArchives",
    "SourceOrigin",
    "append_whole_source_file",
    "changed_outside_service",
    "cut_episode_placements",
    "cut_episode_source_files",
    "cut_insert_index",
    "discover_sources",
    "episode_entry",
    "episode_source_origin",
    "first_cut_episode_id",
    "is_cut_episode",
    "is_episode_source_file",
    "is_whole_source_file_path",
    "legacy_cut_episode_ids",
    "placement_text",
    "planning_start",
    "read_source_snapshot",
    "record_source_remaining",
    "remove_whole_source_file",
    "source_fingerprints_diverged",
    "source_planning_inputs",
    "source_remaining",
    "source_snapshot_path",
    "source_snapshot_transaction_paths",
    "span_text",
    "stored_source_remaining",
    "sync_source_snapshots",
    "unplanned_text_remains",
    "unsplit_range_ending_at",
    "whole_source_files",
]
