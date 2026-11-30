"""Episode ledger: data model of the episodes[] ledger fields and ledger reading helpers.

The episodes list in project.json is the single source of truth for episodes; beyond episode/title/script_file,
entries carry ledger fields (source_range / hook / outline / ledger_status) and record where the episode source
comes from (see ``lib.episode.episode_sources``). The physical ``source/episode_N.txt`` of an episode cut from the
whole source is derived; for an episode with its own source, the episode file is that episode's source.

``source_range`` is the only positional truth of a cut episode: only with it can the derived file be rebuilt from
the source and planning be continued. Episodes cut by the old split flow do not have it; they are consumed as
usual, but the planning entry point refuses to run and points to a full reset (see
``lib.episode.episode_planner`` and ``lib.episode.episode_reset``).
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from lib.episode.episode_paths import (
    EPISODE_DRAFT_DIR_PATTERN,
    SCRIPT_PLAN_PRODUCT_FILENAMES,
    episode_drafts_dir,
    episode_script_relpath,
)
from lib.infra.path_safety import safe_exists
from lib.infra.text_utils import normalize_newlines
from lib.project.project_schema import parse_project_schema_version

_STRICT_CONFIG = ConfigDict(extra="forbid")

LedgerStatus = Literal["planned", "consumed", "stale"]

#: Current status set, used by the validation layer to recognize values "not in the current status set" (tolerated, only logged as diagnostics)
LEDGER_STATUSES: tuple[str, ...] = get_args(LedgerStatus)

# ASCII digits only: \d would let through full-width and other Unicode digits, misclassifying non-pipeline output as derived episode files
_EPISODE_FILE_RE = re.compile(r"episode_([0-9]+)\.txt")
_SCRIPT_FILE_RE = re.compile(r"episode_([0-9]+)\.json")

# The single definition of "which suffixes count as source text files", shared by the whole-source manifest and other source readers
SOURCE_TEXT_SUFFIXES = {".txt", ".md"}

# Top-level project.json source fingerprint field (source relative path → sha256 of normalized text). Ledger coordinates bind
# to specific source content; the fingerprint is the evidence that "the source is unchanged". A full reset clears the ledger and the fingerprints are cleared with it.
SOURCE_FINGERPRINTS_KEY = "source_fingerprints"


# Field validation failure reasons are carried as translation keys: Pydantic can only pass reasons as strings, and DataValidator
# restores them to translatable fragments when summarizing errors, so users see the failure reason in the request language (see
# ``lib.project.data_validator._pydantic_error_summary``).
LEDGER_SOURCE_FILE_NOT_RELATIVE_KEY = "val_ledger_source_file_not_relative"
LEDGER_SOURCE_FILE_ESCAPES_KEY = "val_ledger_source_file_escapes"
LEDGER_START_AFTER_END_KEY = "val_ledger_start_after_end"


def _validate_rel_posix_path(value: str) -> str:
    """Path semantics of ``source_file``: a POSIX path relative to the project root; absolute paths / ``..`` / backslashes are rejected.

    If shape validation let these values through, consumers that read source by path could escape the project directory.
    """
    if not value or "\\" in value:
        raise ValueError(LEDGER_SOURCE_FILE_NOT_RELATIVE_KEY)
    parts = PurePosixPath(value).parts
    if PurePosixPath(value).is_absolute() or ".." in parts:
        raise ValueError(LEDGER_SOURCE_FILE_ESCAPES_KEY)
    return value


class SourceRange(BaseModel):
    """集对应的原文素材范围，可以沿整本源文的文件顺序跨文件（ADR 0097）。

    起点是 ``source_file`` 里的 ``start``，终点是 ``end_file`` 里的 ``end``（不含）；``end_file`` 缺省时与
    ``source_file`` 相同。偏移量落在 ``normalize_source_text`` 的归一化坐标系内（narration 为精确切分点，
    drama 为软素材范围），是各自文件内的下标。路径是项目根相对 POSIX 路径（如 ``source/novel.txt``）。
    两个文件之间的先后由整本源文清单决定，这里不校验。
    """

    model_config = _STRICT_CONFIG

    source_file: str
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    end_file: str | None = None

    @field_validator("source_file", "end_file")
    @classmethod
    def _check_source_file(cls, value: str | None) -> str | None:
        return None if value is None else _validate_rel_posix_path(value)

    @model_validator(mode="after")
    def _check_order(self) -> SourceRange:
        if (self.end_file is None or self.end_file == self.source_file) and self.start > self.end:
            raise ValueError(LEDGER_START_AFTER_END_KEY)
        return self


class EpisodeOutline(BaseModel):
    """drama 分集大纲：故事节点 + 下集预告语（由规划工具产出）。"""

    model_config = _STRICT_CONFIG

    story_beats: list[str] = Field(default_factory=list)
    next_episode_teaser: str | None = None


#: From this schema on, the next-episode outline takes the episode right after in episode order, and falls back to only the
#: title when there is no planning data. Older projects only appear in the migration chain: activation before v15→v16 kept the
#: "episode number + 1, nothing when there is no planning data" rule; v15→v16 plans once under each rule and rewrites only
#: script plan registrations that changed solely because the next-episode outline changed.
NEXT_EPISODE_OUTLINE_BY_ORDER_SCHEMA_VERSION = 16


def episode_outline_context(
    project: Mapping[str, Any], episode: int
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Extract ``(this episode's outline, next episode's outline)`` from the episode ledger as planning input for script content generation (script_plan).

    The outline dict contains ``title`` / ``hook`` / ``story_beats`` / ``next_episode_teaser``. When this episode's entry
    has no planning data at all (an old-style entry the planning tool has not written yet), the first item is None. The
    next episode is the one right after in episode order: its outline when it has planning data, otherwise its title; the
    second item is None when it has neither or this episode is the last one.
    Since content extraction moved earlier, this is consumed by script_plan (normalize): the script content (shot
    boundaries / spoken lines) must cover the story beats and land the episode-end hook in the final scene;
    prompt_authoring only produces visuals and no longer needs the outline.
    """

    def _entry(ep_num: int) -> Mapping[str, Any]:
        return next(
            (e for e in (project.get("episodes") or []) if isinstance(e, Mapping) and e.get("episode") == ep_num),
            {},
        )

    def _context(entry: Mapping[str, Any]) -> dict[str, Any] | None:
        raw_outline = entry.get("outline")
        outline = raw_outline if isinstance(raw_outline, Mapping) else {}
        raw_beats = outline.get("story_beats")
        # Non-list shapes (hand-edited corruption) count as missing; non-string items in the list are filtered out as well, so that a string is
        # not rendered character by character and dirty data such as numbers / None does not go into the script_plan prompt as is (same rule as the helper's fail-soft).
        story_beats = [beat for beat in raw_beats if isinstance(beat, str)] if isinstance(raw_beats, list) else []
        ctx: dict[str, Any] = {
            "title": entry.get("title"),
            "hook": entry.get("hook"),
            "story_beats": story_beats,
            "next_episode_teaser": outline.get("next_episode_teaser"),
        }
        if not ctx["hook"] and not ctx["story_beats"] and not ctx["next_episode_teaser"]:
            return None
        return ctx

    if parse_project_schema_version(project) < NEXT_EPISODE_OUTLINE_BY_ORDER_SCHEMA_VERSION:
        return _context(_entry(episode)), _context(_entry(episode + 1))

    following: Mapping[str, Any] = {}
    entries = [e for e in (project.get("episodes") or []) if isinstance(e, Mapping)]
    for index, entry in enumerate(entries[:-1]):
        if entry.get("episode") == episode:
            following = entries[index + 1]
            break
    next_context = _context(following)
    title = following.get("title")
    if next_context is None and isinstance(title, str) and title.strip():
        next_context = {"title": title, "hook": None, "story_beats": [], "next_episode_teaser": None}
    return _context(_entry(episode)), next_context


def normalize_source_text(text: str) -> str:
    """The single normalization function of the ledger coordinate system: Unicode NFC + line breaks unified to ``\\n``.

    All source_range offsets are in the coordinate system of this function's output; any consumer that slices the
    source by offsets must run this function on the source first.
    """
    return unicodedata.normalize("NFC", normalize_newlines(text))


@dataclass
class SourceDoc:
    """One file of the whole source: POSIX path relative to the project root + normalized full text."""

    rel_path: str
    text: str


def parse_episode_num(value: Any) -> int | None:
    """Leniently parse an entry's episode number: int (excluding bool, since True would collide with episode 1 on the same key)
    or an all-digit string (historical hand-edited data); anything else returns None (the entry is kept as is and does not
    take part in handling by episode number).

    ``str.isdigit()`` accepts a wider character set than ``int()`` can convert (e.g. superscript ``²``, circled digit
    ``①``); a corrupt ledger containing such characters would pass ``isdigit()`` but make ``int()`` raise
    ``ValueError``. When the two disagree it also returns None, so callers (including the reset escape hatch with its
    zero-prefix check) cannot crash because of it.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.isdigit():
        try:
            return int(value)
        except ValueError:
            return None
    return None


def parse_positive_episode_num(value: Any) -> int | None:
    """On top of :func:`parse_episode_num`, additionally require a positive integer.

    0 and negative numbers can be parsed by ``parse_episode_num``, but ledger consumers (such as the zero-prefix check of
    ``lib.episode.episode_reset``) all treat non-positive episode numbers as a corrupt ledger and exclude them from normal
    handling; deciding "is this a well-formed ledger entry" must follow the same rule, otherwise malformed entries with
    0/negative episode numbers would be let through as valid.
    """
    num = parse_episode_num(value)
    return num if num is not None and num > 0 else None


def well_formed_ledger_entries(project: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    """Take the entries before rewriting the whole ledger in episode order: returns a copy when ``episodes`` is a list of objects and the episode IDs are all unique positive integers, otherwise None.

    The rewriter indexes entries by episode ID and then reorders them; entries whose episode ID cannot be parsed or is
    duplicated would be lost or appear twice in the reorder.
    """
    raw = project.get("episodes")
    if not isinstance(raw, list) or not all(isinstance(entry, dict) for entry in raw):
        return None
    nums = [parse_positive_episode_num(entry.get("episode")) for entry in raw]
    if None in nums or len(set(nums)) != len(nums):
        return None
    return list(raw)


def is_derived_episode_name(name: str) -> bool:
    """Whether the file name is a derived episode file name ``episode_N.txt`` (ASCII digits only)."""
    return _EPISODE_FILE_RE.fullmatch(name) is not None


def compute_source_fingerprints(sources: list[SourceDoc]) -> dict[str, str]:
    """Record the sha256 fingerprint of the normalized text per source file (source relative path → hexdigest).

    ``sources`` comes from ``lib.episode.episode_sources.discover_sources``, whose ``text`` is already
    ``normalize_source_text`` output, so line ending style (CRLF/LF) differences do not show up in the fingerprint.
    """
    return {doc.rel_path: hashlib.sha256(doc.text.encode("utf-8")).hexdigest() for doc in sources}


def mismatched_source_fingerprints(recorded: Any, sources: list[SourceDoc]) -> list[str]:
    """Compare recorded fingerprints with the current source and return the source relative paths that differ (sorted by path).

    Only "recorded" files are compared: when ``recorded`` is not a ``Mapping`` or a file is not in it, this is treated
    as an existing project / a new source file whose fingerprint has not been recorded yet, and it is not compared (does
    not block the first planning). A recorded file whose current fingerprint differs, or which has disappeared from the
    whole source (deleted/removed from the manifest), counts as mismatched: the source content bound by the ledger
    coordinates can no longer be trusted, and the only way out is a full reset. A recorded value with a corrupt shape
    (not str) is treated as unrecorded, so dirty data itself cannot crash the comparison.
    """
    if not isinstance(recorded, Mapping):
        return []
    current = compute_source_fingerprints(sources)
    mismatched = {
        rel
        for rel, fingerprint in recorded.items()
        if isinstance(rel, str) and isinstance(fingerprint, str) and current.get(rel) != fingerprint
    }
    return sorted(mismatched)


def discover_episode_file_aliases(project_dir: Path) -> dict[int, list[Path]]:
    """Enumerate all aliases of derived episode files source/episode_N.txt → {episode number: [path, ...]} (sorted by file name).

    The same episode number may have several alias files due to different number padding (``episode_1.txt`` /
    ``episode_01.txt``). Most callers need only one representative path (see ``discover_episode_files``); cases that
    must handle all derived files of an episode number (such as reset cleanup) use this function to get them all.

    Dangling symlinks (target missing) are included too: ``Path.is_file()`` returns False because the link target is
    missing, making such files completely invisible to discovery; handling callers (such as reset) would then fail to
    clean them up, and the leftover dangling link would be hard-blocked by ``EpisodePlanner``'s symlink check on the
    next derived file write. ``unlink()``/``rename()`` act only on the link entry itself and do not follow the final
    link component, so including dangling links does not introduce the risk of writes following the link.
    """
    source_dir = project_dir / "source"
    if not source_dir.is_dir():
        return {}
    result: dict[int, list[Path]] = {}
    for path in sorted(source_dir.iterdir()):
        match = _EPISODE_FILE_RE.fullmatch(path.name)
        if match and (path.is_file() or path.is_symlink()):
            result.setdefault(int(match.group(1)), []).append(path)
    return result


def discover_episode_files(project_dir: Path) -> dict[int, Path]:
    """Enumerate derived episode files source/episode_N.txt → {episode number: path} (one readable representative path per number).

    The representative path is chosen only among readable regular files of that number's aliases; when all aliases are
    dangling symlinks (no real content), that number is left out of the result entirely rather than falling back to a
    path whose content cannot be read. ``discover_episode_file_aliases`` sorts by file name without distinguishing
    dangling ones; if a dangling alias (e.g. ``episode_01.txt``) happens to sort before the valid file
    (``episode_1.txt``), taking the first in sort order would make callers that read derived files by content get empty
    content, and would also conjure a ghost entry for a purely dangling number with no real content.
    """
    result: dict[int, Path] = {}
    for num, paths in discover_episode_file_aliases(project_dir).items():
        readable = next((p for p in paths if p.is_file()), None)
        if readable is not None:
            result[num] = readable
    return result


def discover_product_episode_nums(project_dir: Path) -> set[int]:
    """Enumerate episode numbers on disk that have downstream artifacts (script JSON / script_plan draft directory), independent of ledger entries.

    When the ledger has lost an entry (corrupted / mistakenly deleted by hand) but ``scripts/episode_N.json`` or
    ``drafts/episode_N/`` is still on disk, taking candidate numbers only from ledger entries and
    ``source/episode_N.txt`` would miss such orphan artifacts and skip their consumption status check.
    """
    nums: set[int] = set()
    scripts_dir = project_dir / "scripts"
    if scripts_dir.is_dir():
        for path in scripts_dir.iterdir():
            match = _SCRIPT_FILE_RE.fullmatch(path.name)
            if match and path.is_file():
                nums.add(int(match.group(1)))
    drafts_dir = project_dir / "drafts"
    if drafts_dir.is_dir():
        for path in drafts_dir.iterdir():
            match = EPISODE_DRAFT_DIR_PATTERN.fullmatch(path.name)
            if match and path.is_dir() and any((path / name).is_file() for name in SCRIPT_PLAN_PRODUCT_FILENAMES):
                nums.add(int(match.group(1)))
    return nums


def has_downstream_products(project_dir: Path, episode_num: int, entry: Mapping[str, Any]) -> bool:
    """Whether the episode already has downstream artifacts (script JSON / script_plan intermediate files; media always go through the script, so an existing script covers them).

    Disk evidence takes precedence over ledger status: even with a corrupt ledger (status missing/garbled) it can still
    decide whether the episode has been consumed.
    """
    script_file = entry.get("script_file")
    if isinstance(script_file, str) and safe_exists(project_dir, script_file):
        return True
    if (project_dir / episode_script_relpath(episode_num)).is_file():
        return True
    drafts_dir = episode_drafts_dir(project_dir, episode_num)
    return drafts_dir.is_dir() and any((drafts_dir / name).is_file() for name in SCRIPT_PLAN_PRODUCT_FILENAMES)


def episode_has_products(
    project_dir: Path, episode_num: int, entry: Mapping[str, Any], *, product_nums: Collection[int]
) -> bool:
    """An episode has artifacts: the ledger marks it consumed, or a script / script_plan already exists on disk (including zero-padded script file names).

    ``product_nums`` comes from :func:`discover_product_episode_nums`, computed once by the caller. Manual split, replan
    and reset use the same rule to decide whether a replaced old cut episode becomes an episode without source or is
    removed outright.
    """
    return (
        entry.get("ledger_status") == "consumed"
        or episode_num in product_nums
        or has_downstream_products(project_dir, episode_num, entry)
    )


def episodes_with_products(project_dir: Path, entries: Iterable[Mapping[str, Any]]) -> set[int]:
    """Episode IDs in ledger entries that already have artifacts, decided per episode by :func:`episode_has_products`."""
    product_nums = discover_product_episode_nums(project_dir)
    found: set[int] = set()
    for entry in entries:
        episode = parse_positive_episode_num(entry.get("episode"))
        if episode is not None and episode_has_products(project_dir, episode, entry, product_nums=product_nums):
            found.add(episode)
    return found


@dataclass(frozen=True)
class SourceSpan:
    """Source range coordinates of a ledger entry: start ``(source_file, start)``, end ``(end_file, end)`` (exclusive).

    For a range within a single file, ``end_file == source_file``.
    """

    source_file: str
    start: int
    end_file: str
    end: int

    @property
    def crosses_files(self) -> bool:
        return self.end_file != self.source_file


def source_range_value(source_file: str, start: int, end_file: str, end: int) -> dict[str, Any]:
    """The form in which the source range is written into the ledger: ``end_file`` is not written when the end is in the same file as the start."""
    value: dict[str, Any] = {"source_file": source_file, "start": start, "end": end}
    if end_file != source_file:
        value["end_file"] = end_file
    return value


def parse_source_range(entry: Mapping[str, Any]) -> SourceSpan | None:
    """Parse an entry's ``source_range`` coordinates; returns None when the structure is incomplete.

    The single criterion for "does this episode have a position record", shared by plan and reset: only field types are
    checked (``source_file`` / ``end_file`` are str, ``start`` / ``end`` are non-bool int), not whether values are out
    of bounds; whether the coordinates must fall within the source is up to each caller's own rule. An empty dict ``{}``
    or a corrupt mapping with missing fields satisfies ``isinstance(..., Mapping)`` but has no usable coordinates, and is
    always treated as having no coordinates.
    """
    source_range = entry.get("source_range")
    if not isinstance(source_range, Mapping):
        return None
    rel = source_range.get("source_file")
    start = source_range.get("start")
    end = source_range.get("end")
    end_file = source_range.get("end_file", rel)
    if (
        isinstance(rel, str)
        and isinstance(end_file, str)
        and isinstance(start, int)
        and not isinstance(start, bool)
        and isinstance(end, int)
        and not isinstance(end, bool)
    ):
        return SourceSpan(source_file=rel, start=start, end_file=end_file, end=end)
    return None
