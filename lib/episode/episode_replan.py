"""Replan: AI produces a candidate plan from a given episode on, without touching the episode ledger; the creator adopts or discards it after viewing the candidate and the change summary (ADR 0032).

The candidate is stored in ``project.json`` under :data:`REPLAN_CANDIDATE_KEY`, at most one per project at a time.
It records:

- The replan start: the start of the source of the episode it was started from. When the ledger has leftover
  episodes from the old split flow, or the source does not match the fingerprints recorded in the ledger (the
  source was replaced), replanning can only start from the first cut episode, and the start is the beginning of the
  whole source.
- The ledger's cut structure at generation time (:func:`ledger_layout_revision`) and the fingerprints of each file of
  the whole source. On adoption both are checked under the project lock; if either differs it is rejected with a
  prompt to regenerate.
- Candidate episodes: title, hook, source range (drama also gets an episode outline), ordered by source position,
  with no episode ID allocated yet. Generation is appended window by window by
  :meth:`lib.episode.episode_planner.EpisodePlanner.plan_candidate`.

Generation may stop midway (the creator stops it, AI finds no cut point, the model errors); what has been generated
is still a candidate: it can continue generating (:func:`resume_replan_candidate`, reusing the instructions from when
it was started), be adopted or be discarded. When no cut point is found or the model errors, the candidate records
the interruption reason (:func:`record_replan_interruption`).

Adoption replaces all cut episodes from the start on, including those the candidate does not cover:

- Candidate episodes always get new episode IDs. Replaced old cut episodes (including those whose source extends
  beyond the candidate's coverage) that have artifacts become episodes without source, are marked stale, keep their
  artifacts, and move to the end of the episode order in their original relative order; when "delete them too" is
  checked, these episodes are hard-deleted after adoption the same way as deleting an episode. Those without
  artifacts are removed outright.
- Episodes from other sources inside the range are placed by anchor: the anchor is the source end of the nearest
  cut episode before it in episode order. When the anchor is not after the start, they go before all candidate
  episodes; otherwise after the first candidate episode whose source end is not earlier than the anchor (after the
  last candidate episode when the candidate does not reach the anchor).
  When the anchor's episode has no source range or the source was replaced, the anchor is invalid and these episodes
  go after all candidate episodes in their original relative order.

Before adoption a confirmation list is returned first (:class:`ReplanConfirmationRequired`), with the confirmation
text written by :func:`render_replan_adoption_text`; after the creator confirms, the call is repeated with the
list's ``revision``; if the list re-checked under the lock has changed, it goes back to confirmation and nothing is
written.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from lib.episode.episode_deletion import (
    EpisodeDeletionConfirmationRequired,
    delete_episode,
    episode_deletion_impact,
    render_episode_loss_items,
)
from lib.episode.episode_excerpts import edge_sentences
from lib.episode.episode_ids import (
    allocate_episode_ids,
    episode_display_name,
    episode_id_high_water,
)
from lib.episode.episode_ledger import (
    SOURCE_FINGERPRINTS_KEY,
    SourceDoc,
    compute_source_fingerprints,
    discover_product_episode_nums,
    episode_has_products,
    has_downstream_products,
    mismatched_source_fingerprints,
    parse_positive_episode_num,
    parse_source_range,
    well_formed_ledger_entries,
)
from lib.episode.episode_management import EpisodeManagementError
from lib.episode.episode_paths import episode_script_relpath, episode_source_path
from lib.episode.episode_sources import (
    SOURCE_ORIGIN_FIELD,
    CutPlacement,
    EpisodeFileArchives,
    SourceOrigin,
    cut_episode_placements,
    discover_sources,
    episode_source_origin,
    first_cut_episode_id,
    is_cut_episode,
    legacy_cut_episode_ids,
    sync_source_snapshots,
    whole_source_files,
)
from lib.episode.source_kinds import entry_source_kind, record_episode_kind
from lib.infra.text_metrics import count_reading_units
from lib.project.project_manager import ProjectManager
from lib.script import script_review

logger = logging.getLogger(__name__)

REPLAN_CANDIDATE_KEY = "episode_replan"

#: Reason generation stopped midway: AI found no cut point in the window, or a model or other error. No reason is recorded when the creator stops it.
REPLAN_INTERRUPTIONS = ("no_cut_point", "failed")


class ReplanError(ValueError):
    """Replan rejected; ``code`` is a stable reason code that entry points map to status codes and copy. Neither the ledger nor the candidate is changed."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def replan_candidate(project: Mapping[str, Any]) -> dict[str, Any] | None:
    """The pending candidate in the project; returns None when there is none."""
    raw = project.get(REPLAN_CANDIDATE_KEY)
    return raw if isinstance(raw, dict) and isinstance(raw.get("id"), str) else None


def candidate_episodes(candidate: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Candidate episodes, by source position."""
    raw = candidate.get("episodes")
    return [episode for episode in raw if isinstance(episode, dict)] if isinstance(raw, list) else []


def candidate_start(candidate: Mapping[str, Any]) -> tuple[str, int]:
    start = candidate.get("start")
    if not isinstance(start, Mapping):
        raise ReplanError("candidate_invalid", "The candidate has no recorded replan starting point")
    source_file, offset = start.get("source_file"), start.get("offset")
    if not isinstance(source_file, str) or not isinstance(offset, int) or isinstance(offset, bool):
        raise ReplanError("candidate_invalid", "The candidate's recorded starting point is malformed")
    return source_file, offset


def candidate_cursor(candidate: Mapping[str, Any]) -> tuple[str, int]:
    """Where the candidate continues generating: the source end of the last candidate episode; the replan start when there are no candidate episodes yet."""
    episodes = candidate_episodes(candidate)
    if episodes:
        span = parse_source_range(episodes[-1])
        if span is None:
            raise ReplanError("candidate_invalid", "A candidate episode's source range is malformed")
        return span.end_file, span.end
    return candidate_start(candidate)


def ledger_layout_revision(project: Mapping[str, Any]) -> str:
    """Fingerprint of the ledger's cut structure: each episode's episode ID, episode order, source origin and source range.

    Titles, hooks and episode planning status are not included: changes to them do not affect how the candidate maps
    to existing episodes.
    """
    raw = project.get("episodes")
    layout = [
        [entry.get("episode"), episode_source_origin(entry).value, entry.get("source_range")]
        for entry in (raw if isinstance(raw, list) else [])
        if isinstance(entry, Mapping)
    ]
    payload = json.dumps(layout, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def candidate_staleness(project: Mapping[str, Any], candidate: Mapping[str, Any], docs: list[SourceDoc]) -> str | None:
    """Whether the candidate is outdated: ``ledger_changed`` when the ledger's cut structure changed, ``source_changed`` when the whole source changed, otherwise None."""
    if candidate.get("ledger_revision") != ledger_layout_revision(project):
        return "ledger_changed"
    if candidate.get("source_fingerprints") != compute_source_fingerprints(docs):
        return "source_changed"
    return None


@dataclass(frozen=True)
class ReplanScope:
    """The range of a replan from a given episode."""

    episode: int
    source_file: str
    offset: int
    #: Replan from the start of the whole source (there are leftover episodes from the old split flow, or the source was replaced).
    from_beginning: bool
    #: The source does not match the fingerprints recorded in the ledger: existing episodes' source ranges no longer match the current source.
    source_replaced: bool
    replaced: list[int] = field(default_factory=list)
    started: list[int] = field(default_factory=list)


def _entries(project: Mapping[str, Any]) -> list[dict[str, Any]]:
    entries = well_formed_ledger_entries(project)
    if entries is None:
        raise ReplanError("ledger_invalid", "The episode ledger is malformed; cannot replan")
    return entries


def _replaced_ids(
    entries: list[dict[str, Any]],
    placements: Mapping[int, CutPlacement],
    *,
    episode: int,
    start: tuple[int, int],
    from_beginning: bool,
) -> list[int]:
    """Cut episodes from the start on: those placed after the start, plus those after the starting episode in episode order that cannot be placed."""
    replaced: list[int] = []
    seen_from = False
    for entry in entries:
        num = parse_positive_episode_num(entry.get("episode"))
        if num is None or not is_cut_episode(entry):
            continue
        seen_from = seen_from or num == episode
        placement = placements.get(num)
        if from_beginning or (placement.position >= start if placement is not None else seen_from):
            replaced.append(num)
    return replaced


def replan_scope(project_dir: Path, project: Mapping[str, Any], episode: int) -> ReplanScope:
    """The range of a replan from ``episode``; raises :class:`ReplanError` when replanning cannot start from this episode."""
    if replan_candidate(project) is not None:
        raise ReplanError("candidate_pending", "A new episode plan is already waiting to be adopted or discarded")
    entries = _entries(project)
    entry = next((e for e in entries if parse_positive_episode_num(e.get("episode")) == episode), None)
    if entry is None:
        raise ReplanError("episode_not_found", f"Episode (id={episode}) is not in the ledger")
    if not is_cut_episode(entry):
        raise ReplanError("not_cut_episode", f"Episode (id={episode}) was not cut from the whole source text")
    docs = discover_sources(project_dir, project)
    if not any(doc.text.strip() for doc in docs):
        raise ReplanError("whole_source_missing", "The whole source text has no text to plan yet")
    source_replaced = bool(mismatched_source_fingerprints(project.get(SOURCE_FINGERPRINTS_KEY), docs))
    from_beginning = source_replaced or bool(legacy_cut_episode_ids(project))
    placements = cut_episode_placements(project, docs)
    if from_beginning:
        if episode != first_cut_episode_id(project):
            raise ReplanError("from_first_only", "The existing episodes' source ranges do not match the current source; replanning can only start from the first cut episode")
        source_file, offset, start = docs[0].rel_path, 0, (0, 0)
    else:
        placement = placements.get(episode)
        if placement is None:
            raise ReplanError("episode_not_placed", f"The source range of episode (id={episode}) does not fall within the whole source text")
        source_file, offset, start = docs[placement.file_index].rel_path, placement.start, placement.position
    replaced = _replaced_ids(entries, placements, episode=episode, start=start, from_beginning=from_beginning)
    product_nums = discover_product_episode_nums(project_dir)
    by_id = {parse_positive_episode_num(e.get("episode")): e for e in entries}
    started = [num for num in replaced if episode_has_products(project_dir, num, by_id[num], product_nums=product_nums)]
    return ReplanScope(
        episode=episode,
        source_file=source_file,
        offset=offset,
        from_beginning=from_beginning,
        source_replaced=source_replaced,
        replaced=replaced,
        started=started,
    )


def create_replan_candidate(project_path: str | Path, *, episode: int, instructions: str | None) -> str:
    """Register an empty candidate and return the candidate ID; candidate episodes are appended by window-by-window generation. Rejected when a candidate already exists or replanning cannot start from this episode."""
    project_dir = Path(project_path)
    pm = ProjectManager.for_project_dir(project_dir)
    candidate_id = uuid.uuid4().hex

    def _commit(p: dict[str, Any]) -> None:
        scope = replan_scope(project_dir, p, episode)
        p[REPLAN_CANDIDATE_KEY] = {
            "id": candidate_id,
            "episode": episode,
            "start": {"source_file": scope.source_file, "offset": scope.offset},
            "from_beginning": scope.from_beginning,
            "source_replaced": scope.source_replaced,
            "instructions": (instructions or "").strip() or None,
            "ledger_revision": ledger_layout_revision(p),
            "source_fingerprints": compute_source_fingerprints(discover_sources(project_dir, p)),
            "episodes": [],
            "complete": False,
        }

    pm.update_project(project_dir.name, _commit)
    logger.info("Replan started: project %s, from episode ID %s, candidate %s", project_dir.name, episode, candidate_id)
    return candidate_id


def discard_replan_candidate(project_path: str | Path, candidate_id: str) -> None:
    """Discard the candidate: nothing in the episode ledger changes."""
    project_dir = Path(project_path)
    pm = ProjectManager.for_project_dir(project_dir)

    def _commit(p: dict[str, Any]) -> None:
        _require_candidate(p, candidate_id)
        p.pop(REPLAN_CANDIDATE_KEY, None)

    pm.update_project(project_dir.name, _commit)
    logger.info("Replan candidate discarded: project %s, candidate %s", project_dir.name, candidate_id)


def record_replan_interruption(project_path: str | Path, candidate_id: str, reason: str) -> None:
    """Record why candidate generation stopped midway; does nothing when the candidate is gone (adopted or discarded)."""
    if reason not in REPLAN_INTERRUPTIONS:
        raise ValueError(f"Unknown interruption reason: {reason}")
    project_dir = Path(project_path)
    pm = ProjectManager.for_project_dir(project_dir)

    def _matches(p: Mapping[str, Any]) -> dict[str, Any] | None:
        candidate = replan_candidate(p)
        return candidate if candidate is not None and candidate.get("id") == candidate_id else None

    if _matches(pm.load_project(project_dir.name)) is None:
        return

    def _commit(p: dict[str, Any]) -> None:
        if (candidate := _matches(p)) is not None:
            candidate["interrupted"] = reason

    pm.update_project(project_dir.name, _commit)


def resume_replan_candidate(project_path: str | Path, candidate_id: str) -> str | None:
    """Continue generating a candidate that stopped midway: clear the interruption reason and return the instructions from when it was started.

    Rejected when the candidate already covers the end of the whole source (``candidate_complete``) or is outdated
    (``ledger_changed`` / ``source_changed``).
    """
    project_dir = Path(project_path)
    resumed: dict[str, str | None] = {}

    def _commit(p: dict[str, Any]) -> None:
        candidate = _require_candidate(p, candidate_id)
        if candidate.get("complete"):
            raise ReplanError("candidate_complete", "The new episode plan already reaches the end of the whole source text")
        stale = candidate_staleness(p, candidate, discover_sources(project_dir, p))
        if stale is not None:
            raise ReplanError(stale, "Episodes or the source changed after this plan was generated; it needs to be regenerated")
        candidate.pop("interrupted", None)
        instructions = candidate.get("instructions")
        resumed["instructions"] = instructions if isinstance(instructions, str) else None

    ProjectManager.for_project_dir(project_dir).update_project(project_dir.name, _commit)
    logger.info("Continuing replan candidate generation: project %s, candidate %s", project_dir.name, candidate_id)
    return resumed["instructions"]


def _require_candidate(project: Mapping[str, Any], candidate_id: str) -> dict[str, Any]:
    candidate = replan_candidate(project)
    if candidate is None or candidate.get("id") != candidate_id:
        raise ReplanError("candidate_not_found", "This new episode plan no longer exists")
    return candidate


@dataclass(frozen=True)
class _Adoption:
    """The ledger changes of one adoption, derived from the candidate and the current ledger."""

    replaced: list[int]
    retired: list[int]
    removed: list[int]
    needs_review: list[int]
    #: Replaced episodes whose source extends beyond the candidate's coverage (when the candidate was not generated to the end of the whole source).
    uncovered: list[int]
    moved: list[tuple[int, int, int]]
    #: Episode order after adoption: ``("old", episode ID)`` or ``("new", candidate episode index)``; retired episodes at the end.
    order: list[tuple[str, int]]


def _source_position(order: Mapping[str, int], source_range: Mapping[str, Any]) -> tuple[int, int, int] | None:
    """Map a candidate episode's source range (episode planning takes windows file by file, so candidate episodes do not span files) to (file index, start, end)."""
    rel, start, end = source_range.get("source_file"), source_range.get("start"), source_range.get("end")
    if not isinstance(rel, str) or rel not in order or not isinstance(start, int) or not isinstance(end, int):
        return None
    if source_range.get("end_file", rel) != rel:
        return None
    return order[rel], start, end


def _candidate_positions(candidate: Mapping[str, Any], docs: list[SourceDoc]) -> list[tuple[int, int, int]]:
    """Source positions of candidate episodes: (file index, start, end)."""
    order = {doc.rel_path: index for index, doc in enumerate(docs)}
    positions: list[tuple[int, int, int]] = []
    for episode in candidate_episodes(candidate):
        raw = episode.get("source_range")
        position = _source_position(order, raw) if isinstance(raw, Mapping) else None
        if position is None:
            raise ReplanError("candidate_invalid", "A candidate episode's source range does not fall within the whole source text")
        positions.append(position)
    return positions


def _plan_adoption(project_dir: Path, project: Mapping[str, Any], candidate: Mapping[str, Any]) -> _Adoption:
    docs = discover_sources(project_dir, project)
    stale = candidate_staleness(project, candidate, docs)
    if stale is not None:
        raise ReplanError(stale, "Episodes or the source changed after this plan was generated; it needs to be regenerated")
    positions = _candidate_positions(candidate, docs)
    if not positions:
        raise ReplanError("candidate_empty", "The new episode plan has no episodes yet")
    entries = _entries(project)
    placements = cut_episode_placements(project, docs)
    order = {doc.rel_path: index for index, doc in enumerate(docs)}
    source_file, offset = candidate_start(candidate)
    if source_file not in order:
        raise ReplanError("source_changed", "The file containing the replan starting point is no longer in the whole source text")
    start = (order[source_file], offset)
    replaced = _replaced_ids(
        entries,
        placements,
        episode=int(candidate.get("episode") or 0),
        start=start,
        from_beginning=bool(candidate.get("from_beginning")),
    )
    replaced_set = set(replaced)
    product_nums = discover_product_episode_nums(project_dir)
    ids = [parse_positive_episode_num(entry.get("episode")) for entry in entries]
    by_id = {num: entry for num, entry in zip(ids, entries, strict=True) if num is not None}
    retired = [num for num in replaced if episode_has_products(project_dir, num, by_id[num], product_nums=product_nums)]
    removed = [num for num in replaced if num not in retired]
    exact = {(fi, s, e) for fi, s, e in positions}
    anchors_valid = not candidate.get("source_replaced")
    needs_review = [
        num
        for num in retired
        if not anchors_valid
        or (placement := placements.get(num)) is None
        or placement.crosses_files
        or (placement.file_index, placement.start, placement.end) not in exact
    ]

    uncovered: list[int] = []
    if not candidate.get("complete"):
        cursor_file, cursor_offset = candidate_cursor(candidate)
        cursor = (order.get(cursor_file, len(order)), cursor_offset)
        uncovered = [
            num for num in replaced if (placement := placements.get(num)) is None or placement.end_position > cursor
        ]

    # Episodes from other sources are placed by anchor; entries before the first replaced episode stay in place
    first = min((index for index, num in enumerate(ids) if num in replaced_set), default=len(entries))
    before: list[int] = []
    attached: list[list[int]] = [[] for _ in positions]
    unanchored: list[int] = []
    previous_cut: int | None = None
    for index, (num, entry) in enumerate(zip(ids, entries, strict=True)):
        if num is None:
            continue
        if is_cut_episode(entry):
            previous_cut = num
        if index < first or num in replaced_set:
            continue
        placement = placements.get(previous_cut) if previous_cut is not None else None
        if previous_cut is None:
            before.append(num)
        elif placement is None or not anchors_valid:
            unanchored.append(num)
        elif placement.end_position <= start:
            before.append(num)
        else:
            anchor = placement.end_position
            slot = next(
                (i for i, (fi, _s, end) in enumerate(positions) if (fi, end) >= anchor),
                len(positions) - 1,
            )
            attached[slot].append(num)

    new_order: list[tuple[str, int]] = [("old", num) for num in ids[:first] if num is not None]
    new_order.extend(("old", num) for num in before)
    for index, group in enumerate(attached):
        new_order.append(("new", index))
        new_order.extend(("old", num) for num in group)
    new_order.extend(("old", num) for num in unanchored)
    new_order.extend(("old", num) for num in retired)

    old_positions = {num: index for index, num in enumerate((n for n in ids if n is not None), start=1)}
    moved = [
        (num, old_positions[num], new_position)
        for new_position, (kind, num) in enumerate(new_order, start=1)
        if kind == "old" and num not in replaced_set and old_positions[num] != new_position
    ]
    return _Adoption(
        replaced=replaced,
        retired=retired,
        removed=removed,
        needs_review=needs_review,
        uncovered=uncovered,
        moved=moved,
        order=new_order,
    )


@dataclass(frozen=True)
class ReplanAdoptionImpact:
    """The change list for adopting a candidate. ``revision`` is the fingerprint of this list, sent back on confirmation."""

    candidate: str
    episode: int
    old_count: int
    new_count: int
    #: Already in production: becomes an episode without source, marked stale, moved to the end of the episode order.
    retired: list[int]
    removed: list[int]
    needs_review: list[int]
    #: Episodes whose source extends beyond the new plan's coverage, likewise handled as replaced (when the new plan was not generated to the end of the whole source).
    uncovered: list[int]
    moved: list[tuple[int, int, int]]
    #: What the retired episodes lose when "delete them too" is checked: episode ID → the loss list of deleting an episode.
    losses: dict[int, dict[str, Any]]

    @property
    def revision(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["moved"] = [{"episode": num, "from": old, "to": new} for num, old, new in self.moved]
        data["losses"] = {str(num): loss for num, loss in self.losses.items()}
        data["revision"] = self.revision
        return data


def _adoption_impact(
    project_dir: Path, project: Mapping[str, Any], candidate: Mapping[str, Any]
) -> tuple[_Adoption, ReplanAdoptionImpact]:
    adoption = _plan_adoption(project_dir, project, candidate)
    losses = {num: episode_deletion_impact(project_dir, project, num).to_dict() for num in adoption.retired}
    impact = ReplanAdoptionImpact(
        candidate=str(candidate["id"]),
        episode=int(candidate.get("episode") or 0),
        old_count=len(adoption.replaced),
        new_count=len(candidate_episodes(candidate)),
        retired=adoption.retired,
        removed=adoption.removed,
        needs_review=adoption.needs_review,
        uncovered=adoption.uncovered,
        moved=adoption.moved,
        losses=losses,
    )
    return adoption, impact


@dataclass(frozen=True)
class ReplanConfirmationRequired:
    """Awaiting confirmation; when this object is returned, nothing has been written."""

    impact: ReplanAdoptionImpact


@dataclass(frozen=True)
class ReplanAdoptionResult:
    impact: ReplanAdoptionImpact
    episodes: list[int]
    deleted: list[int] = field(default_factory=list)


class _StaleConfirmation(Exception):
    def __init__(self, impact: ReplanAdoptionImpact):
        super().__init__("replan adoption needs confirmation")
        self.impact = impact


def _write_new_episode_file(project_dir: Path, episode: int, text: str) -> None:
    path = episode_source_path(project_dir, episode)
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _apply_adoption(
    project_dir: Path,
    project: dict[str, Any],
    candidate: Mapping[str, Any],
    adoption: _Adoption,
    *,
    delete_retired: bool = False,
) -> list[int]:
    """Rewrite ``project`` according to the derivation and write episode files and snapshots to disk; returns the new episode IDs of the candidate episodes.

    With ``delete_retired``, retired episodes keep their episode files and become episodes with their own source: when
    deleted afterwards, the episode source goes into the deletion record, and after restore it is still this episode's
    source.
    """
    docs = discover_sources(project_dir, project)
    texts = {doc.rel_path: doc.text for doc in docs}
    entries = _entries(project)
    by_id = {parse_positive_episode_num(entry.get("episode")): entry for entry in entries}
    drafts = candidate_episodes(candidate)
    new_ids = allocate_episode_ids(project, len(drafts))
    new_entries: list[dict[str, Any]] = []
    for num, draft in zip(new_ids, drafts, strict=True):
        entry: dict[str, Any] = {
            "episode": num,
            "title": draft.get("title") or "",
            "script_file": episode_script_relpath(num),
            SOURCE_ORIGIN_FIELD: SourceOrigin.WHOLE_SOURCE.value,
            "source_range": dict(draft["source_range"]),
            "hook": draft.get("hook") or "",
            "ledger_status": "planned",
        }
        if isinstance(draft.get("outline"), Mapping):
            entry["outline"] = dict(draft["outline"])
        # When a new episode ID already has artifacts on disk (manual leftovers beyond the historical highest number), mark it stale; artifacts are not deleted
        if has_downstream_products(project_dir, num, entry):
            script_review.mark_ledger_stale(project_dir, project, entry, num)
        new_entries.append(entry)
    for num in adoption.retired:
        entry = by_id[num]
        kind = entry_source_kind(project, entry)
        entry[SOURCE_ORIGIN_FIELD] = (SourceOrigin.OWN if delete_retired else SourceOrigin.NONE).value
        if delete_retired:
            record_episode_kind(project, entry, kind)
        entry.pop("source_range", None)
        script_review.mark_ledger_stale(project_dir, project, entry, num)
    project["episodes"] = [by_id[num] if kind == "old" else new_entries[num] for kind, num in adoption.order]
    project[SOURCE_FINGERPRINTS_KEY] = dict(candidate.get("source_fingerprints") or {})
    project.pop(REPLAN_CANDIDATE_KEY, None)

    for num in adoption.replaced:
        path = episode_source_path(project_dir, num)
        if delete_retired and num in adoption.retired:
            continue
        # derived episode source replaced on replan adoption; can be regenerated from the episode ledger
        path.unlink(missing_ok=True)
    for num, entry in zip(new_ids, new_entries, strict=True):
        source_range = entry["source_range"]
        text = texts[source_range["source_file"]][source_range["start"] : source_range["end"]]
        _write_new_episode_file(project_dir, num, text)
    refreshed = {draft["source_range"]["source_file"] for draft in drafts}
    sync_source_snapshots(project_dir, project, texts, refreshed=refreshed)
    return new_ids


def adopt_replan_candidate(
    project_path: str | Path, candidate_id: str, *, revision: str | None = None, delete_retired: bool = False
) -> ReplanAdoptionResult | ReplanConfirmationRequired:
    """Adopt the candidate. When ``revision`` does not match the fingerprint of the current change list (including when not passed), only return the list and write nothing.

    When ``delete_retired`` is True, retired episodes are moved one by one into the project trash after the adoption
    commit, the same way as deleting an episode; episodes whose deletion fails remain as episodes with their own source.
    """
    project_dir = Path(project_path)
    pm = ProjectManager.for_project_dir(project_dir)
    project_name = project_dir.name
    project = pm.load_project(project_name)
    candidate = _require_candidate(project, candidate_id)
    adoption, impact = _adoption_impact(project_dir, project, candidate)
    if revision != impact.revision:
        return ReplanConfirmationRequired(impact=impact)

    planned_first = episode_id_high_water(project) + 1
    new_ids = range(planned_first, planned_first + impact.new_count)
    legacy = set(legacy_cut_episode_ids(project)).intersection(adoption.replaced)
    if delete_retired:
        legacy.difference_update(adoption.retired)
    touched = [*adoption.replaced, *new_ids]
    formal_paths = [episode_source_path(project_dir, num) for num in touched]
    archives = EpisodeFileArchives(
        project_dir,
        legacy.union(new_ids),
        formal_paths,
        source_files=whole_source_files(project),
    )
    committed: dict[str, Any] = {}

    def _commit(p: dict[str, Any]) -> None:
        locked_candidate = _require_candidate(p, candidate_id)
        locked_adoption, locked_impact = _adoption_impact(project_dir, p, locked_candidate)
        if locked_impact.revision != revision:
            raise _StaleConfirmation(locked_impact)
        if episode_id_high_water(p) + 1 != planned_first:
            raise ReplanError("conflict", "The episode ledger was just changed; this adoption was not applied")
        archives.apply()
        committed["episodes"] = _apply_adoption(
            project_dir, p, locked_candidate, locked_adoption, delete_retired=delete_retired
        )

    try:
        pm.update_project(project_name, _commit, formal_paths=archives.prepare_protected_paths)
    except _StaleConfirmation as exc:
        return ReplanConfirmationRequired(impact=exc.impact)
    deleted = _delete_retired(pm, project_name, impact.retired) if delete_retired else []
    logger.info(
        "Replan adopted: project %s, new episodes %s, retired %s, removed %s, deleted %s",
        project_name,
        committed["episodes"],
        impact.retired,
        impact.removed,
        deleted,
    )
    return ReplanAdoptionResult(impact=impact, episodes=committed["episodes"], deleted=deleted)


def _delete_retired(pm: ProjectManager, project_name: str, episodes: Iterable[int]) -> list[int]:
    deleted: list[int] = []
    for episode in episodes:
        try:
            outcome = delete_episode(pm, project_name, episode)
            if isinstance(outcome, EpisodeDeletionConfirmationRequired):
                outcome = delete_episode(pm, project_name, episode, revision=outcome.impact.revision)
        except (EpisodeManagementError, OSError, ValueError):
            logger.warning("Failed to delete retired episode after adoption: project %s, episode ID %s", project_name, episode, exc_info=True)
            continue
        if not isinstance(outcome, EpisodeDeletionConfirmationRequired):
            deleted.append(episode)
    return deleted


def replan_candidate_summary(project_dir: Path, project: Mapping[str, Any]) -> dict[str, Any] | None:
    """Summary and per-episode changes of the "new episode plan"; returns None when there is no candidate.

    When ``stale`` is not None the candidate is outdated: only the candidate's own content is given, and adoption is not
    derived.
    """
    candidate = replan_candidate(project)
    if candidate is None:
        return None
    docs = discover_sources(project_dir, project)
    texts = {doc.rel_path: doc.text for doc in docs}
    language = project.get("source_language") if isinstance(project.get("source_language"), str) else None
    stale = candidate_staleness(project, candidate, docs)
    placements = cut_episode_placements(project, docs) if stale is None else {}
    order = {doc.rel_path: index for index, doc in enumerate(docs)}
    adoption: _Adoption | None = None
    if stale is None and candidate_episodes(candidate):
        try:
            adoption = _plan_adoption(project_dir, project, candidate)
        except ReplanError:
            adoption = None
    replaced = set(adoption.replaced) if adoption is not None else set()
    anchors_valid = not candidate.get("source_replaced")

    episodes: list[dict[str, Any]] = []
    total_units = 0
    for draft in candidate_episodes(candidate):
        span = parse_source_range(draft)
        if span is None or span.crosses_files:
            continue
        rel, start, end = span.source_file, span.start, span.end
        segment = texts.get(rel, "")[start:end]
        units = count_reading_units(segment, language)
        total_units += units
        first_sentence, last_sentence = edge_sentences(segment)
        overlaps: list[int] = []
        same_as: int | None = None
        if anchors_valid and rel in order:
            for num in sorted(replaced, key=lambda n: placements[n].position if n in placements else (0, 0)):
                placement = placements.get(num)
                if placement is None:
                    continue
                if placement.position < (order[rel], end) and (order[rel], start) < placement.end_position:
                    overlaps.append(num)
                if not placement.crosses_files and placement.position == (order[rel], start) and placement.end == end:
                    same_as = num
        episodes.append(
            {
                "title": draft.get("title") or "",
                "hook": draft.get("hook") or "",
                "source_file": rel,
                "start": start,
                "end": end,
                "units": units,
                "first_sentence": first_sentence,
                "last_sentence": last_sentence,
                "same_as": same_as,
                "overlaps": overlaps,
            }
        )
    source_file, offset = candidate_start(candidate)
    cursor_file, cursor_offset = candidate_cursor(candidate)
    interrupted = candidate.get("interrupted")
    return {
        "id": candidate["id"],
        "episode": candidate.get("episode"),
        "instructions": candidate.get("instructions"),
        "complete": bool(candidate.get("complete")),
        "interrupted": interrupted if interrupted in REPLAN_INTERRUPTIONS else None,
        "stale": stale,
        "start": {"source_file": source_file, "offset": offset},
        "end": {"source_file": cursor_file, "offset": cursor_offset},
        "old_count": len(adoption.replaced) if adoption is not None else None,
        "new_count": len(episodes),
        "units": total_units,
        "average_units": round(total_units / len(episodes)) if episodes else None,
        "retired": adoption.retired if adoption is not None else [],
        "removed": adoption.removed if adoption is not None else [],
        "needs_review": adoption.needs_review if adoption is not None else [],
        "uncovered": adoption.uncovered if adoption is not None else [],
        "moved": [
            {"episode": num, "from": old, "to": new}
            for num, old, new in (adoption.moved if adoption is not None else [])
        ],
        "episodes": episodes,
    }


def render_replan_adoption_text(
    impact: Mapping[str, Any] | ReplanAdoptionImpact, project: Mapping[str, Any], translate: Callable[..., str]
) -> dict[str, str]:
    """Render the change list as confirmation text: ``text`` is the consequence of adoption, ``delete_text`` is what is lost when "delete them too" is checked.

    Episodes are referred to by title or by their episode position before adoption. The Web confirmation dialog only
    shows these two texts.
    """
    data = impact.to_dict() if isinstance(impact, ReplanAdoptionImpact) else dict(impact)

    def name(episode: int) -> str:
        return episode_display_name(project, episode, translate)

    separator = translate("episode_replan_adopt_separator")
    lines = [
        translate(
            "episode_replan_adopt_summary",
            name=name(int(data["episode"])),
            old=data["old_count"],
            new=data["new_count"],
        )
    ]
    if data.get("uncovered"):
        lines.append(
            translate("episode_replan_adopt_uncovered", episodes=separator.join(name(num) for num in data["uncovered"]))
        )
    if data["retired"]:
        lines.append(
            translate("episode_replan_adopt_retired", episodes=separator.join(name(num) for num in data["retired"]))
        )
    if data["removed"]:
        lines.append(
            translate("episode_replan_adopt_removed", episodes=separator.join(name(num) for num in data["removed"]))
        )
    if data["moved"]:
        moved = separator.join(
            translate("episode_replan_adopt_moved_item", name=name(item["episode"]), old=item["from"], new=item["to"])
            for item in data["moved"]
        )
        lines.append(translate("episode_replan_adopt_moved", episodes=moved))
    delete_lines: list[str] = []
    if data["retired"]:
        delete_lines.append(translate("episode_replan_delete_heading"))
        losses = data.get("losses") or {}
        for num in data["retired"]:
            loss = losses.get(str(num)) or losses.get(num)
            items = render_episode_loss_items(loss, project, translate) if isinstance(loss, Mapping) else []
            delete_lines.append(
                translate(
                    "episode_replan_delete_item",
                    name=name(num),
                    items=translate("episode_delete_separator").join(items),
                )
                if items
                else name(num)
            )
    return {"text": "\n".join(lines), "delete_text": "\n".join(delete_lines)}


__all__ = [
    "REPLAN_CANDIDATE_KEY",
    "REPLAN_INTERRUPTIONS",
    "ReplanAdoptionImpact",
    "ReplanAdoptionResult",
    "ReplanConfirmationRequired",
    "ReplanError",
    "ReplanScope",
    "adopt_replan_candidate",
    "candidate_cursor",
    "candidate_episodes",
    "candidate_staleness",
    "candidate_start",
    "create_replan_candidate",
    "discard_replan_candidate",
    "ledger_layout_revision",
    "record_replan_interruption",
    "render_replan_adoption_text",
    "replan_candidate",
    "replan_candidate_summary",
    "replan_scope",
    "resume_replan_candidate",
]
