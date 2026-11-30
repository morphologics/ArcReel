"""Manual split: the creator marks episode boundaries directly on the whole source, written straight into the episode ledger without candidates (ADR 0032).

The five commands share the same placement and commit discipline:

- **Cut** (:func:`cut_unsplit_source`): place a point on unsplit source; from the start of that unsplit stretch to
  the point becomes a new episode, placed after the nearest preceding cut episode by source position (before the
  nearest following cut episode when there is none before).
- **Split** (:func:`split_episode`): place a point inside a cut episode; the first part keeps the episode ID, the
  second part gets a new episode ID and comes right after the first.
- **Move boundary** (:func:`move_episode_boundary`): move the boundary between an episode and the cut episode right
  after it; both sides keep their episode IDs.
- **Merge with next episode** (:func:`merge_with_next_episode`): the first episode keeps its episode ID and extends
  to the end of the next episode; the next episode is handled as a replaced old episode, and other episodes between
  the two stay in place and end up after the merged episode. Unsplit source between the two episodes is merged in
  as well; when the merged-in size (reading units, same rule as the "Episodes" view) is greater than 0,
  confirmation is returned first, the creator calls again with the confirmed size, and a changed size goes back to
  confirmation.
- **Clear later cuts** (:func:`clear_cuts_after`): all cut episodes after this episode by source position are
  handled as replaced old episodes.

Replaced old episodes that have artifacts become episodes without source, are marked stale, keep their artifacts,
and move to the end of the episode order in their original relative order; those without artifacts are removed
outright. Episodes whose source range changed and that have artifacts are marked stale. When episodes with
artifacts are affected, :class:`ManualSplitConfirmationRequired` is returned first, and the creator calls again with
the confirmed episode IDs; if the re-check under the lock finds episodes with artifacts outside the confirmed list,
it likewise goes back to confirmation.

A point is "file + in-file offset", with the offset in the coordinate system of ``normalize_source_text``. An
episode's source range may span files along the whole-source file order, but must not newly cross a switch of
source kind (ADR 0097). Before changing a source range, the source fingerprints of the files the range passes
through are checked: if a file was changed outside the service it is rejected, and it cannot be split on until the
ledger is updated; clearing later cuts does not change source ranges and is not restricted.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lib.episode.episode_ids import (
    allocate_episode_ids,
    episode_display_name,
    episode_id_high_water,
)
from lib.episode.episode_ledger import (
    SOURCE_FINGERPRINTS_KEY,
    SourceDoc,
    compute_source_fingerprints,
    episodes_with_products,
    has_downstream_products,
    parse_positive_episode_num,
    source_range_value,
    well_formed_ledger_entries,
)
from lib.episode.episode_paths import episode_script_relpath, episode_source_path
from lib.episode.episode_sources import (
    SOURCE_ORIGIN_FIELD,
    CutPlacement,
    EpisodeFileArchives,
    SourceOrigin,
    changed_outside_service,
    cut_episode_placements,
    cut_insert_index,
    discover_sources,
    sync_source_snapshots,
    whole_source_files,
)
from lib.episode.source_kinds import whole_source_file_kind
from lib.infra.text_metrics import count_reading_units, reading_unit_noun
from lib.project.project_manager import ProjectManager
from lib.script import script_review

logger = logging.getLogger(__name__)


class ManualSplitError(ValueError):
    """Manual split rejected; ``code`` is a stable reason code that entry points map to status codes and copy. The ledger is not changed."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ManualSplitImpact:
    """Episodes affected by one manual split (episode IDs, in episode order)."""

    restaled: list[int] = field(default_factory=list)
    #: Replaced and has artifacts: becomes an episode without source, marked stale, moved to the end of the episode order.
    retired: list[int] = field(default_factory=list)
    removed: list[int] = field(default_factory=list)
    #: Size (reading units) of the unsplit source between the two episodes merged in when merging with the next episode; 0 for other commands.
    merged_units: int = 0

    @property
    def episodes_with_products(self) -> list[int]:
        return [*self.restaled, *self.retired]

    def to_dict(self) -> dict[str, Any]:
        return {
            "restaled": list(self.restaled),
            "retired": list(self.retired),
            "removed": list(self.removed),
            "merged_units": self.merged_units,
        }


@dataclass(frozen=True)
class ManualSplitConfirmationRequired:
    """Affects episodes with artifacts, awaiting confirmation; or it is a preview. When this object is returned, nothing has been written."""

    impact: ManualSplitImpact


@dataclass(frozen=True)
class ManualSplitResult:
    """Execution result. ``episode`` is the new episode ID allocated by a cut or split; None for other commands."""

    impact: ManualSplitImpact
    episode: int | None = None


ManualSplitOutcome = ManualSplitResult | ManualSplitConfirmationRequired


@dataclass
class _Edit:
    """The ledger changes of one manual split, derived from the placement and applied as is on commit. Offsets are global positions in the whole source (see :class:`_Layout`)."""

    #: True when source ranges change (a new episode or a changed range); False when only cuts are removed.
    touches_source: bool = False
    ranges: dict[int, tuple[int, int]] = field(default_factory=dict)
    #: The new episode: source range, title, and the index of the entry it is inserted before (index into ``episodes`` before the change).
    new_range: tuple[int, int] | None = None
    new_title: str = ""
    insert_before: int = 0
    dropped: list[int] = field(default_factory=list)
    merged_units: int = 0


class _NeedsConfirmation(Exception):
    def __init__(self, impact: ManualSplitImpact):
        super().__init__("manual split needs confirmation")
        self.impact = impact


@dataclass(frozen=True)
class _Layout:
    """The whole source and placement. A global position is a character index after joining the whole-source files in order."""

    docs: list[SourceDoc]
    entries: list[dict[str, Any]]
    placements: dict[int, CutPlacement]
    language: str | None = None
    kind_walls: tuple[int, ...] = ()

    @property
    def bases(self) -> list[int]:
        bases = [0]
        for doc in self.docs:
            bases.append(bases[-1] + len(doc.text))
        return bases

    @property
    def text(self) -> str:
        return "".join(doc.text for doc in self.docs)

    def units_between(self, start: int, end: int) -> int:
        """Number of reading units in the global range ``[start, end)``, counted per file: words do not join across file boundaries."""
        bases = self.bases
        total = 0
        for index, doc in enumerate(self.docs):
            lo, hi = max(start, bases[index]), min(end, bases[index + 1])
            if lo < hi:
                total += count_reading_units(doc.text[lo - bases[index] : hi - bases[index]], self.language)
        return total

    def doc_index(self, source_file: str) -> int:
        index = next((i for i, doc in enumerate(self.docs) if doc.rel_path == source_file), None)
        if index is None:
            raise ManualSplitError("source_file_not_found", f"The whole source has no readable file named: {source_file}")
        return index

    def to_global(self, source_file: str, offset: int) -> int:
        index = self.doc_index(source_file)
        if not 0 <= offset <= len(self.docs[index].text):
            raise ManualSplitError("position_invalid", f"Position {offset} is outside the file")
        return self.bases[index] + offset

    def start_point(self, position: int) -> tuple[str, int]:
        """"File + in-file offset" of a global position used as a start: on a file boundary, the start of the following file."""
        bases = self.bases
        for index, doc in enumerate(self.docs):
            if bases[index] <= position < bases[index + 1]:
                return doc.rel_path, position - bases[index]
        return self.docs[-1].rel_path, len(self.docs[-1].text)

    def end_point(self, position: int) -> tuple[str, int]:
        """"File + in-file offset" of a global position used as an end: on a file boundary, the end of the preceding file."""
        bases = self.bases
        for index, doc in enumerate(self.docs):
            if bases[index] < position <= bases[index + 1]:
                return doc.rel_path, position - bases[index]
        return self.docs[0].rel_path, 0

    def span(self, placement: CutPlacement) -> tuple[int, int]:
        bases = self.bases
        return bases[placement.file_index] + placement.start, bases[placement.end_file_index] + placement.end

    def files_between(self, start: int, end: int) -> list[SourceDoc]:
        """Files that the global range ``[start, end)`` passes through."""
        bases = self.bases
        return [doc for index, doc in enumerate(self.docs) if bases[index] < end and bases[index + 1] > start]

    def walls_inside(self, start: int, end: int) -> set[int]:
        return {wall for wall in self.kind_walls if start < wall < end}

    def placement(self, episode: int) -> CutPlacement:
        if all(parse_positive_episode_num(entry.get("episode")) != episode for entry in self.entries):
            raise ManualSplitError("episode_not_found", f"Episode (id={episode}) is not in the ledger")
        placement = self.placements.get(episode)
        if placement is None:
            raise ManualSplitError("episode_not_placed", f"Source text of episode (id={episode}) is outside the whole source; its bounds are fixed")
        return placement

    def ordered(self) -> list[CutPlacement]:
        """Placed cut episodes, by source position."""
        return sorted(self.placements.values(), key=lambda p: p.position)

    def entry_index(self, episode: int) -> int:
        return next(
            i for i, entry in enumerate(self.entries) if parse_positive_episode_num(entry.get("episode")) == episode
        )


def _layout(project_dir: Path, project: Mapping[str, Any]) -> _Layout:
    entries = well_formed_ledger_entries(project)
    if entries is None:
        raise ManualSplitError("ledger_invalid", "Episode ledger has an unexpected shape; cannot split manually")
    docs = discover_sources(project_dir, project)
    kinds = [whole_source_file_kind(project, doc.rel_path) for doc in docs]
    walls: list[int] = []
    offset = 0
    for index, doc in enumerate(docs):
        if index > 0 and kinds[index] != kinds[index - 1]:
            walls.append(offset)
        offset += len(doc.text)
    return _Layout(
        docs=docs,
        entries=entries,
        placements=cut_episode_placements(project, docs),
        language=_language(project),
        kind_walls=tuple(walls),
    )


def _language(project: Mapping[str, Any]) -> str | None:
    raw = project.get("source_language")
    return raw if isinstance(raw, str) else None


def _require_text(layout: _Layout, start: int, end: int) -> None:
    if not layout.text[start:end].strip():
        raise ManualSplitError("empty_range", "The split-off episode has no text")


def _require_inside(at: int, low: int, high: int) -> None:
    if not low < at < high:
        raise ManualSplitError("position_invalid", f"Split point {at} is not within ({low}, {high})")


def _require_same_kind(layout: _Layout, new: tuple[int, int], *old: tuple[int, int]) -> None:
    """A changed source range must not newly cross a source kind switch."""
    allowed = set().union(*(layout.walls_inside(*span) for span in old))
    if layout.walls_inside(*new) - allowed:
        raise ManualSplitError("crosses_source_kind", "An episode's source text cannot span two files of different source kinds")


def _plan_cut(layout: _Layout, *, source_file: str, end: int, title: str) -> _Edit:
    index = layout.doc_index(source_file)
    if not 0 < end <= len(layout.docs[index].text):
        raise ManualSplitError("position_invalid", f"Split point {end} is outside the file")
    at = layout.to_global(source_file, end)
    spans = [layout.span(p) for p in layout.ordered()]
    if any(low < at < high for low, high in spans):
        raise ManualSplitError("inside_episode", "This position is inside an episode's source text; split that episode instead")
    # Cut from the end of the nearest preceding cut episode (from the start of the whole source when there is none), without crossing a source kind switch
    start = max([high for _low, high in spans if high <= at] + [wall for wall in layout.kind_walls if wall < at] + [0])
    _require_text(layout, start, at)
    insert_before = cut_insert_index(layout.entries, layout.placements, (index, end))
    return _Edit(touches_source=True, new_range=(start, at), new_title=title.strip(), insert_before=insert_before)


def _point(layout: _Layout, placement: CutPlacement, at: int, source_file: str | None) -> int:
    """Global position of a manual split point; when no file is given, the file where this episode starts is used."""
    return layout.to_global(source_file or layout.docs[placement.file_index].rel_path, at)


def _plan_split(layout: _Layout, *, episode: int, at: int, source_file: str | None) -> _Edit:
    placement = layout.placement(episode)
    low, high = layout.span(placement)
    point = _point(layout, placement, at, source_file)
    _require_inside(point, low, high)
    _require_text(layout, low, point)
    _require_text(layout, point, high)
    return _Edit(
        touches_source=True,
        ranges={episode: (low, point)},
        new_range=(point, high),
        insert_before=layout.entry_index(episode) + 1,
    )


def _plan_move(layout: _Layout, *, episode: int, at: int, source_file: str | None) -> _Edit:
    left = layout.placement(episode)
    left_span = layout.span(left)
    right = next(
        (p for p in layout.ordered() if (span := layout.span(p))[0] == left_span[1] and span[1] > span[0]),
        None,
    )
    if right is None:
        raise ManualSplitError("no_adjacent_episode", f"Episode (id={episode}) shares no boundary with the next cut episode")
    right_span = layout.span(right)
    point = layout.to_global(source_file or layout.docs[left.end_file_index].rel_path, at)
    _require_inside(point, left_span[0], right_span[1])
    if point == left_span[1]:
        raise ManualSplitError("position_invalid", "The boundary did not move")
    _require_text(layout, left_span[0], point)
    _require_text(layout, point, right_span[1])
    _require_same_kind(layout, (left_span[0], point), left_span)
    _require_same_kind(layout, (point, right_span[1]), right_span)
    return _Edit(
        touches_source=True,
        ranges={left.episode: (left_span[0], point), right.episode: (point, right_span[1])},
    )


def _plan_merge(layout: _Layout, *, episode: int) -> _Edit:
    placement = layout.placement(episode)
    ordered = layout.ordered()
    following = ordered[ordered.index(placement) + 1 :]
    if not following:
        raise ManualSplitError("no_next_episode", f"No cut episode follows episode (id={episode})")
    nxt = following[0]
    own, nxt_span = layout.span(placement), layout.span(nxt)
    merged = (own[0], nxt_span[1])
    if layout.walls_inside(*merged) - layout.walls_inside(*own) - layout.walls_inside(*nxt_span):
        raise ManualSplitError("merge_across_kinds", f"The episode after episode (id={episode}) is in a file of a different source kind")
    return _Edit(
        touches_source=True,
        ranges={episode: merged},
        dropped=[nxt.episode],
        merged_units=layout.units_between(own[1], nxt_span[0]),
    )


def _plan_clear_after(layout: _Layout, *, episode: int) -> _Edit:
    placement = layout.placement(episode)
    after = {p.episode for p in layout.ordered() if p.position > placement.position}
    if not after:
        raise ManualSplitError("nothing_after", f"No cut episode follows episode (id={episode})")
    return _Edit(
        dropped=[num for entry in layout.entries if (num := parse_positive_episode_num(entry.get("episode"))) in after]
    )


def _impact(project_dir: Path, layout: _Layout, edit: _Edit) -> ManualSplitImpact:
    restaled: list[int] = []
    retired: list[int] = []
    removed: list[int] = []
    with_products = episodes_with_products(project_dir, layout.entries)
    for entry in layout.entries:
        episode = parse_positive_episode_num(entry.get("episode"))
        if episode is None:
            continue
        if episode in edit.dropped:
            (retired if episode in with_products else removed).append(episode)
        elif episode in edit.ranges:
            changed = edit.ranges[episode] != layout.span(layout.placements[episode])
            if changed and episode in with_products:
                restaled.append(episode)
    return ManualSplitImpact(restaled=restaled, retired=retired, removed=removed, merged_units=edit.merged_units)


def _touched_docs(layout: _Layout, edit: _Edit) -> list[SourceDoc]:
    """Files that the changed source ranges pass through."""
    spans = [*edit.ranges.values(), *([edit.new_range] if edit.new_range is not None else [])]
    return [doc for doc in layout.docs if any(doc in layout.files_between(*span) for span in spans)]


def _check_fingerprints(project_dir: Path, project: dict[str, Any], docs: list[SourceDoc]) -> None:
    """Source ranges bind to the current text of these files: reject when a file was changed outside the service; record the fingerprint when none is recorded."""
    raw = project.get(SOURCE_FINGERPRINTS_KEY)
    recorded = dict(raw) if isinstance(raw, Mapping) else {}
    for doc in docs:
        if changed_outside_service(project_dir, project, doc):
            raise ManualSplitError("source_changed", f"Source file was changed outside the service: {doc.rel_path}")
        recorded[doc.rel_path] = compute_source_fingerprints([doc])[doc.rel_path]
    if docs:
        project[SOURCE_FINGERPRINTS_KEY] = recorded


def _write_derived(project_dir: Path, episode: int, text: str) -> None:
    path = episode_source_path(project_dir, episode)
    if path.is_symlink():
        raise ManualSplitError("episode_source_symlink", f"Episode file of episode (id={episode}) is a symlink; refusing to write")
    path.write_text(text, encoding="utf-8", newline="\n")


def _remove_derived(project_dir: Path, episode: int) -> None:
    # hard-delete: derived -- 手动切分丢弃的集原文，可由分集账本重新生成
    episode_source_path(project_dir, episode).unlink(missing_ok=True)


def _range_value(layout: _Layout, start: int, end: int) -> dict[str, Any]:
    start_file, start_offset = layout.start_point(start)
    end_file, end_offset = layout.end_point(end)
    return source_range_value(start_file, start_offset, end_file, end_offset)


def _apply(
    project_dir: Path, project: dict[str, Any], layout: _Layout, edit: _Edit, impact: ManualSplitImpact
) -> int | None:
    """Rewrite ``project`` according to the edit and write episode files and snapshots to disk; returns the new episode ID."""
    if edit.touches_source:
        _check_fingerprints(project_dir, project, _touched_docs(layout, edit))
    by_id = {parse_positive_episode_num(entry.get("episode")): entry for entry in layout.entries}
    for episode, (start, end) in edit.ranges.items():
        entry = by_id[episode]
        entry["source_range"] = _range_value(layout, start, end)
        if episode in impact.restaled:
            script_review.mark_ledger_stale(project_dir, project, entry, episode)
    new_episode: int | None = None
    entries = list(layout.entries)
    if edit.new_range is not None:
        (new_episode,) = allocate_episode_ids(project, 1)
        new_entry: dict[str, Any] = {
            "episode": new_episode,
            "title": edit.new_title,
            "script_file": episode_script_relpath(new_episode),
            SOURCE_ORIGIN_FIELD: SourceOrigin.WHOLE_SOURCE.value,
            "source_range": _range_value(layout, *edit.new_range),
            "ledger_status": "planned",
        }
        if has_downstream_products(project_dir, new_episode, new_entry):
            script_review.mark_ledger_stale(project_dir, project, new_entry, new_episode)
        entries.insert(edit.insert_before, new_entry)
    retired_entries: list[dict[str, Any]] = []
    for episode in edit.dropped:
        entry = by_id[episode]
        entries.remove(entry)
        if episode in impact.retired:
            entry[SOURCE_ORIGIN_FIELD] = SourceOrigin.NONE.value
            entry.pop("source_range", None)
            script_review.mark_ledger_stale(project_dir, project, entry, episode)
            retired_entries.append(entry)
    project["episodes"] = [*entries, *retired_entries]

    text = layout.text
    for episode, (start, end) in edit.ranges.items():
        _write_derived(project_dir, episode, text[start:end])
    if new_episode is not None and edit.new_range is not None:
        start, end = edit.new_range
        _write_derived(project_dir, new_episode, text[start:end])
    for episode in edit.dropped:
        _remove_derived(project_dir, episode)
    sync_source_snapshots(project_dir, project, {doc.rel_path: doc.text for doc in layout.docs}, refreshed=())
    return new_episode


def _run(
    project_path: str | Path,
    plan: Callable[[_Layout], _Edit],
    *,
    confirm_episodes: Collection[int],
    dry_run: bool,
    confirm_merged_units: int = 0,
) -> ManualSplitOutcome:
    project_dir = Path(project_path)
    pm = ProjectManager.for_project_dir(project_dir)
    project_name = project_dir.name
    confirmed = frozenset(confirm_episodes)

    def _needs_confirmation(impact: ManualSplitImpact) -> bool:
        if impact.merged_units and impact.merged_units != confirm_merged_units:
            return True
        return any(episode not in confirmed for episode in impact.episodes_with_products)

    # The dry run outside the lock is only for confirmation and fast failure: on rejection or when confirmation is needed, return with zero writes
    project = pm.load_project(project_name)
    layout = _layout(project_dir, project)
    edit = plan(layout)
    if edit.touches_source:
        _check_fingerprints(project_dir, project, _touched_docs(layout, edit))
    impact = _impact(project_dir, layout, edit)
    if dry_run or _needs_confirmation(impact):
        return ManualSplitConfirmationRequired(impact=impact)

    new_ids = [episode_id_high_water(project) + 1] if edit.new_range is not None else []
    touched = {*edit.ranges, *edit.dropped, *new_ids}
    source_files = whole_source_files(project)
    formal_paths = [episode_source_path(project_dir, episode) for episode in sorted(touched)]
    archives = EpisodeFileArchives(project_dir, new_ids, formal_paths, source_files=source_files)
    committed: dict[str, Any] = {}

    def _commit(p: dict[str, Any]) -> None:
        # Re-derive inside the lock from the latest ledger: the confirmation list and placement are snapshots from the time of the read outside the lock
        locked_layout = _layout(project_dir, p)
        locked_edit = plan(locked_layout)
        locked_impact = _impact(project_dir, locked_layout, locked_edit)
        if _needs_confirmation(locked_impact):
            raise _NeedsConfirmation(locked_impact)
        locked_touched = {*locked_edit.ranges, *locked_edit.dropped}
        locked_new_ids = [episode_id_high_water(p) + 1] if locked_edit.new_range is not None else []
        if (
            not locked_touched <= touched
            or locked_new_ids != new_ids
            or not set(whole_source_files(p)) <= set(source_files)
        ):
            raise ManualSplitError("conflict", "The episode ledger just changed; this adjustment was not applied")
        archives.apply()
        committed["episode"] = _apply(project_dir, p, locked_layout, locked_edit, locked_impact)
        committed["impact"] = locked_impact

    try:
        pm.update_project(project_name, _commit, formal_paths=archives.prepare_protected_paths)
    except _NeedsConfirmation as exc:
        return ManualSplitConfirmationRequired(impact=exc.impact)
    result_impact: ManualSplitImpact = committed["impact"]
    logger.info(
        "manual split written to the ledger: project %s, marked stale %s, retired %s, removed %s",
        project_name,
        result_impact.restaled,
        result_impact.retired,
        result_impact.removed,
    )
    return ManualSplitResult(impact=result_impact, episode=committed["episode"])


def cut_unsplit_source(
    project_path: str | Path,
    *,
    source_file: str,
    end: int,
    title: str = "",
    confirm_episodes: Collection[int] = (),
    dry_run: bool = False,
) -> ManualSplitOutcome:
    """Cut on unsplit source: in ``source_file``, from the start of this unsplit stretch to ``end`` becomes a new episode."""
    return _run(
        project_path,
        lambda layout: _plan_cut(layout, source_file=source_file, end=end, title=title),
        confirm_episodes=confirm_episodes,
        dry_run=dry_run,
    )


def split_episode(
    project_path: str | Path,
    episode: int,
    *,
    at: int,
    source_file: str | None = None,
    confirm_episodes: Collection[int] = (),
    dry_run: bool = False,
) -> ManualSplitOutcome:
    """Split at position ``at`` of ``source_file`` inside a cut episode: the first part keeps the episode ID, the second part is a new episode right after the first.

    When ``source_file`` is omitted, the file where this episode starts is used.
    """
    return _run(
        project_path,
        lambda layout: _plan_split(layout, episode=episode, at=at, source_file=source_file),
        confirm_episodes=confirm_episodes,
        dry_run=dry_run,
    )


def move_episode_boundary(
    project_path: str | Path,
    episode: int,
    *,
    at: int,
    source_file: str | None = None,
    confirm_episodes: Collection[int] = (),
    dry_run: bool = False,
) -> ManualSplitOutcome:
    """Move the boundary between this episode and the cut episode right after it to position ``at`` of ``source_file``; both sides keep their episode IDs.

    When ``source_file`` is omitted, the file where this episode ends is used.
    """
    return _run(
        project_path,
        lambda layout: _plan_move(layout, episode=episode, at=at, source_file=source_file),
        confirm_episodes=confirm_episodes,
        dry_run=dry_run,
    )


def merge_with_next_episode(
    project_path: str | Path,
    episode: int,
    *,
    confirm_episodes: Collection[int] = (),
    confirm_merged_units: int = 0,
    dry_run: bool = False,
) -> ManualSplitOutcome:
    """Merge this episode with the cut episode right after it by source position: this episode keeps its episode ID, the next one is handled as a replaced old episode.

    Unsplit source between the two episodes is merged in as well; ``confirm_merged_units`` is the merged-in size the
    creator saw in the confirmation list.
    """
    return _run(
        project_path,
        lambda layout: _plan_merge(layout, episode=episode),
        confirm_episodes=confirm_episodes,
        dry_run=dry_run,
        confirm_merged_units=confirm_merged_units,
    )


def clear_cuts_after(
    project_path: str | Path,
    episode: int,
    *,
    confirm_episodes: Collection[int] = (),
    dry_run: bool = False,
) -> ManualSplitOutcome:
    """Clear all cuts after this episode by source position; those episodes are handled as replaced old episodes."""
    return _run(
        project_path,
        lambda layout: _plan_clear_after(layout, episode=episode),
        confirm_episodes=confirm_episodes,
        dry_run=dry_run,
    )


_IMPACT_LINES = (
    ("restaled", "manual_split_impact_restaled"),
    ("retired", "manual_split_impact_retired"),
    ("removed", "manual_split_impact_removed"),
)


def render_manual_split_impact_text(
    impact: Mapping[str, Any], project: Mapping[str, Any], translate: Callable[..., str]
) -> str:
    """Render the impact list as confirmation text: episodes are referred to by title or episode position. The Web confirmation dialog only shows this text."""

    def name(episode: int) -> str:
        return episode_display_name(project, episode, translate)

    separator = translate("manual_split_impact_separator")
    groups = {key: [name(episode) for episode in impact.get(key) or ()] for key, _ in _IMPACT_LINES}
    with_products = len(groups["restaled"]) + len(groups["retired"])
    lines: list[str] = []
    merged = impact.get("merged_units")
    if isinstance(merged, int) and merged > 0:
        unit = "words" if reading_unit_noun(_language(project)) == "词" else "chars"
        lines.append(translate(f"manual_split_impact_merged_{unit}", count=merged))
    if with_products:
        lines.append(translate("manual_split_impact_summary", count=with_products))
    lines.extend(
        translate(line_key, episodes=separator.join(names)) for key, line_key in _IMPACT_LINES if (names := groups[key])
    )
    return "\n".join(lines)


__all__ = [
    "ManualSplitConfirmationRequired",
    "ManualSplitError",
    "ManualSplitImpact",
    "ManualSplitOutcome",
    "ManualSplitResult",
    "clear_cuts_after",
    "cut_unsplit_source",
    "merge_with_next_episode",
    "move_episode_boundary",
    "render_manual_split_impact_text",
    "split_episode",
]
