"""Episode planning service: read a source window → call the project's configured text model → write the episode ledger and derive episode files.

plan() takes a source window starting from the planning start derived from the ledger (the end of the last cut
episode by source position, see :func:`lib.episode.episode_sources.planning_start`); the text model plans, in one
go, all episodes in the window with complete story arcs (title/hook/cut anchor; drama also gets an episode outline),
with strict schema constraints + mechanical checks of anchor existence/uniqueness/continuity, retrying
automatically with the previous round's failure reasons on failure. The file order of the whole source follows the
manifest order registered in the project. Episodes with their own source and episodes without source do not occupy
the whole source and do not block planning; newly cut episodes come right after the last cut episode, at the end
when the ledger has no cut episodes yet.
When no cut point with a complete story arc is found in the window, the model returns an empty list and this batch
fails with :class:`NoCutPointError`.

The write phase is done under the same project lock: write the ledger + write the episode files of this batch's new
episodes (other episodes' files are untouched) + clean up the remainder file + sync the source snapshot. Replan
candidates are generated window by window by :meth:`EpisodePlanner.plan_candidate`, written into the candidate and
not the ledger (see :mod:`lib.episode.episode_replan`). The window is fixed at
:data:`PLANNING_WINDOW_CHARS`, and the number of episodes per batch is derived from the text model's actual effective
output limit (see :func:`episodes_per_batch`); neither is a creator parameter and project settings cannot override
them (see docs/adr/0032, 0044). If a newly committed episode ID already has downstream artifacts on disk (historical
leftovers), it is marked stale rather than having its status overwritten, and the artifacts are not deleted.
"""

from __future__ import annotations

import asyncio
import json
import logging
import statistics
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from lib.backends.providers import CallPurpose
from lib.backends.text_backends.base import (
    StructuredOutputExhaustedError,
    TextGenerationRequest,
    TextOutputTruncatedError,
    TextTaskType,
    summarize_validation_error,
)
from lib.backends.text_generator import TextGenerator
from lib.episode.episode_excerpts import edge_sentences
from lib.episode.episode_ids import allocate_episode_ids, episode_id_high_water
from lib.episode.episode_ledger import (
    SOURCE_FINGERPRINTS_KEY,
    SourceDoc,
    SourceSpan,
    compute_source_fingerprints,
    has_downstream_products,
    mismatched_source_fingerprints,
    normalize_source_text,
    parse_episode_num,
    parse_source_range,
)
from lib.episode.episode_paths import episode_script_relpath, episode_source_path
from lib.episode.episode_replan import (
    ReplanError,
    candidate_cursor,
    candidate_episodes,
    candidate_start,
    replan_candidate,
)
from lib.episode.episode_sources import (
    SOURCE_ORIGIN_FIELD,
    EpisodeFileArchives,
    SourceOrigin,
    cut_episode_placements,
    cut_insert_index,
    discover_sources,
    is_cut_episode,
    legacy_cut_episode_ids,
    planning_start,
    span_text,
    sync_source_snapshots,
    unsplit_range_ending_at,
    whole_source_files,
)
from lib.episode.episode_target_volume import EpisodeTargetVolume, resolve_episode_target_volume
from lib.episode.source_kinds import DEFAULT_SOURCE_KIND, whole_source_file_kind
from lib.infra.async_thread import run_sync_transaction
from lib.infra.path_safety import PathTraversalError, safe_join
from lib.infra.text_metrics import count_reading_units, reading_unit_noun
from lib.infra.text_utils import strip_json_code_fences
from lib.project.project_manager import ProjectManager
from lib.prompts.prompt_templates.builtin import builtin_templates
from lib.script import script_review

logger = logging.getLogger(__name__)

# Source window size per batch in characters; not a creator parameter, cannot be overridden by Web, Agent or project settings
PLANNING_WINDOW_CHARS = 50000

# Estimated tokens each episode takes in structured output (title, hook, anchor; drama also story beats and next-episode teaser),
# erring on the high side; drama is actually about 250–450 tokens
_EPISODE_OUTPUT_TOKENS = {"drama": 500, "narration": 200}

# Share of the output limit reserved for episode entries: reasoning models' thinking tokens and the JSON wrapper count against the same limit
_OUTPUT_SAFETY_FACTOR = 0.5

_MAX_PLAN_ATTEMPTS = 3

# Maximum number of already-planned context entries injected into the prompt (keeps continuation coherent without bloating the prompt)
_CONTEXT_EPISODES_LIMIT = 5

# Maximum number of episode numbers missing position records listed one by one in the rejection message (an old whole-book project may lack it
# for every episode; listing each would blow the error message up into a list of hundreds of episodes)
_MISSING_RANGE_LISTED_LIMIT = 10


class EpisodePlanningError(RuntimeError):
    """Episode planning failed (source missing, validation retries exhausted, etc.)."""


class PlanningConflictError(EpisodePlanningError):
    """The ledger was modified concurrently during planning and the commit was rejected; calling again plans from the new state."""


class NoCutPointError(EpisodePlanningError):
    """No cut point with a complete story arc in the window. ``source_file`` / ``offset`` is the start of this batch's unsplit source."""

    def __init__(self, *, source_file: str, offset: int):
        self.source_file = source_file
        self.offset = offset
        super().__init__(
            f"No cut point with a complete story arc in the source of {source_file} from offset {offset}; "
            "split this part manually first, then continue planning from the split."
        )


class PlanningOutputTruncatedError(EpisodePlanningError, TextOutputTruncatedError):
    """The text model's output was truncated during episode planning: both a planning failure and a :class:`TextOutputTruncatedError`, with the latter's fields."""

    def __init__(self, cause: TextOutputTruncatedError):
        TextOutputTruncatedError.__init__(
            self,
            provider=cause.provider,
            model=cause.model,
            output_tokens=cause.output_tokens,
            provider_id=cause.provider_id,
            custom_model=cause.custom_model,
        )


def episodes_per_batch(max_output_tokens: int, content_mode: str) -> int:
    """每批最多规划的集数 = 规划预算 × 安全系数 ÷ 每集输出估算，至少 1 集。"""
    estimate = _EPISODE_OUTPUT_TOKENS["drama" if content_mode == "drama" else "narration"]
    return max(1, int(max_output_tokens * _OUTPUT_SAFETY_FACTOR) // estimate)


@dataclass
class EpisodePlanSummary:
    """Single-episode summary: title + hook + size (reading units by source_language) + first and last sentence of the episode source."""

    episode: int
    title: str
    hook: str
    reading_units: int
    ledger_status: str
    first_sentence: str
    last_sentence: str


@dataclass
class LedgerStats:
    """Snapshot of the size distribution across the whole ledger (computed mechanically, no threshold judgments like "how small counts as tiny").

    Semantic judgments (whether it conflicts with the user's structural preferences such as "one chapter per episode" or
    "32 episodes in total") are left to the main Agent; this only reports distribution facts.
    """

    total_episodes: int
    smallest: list[tuple[int, int]]
    median_units: int | None
    target_volume: EpisodeTargetVolume | None


@dataclass
class PlanResult:
    episodes: list[EpisodePlanSummary]
    cursor: dict[str, Any] | None
    source_exhausted: bool = False
    stale_episodes: list[int] = field(default_factory=list)
    total_planned: int = 0
    ledger_stats: LedgerStats | None = None


@dataclass
class _PlanningProgress:
    """Global progress snapshot when planning this batch; injected into the prompt only when instructions are non-empty (for the model to work out the cut pace)."""

    planned_count: int
    remaining_units: int
    window_units: int


@dataclass(frozen=True)
class CandidateEpisodeSummary:
    """Candidate episode summary: no episode ID allocated yet."""

    title: str
    hook: str
    reading_units: int
    first_sentence: str
    last_sentence: str


@dataclass
class CandidatePlanResult:
    """Result of one candidate generation batch: the candidate episodes appended in this batch, whether the candidate already covers the end of the whole source, and the candidate's episode count."""

    episodes: list[CandidateEpisodeSummary]
    source_exhausted: bool
    total: int


@dataclass(frozen=True)
class _Window:
    """The source to read in this batch: the text in one file from ``start`` to ``limit``; the window is taken from ``start``."""

    source_rel: str
    text: str
    start: int
    limit: int
    #: There is no more source to plan after ``limit``: the last file of the whole source, or the end of the gap when planning a gap.
    reaches_end: bool
    #: An existing episode comes right after ``limit`` (planning a gap): the last window must plan up to ``limit``, leaving no tail.
    followed_by_episode: bool = False

    def end(self, window_chars: int) -> int:
        # Window elasticity: when the remaining text is less than 1.2× the window, take it all, so the next batch is not left with only an orphan remainder
        # forced to become an episode on its own (the mechanical cause of tiny episodes). The variation bought by the factor 1.2 is small enough
        # that regular batches do not noticeably exceed the size expected from the window setting.
        return self.limit if self.limit - self.start <= window_chars * 1.2 else self.start + window_chars

    def is_final(self, window_chars: int) -> bool:
        return self.end(window_chars) >= self.limit


_DRAFT_CONFIG = ConfigDict(extra="forbid")


class NarrationEpisodeDraft(BaseModel):
    """narration 条目：精确切分锚点 + 钩子。"""

    model_config = _DRAFT_CONFIG

    title: str = Field(min_length=1)
    hook: str = Field(min_length=1)
    end_anchor: str = Field(min_length=2)


class DramaEpisodeDraft(NarrationEpisodeDraft):
    """drama 条目加厚为分集大纲：故事节点 + 下集预告语。"""

    story_beats: list[str] = Field(min_length=1)
    next_episode_teaser: str | None = None


class NarrationPlanDraft(BaseModel):
    """空列表表示窗口内找不到剧情弧完整的切分点。"""

    model_config = _DRAFT_CONFIG

    episodes: list[NarrationEpisodeDraft]


class DramaPlanDraft(BaseModel):
    """空列表表示窗口内找不到剧情弧完整的切分点。"""

    model_config = _DRAFT_CONFIG

    episodes: list[DramaEpisodeDraft]


class _DraftRejected(Exception):
    """A single round of LLM output was rejected by schema / mechanical validation; reasons are injected into the next retry prompt."""

    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


# Full/half-width punctuation folding table: maps the full-width / ideographic forms of the same punctuation to the half-width canonical form, only used to build
# the folded copy for matching, never persisted. Character-by-character 1:1 mapping (length unchanged), so folded coordinates are exact NFC coordinates.
_PUNCT_FOLD: dict[str, str] = {
    "。": ".",
    "．": ".",
    "，": ",",
    "！": "!",
    "？": "?",
    "：": ":",
    "；": ";",
    "（": "(",
    "）": ")",
    "～": "~",
    "〜": "~",
    "“": '"',
    "”": '"',
    "‘": "'",
    "’": "'",
    "＂": '"',
    "＇": "'",
}
# Folded values must be single characters: the 1:1 equal-length per-character mapping of _fold_for_match depends on it. If a mapping folded into several characters,
# offsets in the folded string would drift from the NFC source and end = start + len(anchor) would compute a wrong cut. Violations are caught at import time.
assert all(len(dst) == 1 for dst in _PUNCT_FOLD.values()), "fold table values must be single characters to keep the mapping length-preserving"


def _fold_for_match(text: str) -> str:
    """Build the folded copy for matching: fold full/half-width punctuation + fold each whitespace character into one half-width space (equal length per character, consecutive whitespace not merged).

    Strict 1:1 per-character mapping (each character maps to exactly one character; consecutive whitespace is kept one by
    one at the original count, not compressed), so the length equals the source and offsets in the folded string are
    exact offsets in the source's NFC coordinate system. Tolerance is limited to full/half-width punctuation and the
    width of single whitespace characters; no edit-distance / semantic fuzzy matching.
    """
    out: list[str] = []
    for ch in text:
        folded = _PUNCT_FOLD.get(ch)
        if folded is not None:
            out.append(folded)
        elif ch.isspace():
            out.append(" ")
        else:
            out.append(ch)
    return "".join(out)


def _find_all_overlapping(haystack: str, needle: str) -> list[int]:
    """Collect all start positions of needle in haystack (overlaps allowed).

    str.count only counts non-overlapping matches and would misjudge overlapping occurrences (e.g. "aaa" in "aaaa") as
    unique; a sliding search with step 1 decides 0/1/many under the overlap-allowed rule. An empty needle returns an
    empty list right away (the caller's anchor is constrained by min_length=2 and cannot be empty; this is only the
    helper's defensive boundary).
    """
    if not needle:
        return []
    starts: list[int] = []
    found = haystack.find(needle)
    while found != -1:
        starts.append(found)
        found = haystack.find(needle, found + 1)
    return starts


def _resolve_boundaries(
    window: str,
    drafts: list[NarrationEpisodeDraft],
    *,
    snap_whitespace_tail: bool,
) -> list[int]:
    """Resolve each episode's end_anchor to an end offset relative to the window, checking existence/uniqueness/continuity.

    Ranges are continuous and non-overlapping by construction from the anchors: episode i = [end of episode i-1, end of
    episode i's anchor). When only whitespace remains at the end (``snap_whitespace_tail=True``, i.e. plan hit the
    window at the end of the full text), the last episode is snapped to the end of the window, so after snapping every
    character belongs to some episode.

    Anchor location is tiered: first an exact ``find`` (a hit equals a byte-by-byte match exactly; Tier1 does no
    normalization at all); when exact matching misses, fall back to tolerance: first apply the same
    ``normalize_source_text`` normalization as the window (NFC + unified line breaks) to a copy of the anchor, closing
    the whole class of "window normalized, anchor not" mismatches at once, then scan the folded copy under the
    equivalence of folded full/half-width punctuation + folded whitespace width. Folding is a 1:1 equal-length mapping
    over the window, so the hit start is the exact start in the normalized coordinate system; the span uses the
    normalized anchor length (``normalize_source_text`` is not length-preserving; end must use the normalized anchor
    length, not the original anchor length, otherwise \\r or combining characters lengthening it would make offsets
    drift). Slices are still taken from the normalized source, without rewriting source punctuation. If there are still
    several hits after folding, the "cannot be located uniquely" rejection stands.
    """
    reasons: list[str] = []
    ends: list[int] = []
    pos = 0
    ordering_valid = True
    folded_window: str | None = None
    for idx, ep in enumerate(drafts, start=1):
        anchor = ep.end_anchor
        # exact hit: span is the original anchor length (byte-identical with the window)
        match_len = len(anchor)
        starts = _find_all_overlapping(window, anchor)
        matched_by_fold = False
        if not starts:
            # Exact match missed: fall back to tolerant matching. Apply exactly the same normalization as the window to the "anchor copy used for matching"
            # (normalize_source_text: NFC + unified line breaks; the window is produced by it in the first place), then fold full/half-width punctuation
            # and whitespace width, and locate the exact offset in the folded copy of equal length to the window; Tier1 byte-level behavior and source coordinates
            # are unchanged. normalize_source_text is not length-preserving, so the end span uses the normalized anchor length match_len (not the original
            # anchor length), aligned with the normalized coordinate system, avoiding offset drift from \r / combining characters lengthening it and corrupting slice coordinates.
            if folded_window is None:
                folded_window = _fold_for_match(window)
            normalized_anchor = normalize_source_text(anchor)
            starts = _find_all_overlapping(folded_window, _fold_for_match(normalized_anchor))
            if starts:
                matched_by_fold = True
                match_len = len(normalized_anchor)
        if not starts:
            reasons.append(f"第 {idx} 条的 end_anchor 在原文窗口中不存在（必须逐字摘抄，含标点）: {anchor!r}")
            ordering_valid = False
            continue
        if len(starts) > 1:
            if matched_by_fold:
                # On the folding path, "occurs N times" is the count after aligning punctuation / whitespace folding; counting the literal anchor character by character the model
                # often finds 0; the counting rule must be stated, otherwise the model cannot reconcile it and may resubmit the same anchor until retries run out
                reasons.append(
                    f"第 {idx} 条的 end_anchor 在原文窗口中按归一（NFC 与换行统一）及标点全/半角、空白折叠对齐后出现 {len(starts)} 次"
                    f"（逐字精确匹配可能为 0 次），无法唯一定位，请改用更长或更独特、与原文逐字一致的片段: {anchor!r}"
                )
            else:
                reasons.append(
                    f"第 {idx} 条的 end_anchor 在原文窗口中出现 {len(starts)} 次，无法唯一定位，"
                    f"请改用更长或更独特的片段: {anchor!r}"
                )
            ordering_valid = False
            continue
        end = starts[0] + match_len
        if ordering_valid and end <= pos:
            reasons.append(
                f"第 {idx} 条的 end_anchor 位置不在上一集结尾之后（各集范围必须连续推进、不重叠）: {anchor!r}"
            )
            ordering_valid = False
            continue
        ends.append(end)
        pos = end
    if reasons:
        raise _DraftRejected(reasons)
    if snap_whitespace_tail and ends[-1] < len(window) and not window[ends[-1] :].strip():
        ends[-1] = len(window)
    return ends


def _ledger_entry_from_draft(
    draft_ep: NarrationEpisodeDraft,
    *,
    num: int,
    source_rel: str,
    start: int,
    end: int,
    status: str,
) -> dict[str, Any]:
    """Materialize a single-episode draft as a ledger entry."""
    entry: dict[str, Any] = {
        "episode": num,
        "title": draft_ep.title,
        "script_file": episode_script_relpath(num),
        SOURCE_ORIGIN_FIELD: SourceOrigin.WHOLE_SOURCE.value,
        "source_range": {"source_file": source_rel, "start": start, "end": end},
        "hook": draft_ep.hook,
        "ledger_status": status,
    }
    if isinstance(draft_ep, DramaEpisodeDraft):
        entry["outline"] = {
            "story_beats": list(draft_ep.story_beats),
            "next_episode_teaser": draft_ep.next_episode_teaser,
        }
    return entry


def _candidate_entry_from_draft(
    draft_ep: NarrationEpisodeDraft, *, source_rel: str, start: int, end: int
) -> dict[str, Any]:
    """Materialize a single-episode draft as a candidate episode: same title, hook, source range and episode outline as a ledger entry; the episode ID is allocated on adoption."""
    entry: dict[str, Any] = {
        "title": draft_ep.title,
        "hook": draft_ep.hook,
        "source_range": {"source_file": source_rel, "start": start, "end": end},
    }
    if isinstance(draft_ep, DramaEpisodeDraft):
        entry["outline"] = {
            "story_beats": list(draft_ep.story_beats),
            "next_episode_teaser": draft_ep.next_episode_teaser,
        }
    return entry


def _language_of(project: Mapping[str, Any]) -> str | None:
    language = project.get("source_language")
    return language if isinstance(language, str) else None


_REPLAN_FROM_FIRST = "in the \"Episodes\" view select the first cut episode and choose \"Replan from this episode\"; or have the Agent call reset_episode_planning (without episode_id)"


def _source_changed_error(paths: list[str]) -> EpisodePlanningError:
    """Build the rejection error for changed source: name the changed files and point to a full reset."""
    return EpisodePlanningError(
        f"Source files were modified or removed: {', '.join(paths)}. Ledger coordinates are bound to the source text "
        f"before the change, so continuing would silently cut the wrong text; replan from the first cut episode: "
        f"{_REPLAN_FROM_FIRST}."
    )


def _missing_source_range_error(nums: list[int]) -> EpisodePlanningError:
    """Build the rejection error for a ledger with leftover episodes from the old split flow: name the episode IDs and point to a full reset."""
    listed = ", ".join(str(num) for num in nums[:_MISSING_RANGE_LISTED_LIMIT])
    if len(nums) > _MISSING_RANGE_LISTED_LIMIT:
        listed += f" ({len(nums)} episodes in total)"
    return EpisodePlanningError(
        f"Cut episodes with IDs {listed} in the ledger have no source range record (source_range), so planning "
        "cannot continue from them: they were cut by the old split flow, and their episode files are their final "
        "record, which can neither be rebuilt nor tell where the next batch starts. These episodes can still get "
        "script planning as usual; only if they really need re-splitting, replan from the first cut episode: "
        f"{_REPLAN_FROM_FIRST} (their episode files are renamed and kept, downstream artifacts are not deleted)."
    )


class EpisodePlanner:
    """Episode planner. When ``generator`` is None it can only be constructed; calling plan() raises.

    ``window_chars`` is only for tests to shrink the window; production calls always use :data:`PLANNING_WINDOW_CHARS`.
    """

    def __init__(
        self,
        project_path: str | Path,
        generator: TextGenerator | None = None,
        *,
        max_attempts: int = _MAX_PLAN_ATTEMPTS,
        window_chars: int = PLANNING_WINDOW_CHARS,
    ):
        self.project_path = Path(project_path)
        self.project_name = self.project_path.name
        self.generator = generator
        self.max_attempts = max_attempts
        self.window_chars = window_chars
        self.pm = ProjectManager.for_project_dir(self.project_path)

    @classmethod
    async def create(cls, project_path: str | Path) -> EpisodePlanner:
        """Async factory: create the text backend from project config (the same SCRIPT task config chain as script generation)."""
        project_name = Path(project_path).name
        generator = await TextGenerator.create(TextTaskType.SCRIPT, project_name, purpose=CallPurpose.EPISODE_PLANNING)
        return await asyncio.to_thread(cls, project_path, generator)

    async def plan(
        self,
        instructions: str | None = None,
        *,
        on_more_to_plan: Callable[[], Awaitable[None]] | None = None,
        gap: tuple[str, int] | None = None,
    ) -> PlanResult:
        """Plan the next batch of episodes: take a window from the planning start derived from the ledger, produce episodes with complete story arcs and commit them to the ledger.

        When the current source file has no valid content left, advance to the next file in whole-source manifest order;
        ``source_exhausted=True`` means all source files have been planned.

        ``on_more_to_plan`` is called once when the whole source still has source to plan after this batch: when the window
        does not contain the end of the whole source, it is called before requesting the model; when it does, it is called
        when the batch the model returned did not plan up to the end (e.g. cut off by the per-batch episode limit).
        It is not called when the source is fully planned or this batch fails.

        ``gap`` is the end ``(source file, offset)`` of an unsplit stretch: only the unsplit stretch ending there is planned
        (a gap left by deleting a cut episode, etc.), starting from the end of the nearest preceding cut episode in the same
        file, with nothing planned past the end; new episodes are inserted by source position and replace no episode.
        ``source_exhausted=True`` then means this stretch has been fully planned.

        ``instructions`` are optional user instructions for episode planning (e.g. align cuts with chapters); empty after
        strip counts as not passed; when non-empty they are injected as is into the neutral "instructions" section of the
        planning prompt, and how strongly to follow them is expressed by the instructions text itself. Planning runs in
        several batches by window and instructions are not persisted, so callers must pass them again on every batch's plan
        call.

        If a newly committed episode number already has downstream artifacts on disk (script/script_plan/media, see
        :func:`lib.episode.episode_ledger.has_downstream_products`), the episode has actually been consumed already
        (typical case: first a partial ``reset_episode_planning`` back to an earlier episode number, then replanning with
        new ``instructions`` where the new layout overlaps the originally consumed range); such episodes are marked
        ``stale`` directly on commit (artifacts not deleted) and returned in ``PlanResult.stale_episodes``, with no extra
        confirmation needed, since the reset phase already confirmed the consumed episodes once.
        """
        planning_instructions = (instructions or "").strip() or None

        def snapshot() -> tuple[dict, list[SourceDoc], dict[str, str]]:
            project = self.pm.load_project(self.project_name)
            self._check_source_ranges(project)
            sources = discover_sources(self.project_path, project)
            self._check_source_fingerprints(project, sources=sources)
            return project, sources, compute_source_fingerprints(sources)

        # The baseline re-checked at commit keeps only the fingerprint digests, without holding the full text of source files not involved in this batch:
        # discover_sources has already read the text of all files in the whole source to compute this batch's fingerprints; below, this function
        # explicitly releases that list, so large multi-source projects do not keep holding the whole text set while waiting across model calls
        project, pre_call_sources, used_fingerprints = await asyncio.to_thread(snapshot)
        source_order = [doc.rel_path for doc in pre_call_sources]

        start_ref = (
            self._effective_start(project, pre_call_sources)
            if gap is None
            else _gap_start(project, pre_call_sources, gap)
        )
        source_rel, start = start_ref
        text = next(doc.text for doc in pre_call_sources if doc.rel_path == source_rel)
        if start > len(text):
            raise EpisodePlanningError(f"Planning start out of range: {source_rel} length {len(text)}, start {start}; check the ledger")
        # End point of planning in the current file: the end of the gap when planning a gap, otherwise the end of the file
        limit = len(text) if gap is None else gap[1]
        while not text[start:limit].strip():
            next_rel = None if gap is not None else _next_source_rel(source_order, source_rel)
            if next_rel is None:
                project = await self._backfill_source_fingerprints_if_missing(
                    project,
                    used_fingerprints=used_fingerprints,
                )
                return PlanResult(
                    episodes=[],
                    cursor={"source_file": source_rel, "offset": start},
                    source_exhausted=True,
                    total_planned=_count_planned_episodes(project),
                    ledger_stats=await asyncio.to_thread(self._compute_ledger_stats, project),
                )
            source_rel, start = next_rel, 0
            text = next(doc.text for doc in pre_call_sources if doc.rel_path == source_rel)
            limit = len(text)
        # Global progress is injected into the prompt only when there are instructions; the size of later files is computed before the source text is released
        later_units = (
            sum(
                count_reading_units(doc.text, _language_of(project))
                for doc in pre_call_sources[source_order.index(source_rel) + 1 :]
            )
            if planning_instructions and gap is None
            else 0
        )
        context_entries = (
            _context_entries(project) if gap is None else _gap_context_entries(project, pre_call_sources, start_ref)
        )
        # afterwards only used_fingerprints (digests) and the text actually used by this batch are needed; explicitly release the source references
        pre_call_sources = []

        window = _Window(
            source_rel=source_rel,
            text=text,
            start=start,
            limit=limit,
            reaches_end=gap is not None or _next_source_rel(source_order, source_rel) is None,
            followed_by_episode=gap is not None,
        )
        drafts, ends = await self._draft_window(
            project,
            window,
            context_entries=context_entries,
            instructions=planning_instructions,
            planned_count=_count_planned_episodes(project),
            later_units=later_units,
            on_more_to_plan=on_more_to_plan,
        )
        language = _language_of(project)
        window_is_final = window.is_final(self.window_chars)

        summaries: list[EpisodePlanSummary] = []
        committed: dict[str, Any] = {"stale": []}
        # The transaction-protected paths of derived files are precomputed from the snapshot outside the lock; episode IDs allocated inside the lock must match them
        next_num = episode_id_high_water(project) + 1
        protected_ids = list(range(next_num, next_num + len(drafts)))

        def _commit(p: dict) -> None:
            # Re-check inside the lock: both the ledger and source files may be changed concurrently during the model call (newly registered old-split leftover episodes,
            # externally changed source); same escape hatch as the pre-check outside the lock, reusing the same error message; a retry would only hit the same comparison again, a reset is needed first
            self._check_source_ranges(p)
            current_sources = discover_sources(self.project_path, p)
            self._check_source_fingerprints(p, sources=current_sources)
            locked_start = (
                self._effective_start(p, current_sources) if gap is None else _gap_start(p, current_sources, gap)
            )
            if locked_start != start_ref:
                raise PlanningConflictError("Ledger progress was changed concurrently during planning; result discarded, run planning again")
            # The fingerprint comparison only covers "recorded" files and is always empty on the backfill path of existing projects; but the cut coordinates and derived
            # files are all based on the used_fingerprints read in this call, so comparing fingerprints directly closes the window exposed on the backfill path:
            # if any source read in this call is changed during the model call, it is likewise caught here
            current_fingerprints = compute_source_fingerprints(current_sources)
            changed = sorted(rel for rel, fp in used_fingerprints.items() if current_fingerprints.get(rel) != fp)
            if changed:
                raise _source_changed_error(changed)
            episodes_list = [e for e in (p.get("episodes") or []) if e is not None]
            # New episodes always get episode IDs after the historical highest number, placed right after the last cut episode (at the end when there are no cut episodes);
            # when planning a gap, they are inserted by source position between the cut episodes on either side of the gap
            if gap is None:
                insert_at = next(
                    (
                        index + 1
                        for index in range(len(episodes_list) - 1, -1, -1)
                        if isinstance(episodes_list[index], Mapping) and is_cut_episode(episodes_list[index])
                    ),
                    len(episodes_list),
                )
            else:
                file_index = next(i for i, doc in enumerate(current_sources) if doc.rel_path == source_rel)
                insert_at = cut_insert_index(
                    episodes_list, cut_episode_placements(p, current_sources), (file_index, start)
                )
            new_entries: list[dict[str, Any]] = []
            new_ids = allocate_episode_ids(p, len(drafts))
            if new_ids != protected_ids:
                raise PlanningConflictError("A concurrent write allocated new episode IDs during planning; result discarded, run planning again")
            prev = start
            for num, draft_ep, rel_end in zip(new_ids, drafts, ends, strict=True):
                abs_end = start + rel_end
                entry = _ledger_entry_from_draft(
                    draft_ep, num=num, source_rel=source_rel, start=prev, end=abs_end, status="planned"
                )
                # A new episode ID already has script/script_plan artifacts on disk (manual leftovers beyond the historical highest number), meaning that ID
                # has actually been consumed; mark it stale to tell the main Agent the downstream artifacts need redoing; the artifacts themselves are not deleted
                if has_downstream_products(self.project_path, num, entry):
                    script_review.mark_ledger_stale(self.project_path, p, entry, num)
                    committed["stale"].append(num)
                new_entries.append(entry)
                segment = text[prev:abs_end]
                first_sentence, last_sentence = edge_sentences(segment)
                summaries.append(
                    EpisodePlanSummary(
                        episode=num,
                        title=draft_ep.title,
                        hook=draft_ep.hook,
                        reading_units=count_reading_units(segment, language),
                        ledger_status=entry["ledger_status"],
                        first_sentence=first_sentence,
                        last_sentence=last_sentence,
                    )
                )
                prev = abs_end
            p["episodes"] = [*episodes_list[:insert_at], *new_entries, *episodes_list[insert_at:]]
            p[SOURCE_FINGERPRINTS_KEY] = current_fingerprints
            text_cache = {source_rel: text}
            self._write_new_episode_files(p, text_cache, new_ids=frozenset(new_ids), archives=archives)
            sync_source_snapshots(self.project_path, p, text_cache)
            committed["cursor"] = {"source_file": source_rel, "offset": start + ends[-1]}
            committed["exhausted"] = (
                window_is_final
                and not text[start + ends[-1] : limit].strip()
                and (gap is not None or _next_source_rel(source_order, source_rel) is None)
            )

        formal_paths = [episode_source_path(self.project_path, num) for num in protected_ids]
        formal_paths.append(self.project_path / "source" / "_remaining.txt")
        archives = EpisodeFileArchives(
            self.project_path,
            protected_ids,
            formal_paths,
            source_files=whole_source_files(project),
        )
        final_project = await self._update_project(_commit, formal_paths=archives.prepare_protected_paths)
        exhausted = bool(committed["exhausted"])
        return PlanResult(
            episodes=summaries,
            cursor=committed["cursor"],
            source_exhausted=exhausted,
            stale_episodes=list(committed["stale"]),
            total_planned=_count_planned_episodes(final_project),
            # Global check material is attached only when the last batch exhausts the source; regular batches only report "N episodes planned so far",
            # so the main Agent's context does not grow batch by batch (the tool layer renders the total_planned line)
            ledger_stats=await asyncio.to_thread(self._compute_ledger_stats, final_project) if exhausted else None,
        )

    async def plan_candidate(
        self,
        candidate_id: str,
        instructions: str | None = None,
        *,
        on_more_to_plan: Callable[[], Awaitable[None]] | None = None,
    ) -> CandidatePlanResult:
        """Generate the next batch of episodes for a replan candidate: take a window from the candidate's end and append the produced episodes to the candidate; the episode ledger is untouched.

        For candidates see :mod:`lib.episode.episode_replan`. Rejected when the candidate is gone (discarded or adopted), was
        appended to concurrently, or the whole source changed after the candidate was generated. Leftover episodes from the
        old split flow in the ledger and recorded source fingerprints do not block candidate generation: in those two cases
        the candidate starts from the beginning of the whole source. ``on_more_to_plan`` means the same as in :meth:`plan`;
        when the candidate covers the end of the whole source, the candidate is marked complete.
        """
        planning_instructions = (instructions or "").strip() or None

        def snapshot() -> tuple[dict, dict[str, Any], list[SourceDoc], dict[str, str]]:
            project = self.pm.load_project(self.project_name)
            candidate = _require_candidate(project, candidate_id)
            sources = discover_sources(self.project_path, project)
            _check_candidate_sources(candidate, sources)
            return project, candidate, sources, compute_source_fingerprints(sources)

        project, candidate, sources, fingerprints = await asyncio.to_thread(snapshot)
        cursor = _candidate_cursor(candidate)
        source_order = [doc.rel_path for doc in sources]
        source_rel, start = cursor
        if source_rel not in source_order:
            raise EpisodePlanningError(f"The whole source has no readable file named: {source_rel}")
        text = sources[source_order.index(source_rel)].text
        while not text[start:].strip():
            next_rel = _next_source_rel(source_order, source_rel)
            if next_rel is None:
                total = await self._commit_candidate(
                    candidate_id, cursor, entries=[], complete=True, fingerprints=fingerprints
                )
                return CandidatePlanResult(episodes=[], source_exhausted=True, total=total)
            source_rel, start = next_rel, 0
            text = sources[source_order.index(source_rel)].text
        language = _language_of(project)
        later_units = (
            sum(count_reading_units(doc.text, language) for doc in sources[source_order.index(source_rel) + 1 :])
            if planning_instructions
            else 0
        )
        before = _candidate_context_before(project, sources, candidate)
        drafted = candidate_episodes(candidate)
        numbered = [
            {"episode": index, "title": entry.get("title"), "hook": entry.get("hook")}
            for index, entry in enumerate([*before, *drafted], start=1)
        ]
        # afterwards only the text actually used by this batch is needed; explicitly release the source references
        sources = []

        window = _Window(
            source_rel=source_rel,
            text=text,
            start=start,
            limit=len(text),
            reaches_end=_next_source_rel(source_order, source_rel) is None,
        )
        drafts, ends = await self._draft_window(
            project,
            window,
            context_entries=numbered[-_CONTEXT_EPISODES_LIMIT:],
            instructions=planning_instructions,
            planned_count=len(numbered),
            later_units=later_units,
            on_more_to_plan=on_more_to_plan,
        )
        entries: list[dict[str, Any]] = []
        summaries: list[CandidateEpisodeSummary] = []
        prev = start
        for draft_ep, rel_end in zip(drafts, ends, strict=True):
            abs_end = start + rel_end
            entries.append(_candidate_entry_from_draft(draft_ep, source_rel=source_rel, start=prev, end=abs_end))
            segment = text[prev:abs_end]
            first_sentence, last_sentence = edge_sentences(segment)
            summaries.append(
                CandidateEpisodeSummary(
                    title=draft_ep.title,
                    hook=draft_ep.hook,
                    reading_units=count_reading_units(segment, language),
                    first_sentence=first_sentence,
                    last_sentence=last_sentence,
                )
            )
            prev = abs_end
        exhausted = window.is_final(self.window_chars) and not text[prev:].strip() and window.reaches_end
        total = await self._commit_candidate(
            candidate_id, cursor, entries=entries, complete=exhausted, fingerprints=fingerprints
        )
        return CandidatePlanResult(episodes=summaries, source_exhausted=exhausted, total=total)

    async def _commit_candidate(
        self,
        candidate_id: str,
        cursor: tuple[str, int],
        *,
        entries: list[dict[str, Any]],
        complete: bool,
        fingerprints: Mapping[str, str],
    ) -> int:
        """Append this batch to the candidate under the project lock; returns the candidate's episode count."""
        committed: dict[str, int] = {}

        def _commit(p: dict) -> None:
            locked = _require_candidate(p, candidate_id)
            if _candidate_cursor(locked) != cursor:
                raise PlanningConflictError("The new episode plan was appended to concurrently during generation; this batch is discarded")
            current = compute_source_fingerprints(discover_sources(self.project_path, p))
            if locked.get("source_fingerprints") != current or current != dict(fingerprints):
                raise _candidate_source_changed_error()
            locked["episodes"] = [*candidate_episodes(locked), *entries]
            locked["complete"] = complete
            committed["total"] = len(locked["episodes"])

        await self._update_project(_commit)
        return committed["total"]

    async def _draft_window(
        self,
        project: Mapping[str, Any],
        window: _Window,
        *,
        context_entries: list[dict[str, Any]],
        instructions: str | None,
        planned_count: int,
        later_units: int,
        on_more_to_plan: Callable[[], Awaitable[None]] | None,
    ) -> tuple[list[NarrationEpisodeDraft], list[int]]:
        """Take the window, request the model and validate; returns this batch's episode drafts and each episode's end offset within the window.

        Raises :class:`NoCutPointError` when no cut point with a complete story arc is found in the window. For when
        ``on_more_to_plan`` is called see :meth:`plan`.
        """
        if self.generator is None:
            raise RuntimeError("TextGenerator is not initialized; use the EpisodePlanner.create() factory method")
        content_mode = "drama" if project.get("content_mode") == "drama" else "narration"
        max_episodes = episodes_per_batch(self.generator.planning_output_budget, content_mode)
        window_end = window.end(self.window_chars)
        window_text = window.text[window.start : window_end]
        window_is_final = window_end >= window.limit
        window_reaches_end = window_is_final and window.reaches_end
        if on_more_to_plan is not None and not window_reaches_end:
            await on_more_to_plan()
        draft_model: type[NarrationPlanDraft | DramaPlanDraft] = (
            DramaPlanDraft if content_mode == "drama" else NarrationPlanDraft
        )
        language = _language_of(project)
        # Global progress is computed only when there are instructions and injected into the prompt only when there are instructions:
        # the prompt on the no-instructions path must stay verbatim unchanged: batched planning requires the no-instructions path to behave reproducibly within the same batch,
        # and injecting global progress would rewrite the prompt, so it is computed and injected only when there are instructions.
        progress: _PlanningProgress | None = None
        if instructions:
            progress = _PlanningProgress(
                planned_count=planned_count,
                remaining_units=count_reading_units(window.text[window.start : window.limit], language) + later_units,
                window_units=count_reading_units(window_text, language),
            )

        source_kind = whole_source_file_kind(project, window.source_rel) or DEFAULT_SOURCE_KIND

        def _prompt(max_episodes: int, failure: list[str] | None) -> str:
            return _build_planning_prompt(
                project=project,
                source_kind=source_kind,
                window=window_text,
                window_is_final=window_is_final,
                followed_by_episode=window.followed_by_episode and window_is_final,
                max_episodes=max_episodes,
                content_mode=content_mode,
                context_entries=context_entries,
                instructions=instructions,
                progress=progress,
                failure=failure,
            )

        drafts, ends = await self._request_validated_drafts(
            draft_model,
            _prompt,
            window_text,
            snap_whitespace_tail=window_is_final,
            max_episodes=max_episodes,
        )
        if not drafts:
            raise NoCutPointError(source_file=window.source_rel, offset=window.start)
        if on_more_to_plan is not None and window_reaches_end and window_text[ends[-1] :].strip():
            await on_more_to_plan()
        return drafts, ends

    async def _request_validated_drafts(
        self,
        draft_model: type[NarrationPlanDraft | DramaPlanDraft],
        prompt_builder: Callable[[int, list[str] | None], str],
        window: str,
        *,
        snap_whitespace_tail: bool,
        max_episodes: int,
    ) -> tuple[list[NarrationEpisodeDraft], list[int]]:
        """LLM 调用 + schema/机械校验循环；重试 prompt 附上一轮失败原因。模型返回空列表时原样返回。

        同一窗口首次截断时可将目标集数折半一次，仍受本窗口尝试次数限制。

        后端结构化输出降级链耗尽的 :class:`StructuredOutputExhaustedError` 同样短路本循环，
        转为 :class:`EpisodePlanningError`，让 Agent 拿到「供应商结构化输出能力不足」的可读
        话术而非后端内部异常原文。
        """
        if self.generator is None:
            raise RuntimeError("TextGenerator is not initialized; use the EpisodePlanner.create() factory method")
        failure: list[str] | None = None
        halved = False
        for attempt in range(1, self.max_attempts + 1):
            try:
                result = await self.generator.generate(
                    TextGenerationRequest(
                        prompt=prompt_builder(max_episodes, failure),
                        response_schema=draft_model,
                    ),
                    project_name=self.project_name,
                )
            except TextOutputTruncatedError as exc:
                if halved or max_episodes == 1 or attempt == self.max_attempts:
                    raise PlanningOutputTruncatedError(exc) from exc
                max_episodes //= 2
                halved = True
                failure = None
                continue
            except StructuredOutputExhaustedError as exc:
                # The backend's degradation chain has already gone through every tier and the retries within each tier; retrying again at this layer would just repeat the same failing path.
                raise EpisodePlanningError(str(exc)) from exc
            try:
                draft = self._parse_draft(result.text, draft_model)
                drafts: list[NarrationEpisodeDraft] = list(draft.episodes)
                if not drafts:
                    return [], []
                if len(drafts) > max_episodes:
                    logger.warning(
                        "planning output of %d episodes exceeds the per-batch limit %d, keeping the first %d (the rest go to the next batch)",
                        len(drafts),
                        max_episodes,
                        max_episodes,
                    )
                    drafts = drafts[:max_episodes]
                ends = _resolve_boundaries(window, drafts, snap_whitespace_tail=snap_whitespace_tail)
                return drafts, ends
            except _DraftRejected as exc:
                failure = exc.reasons
                logger.warning("episode planning attempt %d/%d failed validation", attempt, self.max_attempts)
        raise EpisodePlanningError(
            f"Episode planning failed validation {self.max_attempts} times in a row; "
            f"last reasons: {'; '.join(failure or [])}"
        )

    @staticmethod
    def _parse_draft(
        response_text: str, draft_model: type[NarrationPlanDraft | DramaPlanDraft]
    ) -> NarrationPlanDraft | DramaPlanDraft:
        text = strip_json_code_fences(response_text)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            logger.warning("episode planning JSON invalid field=<root> response_chars=%d", len(response_text))
            raise _DraftRejected([f"输出不是合法 JSON：{exc}"]) from exc
        try:
            return draft_model.model_validate(data)
        except ValidationError as exc:
            issues = summarize_validation_error(exc, model=draft_model)
            logger.warning("episode planning schema validation failed fields=%s response_chars=%d", issues, len(response_text))
            raise _DraftRejected([f"输出不符合 schema：{issues}"]) from exc

    @staticmethod
    def _effective_start(project: Mapping[str, Any], sources: list[SourceDoc]) -> tuple[str, int]:
        """Start of the next planning batch: derived from the ledger, see :func:`lib.episode.episode_sources.planning_start`."""
        start = planning_start(project, sources)
        if start is None:
            raise EpisodePlanningError("The whole source has no files yet; upload the novel text first")
        return start

    @staticmethod
    def _span_files(order: list[str], span: SourceSpan) -> list[str]:
        """Files the source range passes through, in whole-source order; when the start or end file is not in the manifest, only the start and end files are given."""
        if span.source_file in order and span.end_file in order:
            return order[order.index(span.source_file) : order.index(span.end_file) + 1]
        return list(dict.fromkeys((span.source_file, span.end_file)))

    def _load_normalized_source(self, rel: str) -> str:
        try:
            path = safe_join(self.project_path, rel, allow_base=True)
        except PathTraversalError as exc:
            raise EpisodePlanningError(f"Source file path escapes the project directory: {rel}") from exc
        if not path.is_file():
            raise EpisodePlanningError(f"Source file does not exist: {rel}")
        try:
            return normalize_source_text(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            raise EpisodePlanningError(f"Failed to read source file: {rel}: {exc}") from exc

    def _check_source_fingerprints(self, project: Mapping[str, Any], *, sources: list[SourceDoc] | None = None) -> None:
        """Compare the source fingerprints recorded in the ledger with the current source; reject planning on any mismatch (including a recorded file that has disappeared).

        No comparison when an existing project has no records / a new source file is not yet recorded (the first plan only
        backfills, no error). ``sources`` is passed in by the caller to reuse an already-read source snapshot; when omitted
        it is read once now.
        """
        docs = sources if sources is not None else discover_sources(self.project_path, project)
        mismatched = mismatched_source_fingerprints(project.get(SOURCE_FINGERPRINTS_KEY), docs)
        if mismatched:
            raise _source_changed_error(mismatched)

    @staticmethod
    def _check_source_ranges(project: Mapping[str, Any]) -> None:
        """Reject planning when the ledger has cut episodes without a position record (left over from the old split flow; point to a full reset).

        A cut episode without ``source_range`` can neither rebuild its derived file nor prove which source range it covers;
        continued planning would only overlap or miss it. The consumption chain (script / media / status / export) is not
        affected; episodes with their own source and episodes without source do not occupy the whole source and are not
        included here.
        """
        missing = legacy_cut_episode_ids(project)
        if missing:
            raise _missing_source_range_error(missing)

    async def _backfill_source_fingerprints_if_missing(
        self,
        project: Mapping[str, Any],
        *,
        used_fingerprints: dict[str, str],
    ) -> dict:
        """Backfill fingerprints for existing projects on the ``source_exhausted`` early-return path: that path does not go through ``plan()``'s
        commit closure; skipping it would defeat "the first plan backfills fingerprints" for existing projects whose source is fully planned,
        and later same-length edits of the old text would all pass because there is no baseline to compare against. Projects that already
        have fingerprints are returned as is, without recomputing.

        ``used_fingerprints`` is the source digest baseline read outside the lock in this plan() call (entry snapshot + source
        files newly discovered mid-loop): the re-check inside the lock uses the same escape hatch as the regular commit path;
        if the source was changed after plan() saved the snapshot and before this closure reads it, registering the changed
        content directly as the baseline would leave this change permanently without anything to compare against, so it must
        be rejected first.
        """
        if project.get(SOURCE_FINGERPRINTS_KEY) is not None:
            return dict(project)

        def _commit(p: dict) -> None:
            current_sources = discover_sources(self.project_path, p)
            self._check_source_fingerprints(p, sources=current_sources)
            current_fingerprints = compute_source_fingerprints(current_sources)
            changed = sorted(rel for rel, fp in used_fingerprints.items() if current_fingerprints.get(rel) != fp)
            if changed:
                raise _source_changed_error(changed)
            p[SOURCE_FINGERPRINTS_KEY] = current_fingerprints

        return await self._update_project(_commit)

    async def _update_project(
        self,
        mutate: Callable[[dict], None],
        *,
        formal_paths: tuple[Path, ...] | Callable[[], list[Path]] = (),
    ) -> dict:
        return await run_sync_transaction(
            self.pm.update_project,
            self.project_name,
            mutate,
            formal_paths=formal_paths,
        )

    def _write_new_episode_files(
        self,
        project: Mapping[str, Any],
        text_cache: dict[str, str],
        *,
        new_ids: frozenset[int],
        archives: EpisodeFileArchives,
    ) -> None:
        """Write the derived episode files of the episodes newly planned this time; other episodes' files are untouched.

        A same-named file already present for a new episode ID is not in the ledger and is not the source of any episode; it
        is renamed as a backup first, then the new episode's derived file is written. The remainder file
        ``_remaining.txt`` is not source and does not record planning progress; it is cleaned up as well.

        Two-phase execution: first validate and build the write plan, and only write to disk once everything passes; an
        invalid source range or unreadable source raises during validation and aborts the commit (the ledger write is
        rolled back with it, and episode files are untouched).
        """
        source_dir = self.project_path / "source"
        # Refuse to write when source/ is a symlink: derived files would land in the link target (possibly outside the project)
        if source_dir.is_symlink():
            raise EpisodePlanningError("source/ must not be a symlink; refusing to derive episode files")
        writes: list[tuple[Path, str]] = []
        order = whole_source_files(project)
        for entry in project.get("episodes") or []:
            if not isinstance(entry, dict):
                continue
            num = parse_episode_num(entry.get("episode"))
            if num is None or num not in new_ids:
                continue
            span = parse_source_range(entry)
            if span is None:
                raise EpisodePlanningError(f"Episode (id={num}) has an invalid source range record; episode file not written, commit aborted")
            for rel in self._span_files(order, span):
                if rel not in text_cache:
                    try:
                        text_cache[rel] = self._load_normalized_source(rel)
                    except EpisodePlanningError as exc:
                        raise EpisodePlanningError(f"Writing the episode file of episode (id={num}) failed, commit aborted: {exc}") from exc
            # Python slicing silently tolerates negative/out-of-range values; dirty coordinates would write content that does not match the ledger, so they must be caught explicitly
            content = span_text(text_cache, order, span)
            if content is None:
                raise EpisodePlanningError(
                    f"Episode (id={num}) source range is out of bounds ({span.source_file} start={span.start}, "
                    f"{span.end_file} end={span.end}); cannot write its episode file, commit aborted"
                )
            writes.append((episode_source_path(self.project_path, num), content))
        source_dir.mkdir(exist_ok=True)
        archives.apply()
        for episode_path, content in writes:
            # The bytes of the derived file equal the ledger slice text: no platform newline translation, so recomputing the Manifest basis by bytes stays stable.
            episode_path.write_text(content, encoding="utf-8", newline="\n")
        remaining = source_dir / "_remaining.txt"
        if remaining.is_file():
            try:
                # derived file of unsplit source; can be regenerated from the episode ledger
                remaining.unlink()  # hard-delete: derived -- 未切分原文的派生文件，可由分集账本重新生成
            except OSError as exc:
                logger.warning("failed to clean up the remaining-text file (does not block the commit): %s: %s", remaining, exc)

    def _compute_ledger_stats(self, project: Mapping[str, Any]) -> LedgerStats:
        """Compute the global size distribution from the ledger: cumulative episode count, 5 smallest episodes, median size (for deviation checks).

        Sizes are counted by reading the source sliced by source_range. Entries without a position record or whose source
        fails to read are skipped, without blocking the overall statistics (the check material itself is best-effort, not
        a pre-commit validation).
        """
        language = _language_of(project)
        text_cache: dict[str, str] = {}
        order = whole_source_files(project)
        units_by_episode: dict[int, int] = {}
        for entry in project.get("episodes") or []:
            if not isinstance(entry, dict):
                continue
            num = parse_episode_num(entry.get("episode"))
            if num is None:
                continue
            span = parse_source_range(entry)
            if span is None:
                continue
            try:
                for rel in self._span_files(order, span):
                    if rel not in text_cache:
                        text_cache[rel] = self._load_normalized_source(rel)
            except EpisodePlanningError:
                continue
            text = span_text(text_cache, order, span)
            if text is None:
                continue
            units_by_episode[num] = count_reading_units(text, language)

        ordered = sorted(units_by_episode.items(), key=lambda pair: (pair[1], pair[0]))
        values = sorted(units_by_episode.values())
        return LedgerStats(
            total_episodes=_count_planned_episodes(project),
            smallest=ordered[:5],
            median_units=round(statistics.median(values)) if values else None,
            target_volume=resolve_episode_target_volume(project, language=language),
        )


def _next_source_rel(source_order: list[str], rel: str) -> str | None:
    """The next file after ``rel`` in the whole-source manifest; returns None when ``rel`` is not in the manifest or is already the last one."""
    try:
        index = source_order.index(rel)
    except ValueError:
        return None
    return source_order[index + 1] if index + 1 < len(source_order) else None


def _gap_start(project: Mapping[str, Any], sources: list[SourceDoc], gap: tuple[str, int]) -> tuple[str, int]:
    """Start of the unsplit stretch that ends at ``gap``; rejected when it is no longer unsplit source."""
    rel, end = gap
    index = next((i for i, doc in enumerate(sources) if doc.rel_path == rel), None)
    if index is None:
        raise EpisodePlanningError(f"The whole source has no readable file named: {rel}")
    if not 0 < end <= len(sources[index].text):
        raise EpisodePlanningError(f"End of unsplit source out of range: {rel} length {len(sources[index].text)}, end {end}")
    found = unsplit_range_ending_at(cut_episode_placements(project, sources), file_index=index, end=end)
    if found is None:
        raise EpisodePlanningError("This source text is already cut into episodes and no longer unsplit; refresh and try again")
    return rel, found[0]


def _gap_context_entries(
    project: Mapping[str, Any], sources: list[SourceDoc], start_ref: tuple[str, int]
) -> list[dict[str, Any]]:
    """Continuation context when planning a gap: the last few cut episodes before the gap by source position."""
    placements = cut_episode_placements(project, sources)
    index = next(i for i, doc in enumerate(sources) if doc.rel_path == start_ref[0])
    before = sorted((p for p in placements.values() if p.position < (index, start_ref[1])), key=lambda p: p.position)
    by_id = {
        parse_episode_num(entry.get("episode")): entry
        for entry in project.get("episodes") or []
        if isinstance(entry, dict)
    }
    return [by_id[p.episode] for p in before[-_CONTEXT_EPISODES_LIMIT:] if p.episode in by_id]


def _candidate_source_changed_error() -> EpisodePlanningError:
    return EpisodePlanningError("The whole source changed after the new episode plan was generated; the plan is stale, discard it and replan")


def _require_candidate(project: Mapping[str, Any], candidate_id: str) -> dict[str, Any]:
    candidate = replan_candidate(project)
    if candidate is None or candidate.get("id") != candidate_id:
        raise PlanningConflictError("This new episode plan was already adopted or discarded; this batch is discarded")
    return candidate


def _candidate_cursor(candidate: Mapping[str, Any]) -> tuple[str, int]:
    try:
        return candidate_cursor(candidate)
    except ReplanError as exc:
        raise EpisodePlanningError(str(exc)) from exc


def _check_candidate_sources(candidate: Mapping[str, Any], sources: list[SourceDoc]) -> None:
    if candidate.get("source_fingerprints") != compute_source_fingerprints(sources):
        raise _candidate_source_changed_error()


def _candidate_context_before(
    project: Mapping[str, Any], sources: list[SourceDoc], candidate: Mapping[str, Any]
) -> list[Mapping[str, Any]]:
    """Cut episodes before the candidate's start, by source position; empty when replanning from the start of the whole source."""
    if candidate.get("from_beginning"):
        return []
    try:
        source_file, offset = candidate_start(candidate)
    except ReplanError as exc:
        raise EpisodePlanningError(str(exc)) from exc
    index = next((i for i, doc in enumerate(sources) if doc.rel_path == source_file), None)
    if index is None:
        return []
    placements = cut_episode_placements(project, sources)
    before = sorted((p for p in placements.values() if p.position < (index, offset)), key=lambda p: p.position)
    by_id = {
        parse_episode_num(entry.get("episode")): entry
        for entry in project.get("episodes") or []
        if isinstance(entry, dict)
    }
    return [by_id[p.episode] for p in before if p.episode in by_id]


def _count_planned_episodes(project: Mapping[str, Any]) -> int:
    """Number of cut episodes computed from the ledger (all ledger_status values), for the global progress hint; episodes from other sources are not counted."""
    return sum(
        1
        for entry in (project.get("episodes") or [])
        if isinstance(entry, dict) and parse_episode_num(entry.get("episode")) is not None and is_cut_episode(entry)
    )


def _context_entries(project: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Title + hook of the last few planned episodes, as context for continuation coherence.

    Only cut episodes with a position record are taken: episodes from other sources and old-split leftover episodes
    without source_range were not planned by this mechanism, their titles/hooks do not necessarily follow the same
    episode rules, and they are not used as the continuation reference.
    """
    anchored = [
        entry
        for entry in project.get("episodes") or []
        if isinstance(entry, dict)
        and parse_episode_num(entry.get("episode")) is not None
        and is_cut_episode(entry)
        and isinstance(entry.get("source_range"), Mapping)
    ]
    return anchored[-_CONTEXT_EPISODES_LIMIT:]


def _build_planning_prompt(
    *,
    project: Mapping[str, Any],
    source_kind: str,
    window: str,
    window_is_final: bool,
    max_episodes: int | None,
    followed_by_episode: bool = False,
    content_mode: str,
    context_entries: list[dict[str, Any]],
    instructions: str | None,
    failure: list[str] | None,
    progress: _PlanningProgress | None = None,
) -> str:
    """Planning prompt. Only for the text model; no i18n.

    When ``instructions`` is empty, no instructions section is injected and the prompt is verbatim identical to the
    no-instructions case. When ``progress`` is not None, a "global progress" section is injected (callers only pass it
    when instructions are non-empty).
    """
    overview = project.get("overview")
    if not isinstance(overview, Mapping):
        overview = {}
    language = _language_of(project)
    target_volume = resolve_episode_target_volume(project, language=language)
    return builtin_templates.render(
        "text/episode_plan",
        content_mode=content_mode,
        source_kind=source_kind,
        synopsis=overview.get("synopsis") or None,
        genre=overview.get("genre") or None,
        unit_noun=reading_unit_noun(language),
        target_volume=None
        if target_volume is None
        else {
            "units": target_volume.units,
            "seconds": target_volume.seconds,
            "units_per_second": None
            if target_volume.units_per_second is None
            else f"{target_volume.units_per_second:g}",
        },
        max_episodes=max_episodes,
        context_entries=[
            {"episode": entry.get("episode"), "title": entry.get("title") or None, "hook": entry.get("hook") or ""}
            for entry in context_entries
        ],
        instructions=instructions or None,
        progress=None if progress is None else asdict(progress),
        window_is_final=window_is_final,
        followed_by_episode=followed_by_episode,
        failure=failure or None,
        window=window,
    )
