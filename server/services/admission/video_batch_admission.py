"""Project-state adapter for the all-or-nothing batch video admission.

Web and Agent batch entries share this seam. It resolves the current
request-projection, quote and queue state for every target of one request, then
folds the per-unit verdicts with :mod:`lib.generation.batch_admission`. Durable request
facts stay in ``lib.script.reference_video``; this module only adapts server state onto
them and never submits a task.

Both entries evaluate the same request options once — any confirmed request tiers —
so the two cannot reach different conclusions about the same project.
"""

from __future__ import annotations

import asyncio
import functools
import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from lib.artifacts.artifact_activation import (
    ArtifactCurrencyResolver,
    active_artifact_currency_resolver,
    resolve_usable_storyboard_video_inputs,
)
from lib.artifacts.artifact_manifest import ArtifactKey
from lib.artifacts.generation_input import PROMPT_PENDING_CODE
from lib.config.resolver import ConfigResolver, video_bucket_for_generation_mode
from lib.db import async_session_factory
from lib.db.base import DEFAULT_USER_ID
from lib.generation.batch_admission import (
    BatchAdmission,
    UnitAdmissionTicket,
    refused_ticket,
)
from lib.generation.generation_queue import GenerationQueue
from lib.generation.generation_queue_client import TaskSpec, get_active_tasks_for_resources
from lib.generation.generation_result import (
    GenerationAction,
    GenerationCandidate,
    GenerationProblem,
    GenerationProblemCode,
    GenerationSelection,
    GenerationSelectionMode,
    GenerationTargetState,
    artifact_state_problem,
    observe_artifact_status,
    select_observed_targets,
)
from lib.generation.video_request_facts import (
    VideoRequestCostFacts,
    VideoRequestFacts,
    VideoRequestFactsError,
    VideoRequestFactsFailure,
    end_frame_duration_failure,
)
from lib.prompts.prompt_utils import (
    is_structured_video_prompt,
    render_storyboard_video_prompt,
)
from lib.references.reference_admission import admit_storyboard_item
from lib.references.reference_catalog import build_reference_catalog
from lib.script.reference_video.artifact_selection import CurrentReferenceAssets
from lib.script.reference_video.provider_asset_links import configured_asset_link_check
from lib.script.reference_video.request_projection import (
    MemoizedReferenceAssets,
    ProjectionProblem,
    ReferenceExpansionCache,
    ReferenceRequestOptions,
    ReferenceUnitRequestProjection,
    configured_reference_request_facts,
    project_reference_unit_request,
    resolve_reference_assets,
)
from lib.script.script_models import PENDING_AUTHORING_FIELD, get_generated_assets
from lib.script.storyboard_sequence import StoryboardImageUnavailable
from lib.speech.speech_composition import SpeechAdmission, SpeechAdmissionError, require_script_unit_admitted
from lib.video_runtime.resolution import read_video_facts_pair, read_video_request_facts
from server.services.admission.cost_estimation import quote_video_request
from server.services.admission.reference_admission import reference_admission_problems
from server.services.tasks.video_caps import (
    AudioSwitchConflict,
    assert_audio_switch_supported,
    resolve_project_is_silent,
)


def video_target_states(
    units: Sequence[Any],
    id_field: str,
    *,
    episode: int,
    resolver: ArtifactCurrencyResolver,
) -> dict[str, GenerationTargetState]:
    """Observe each unit's video artifact standing once, for the whole request.

    Every video entry reports the artifact axis from this one observation, so a
    task result and the artifact's current/stale standing never come from two
    different reads.
    """

    states: dict[str, GenerationTargetState] = {}
    for unit in units:
        if not isinstance(unit, dict):
            continue
        unit_id = str(storyboard_item_id(unit, id_field) or "")
        if not unit_id or unit_id in states:
            continue
        artifact_path = get_generated_assets(unit).get("video_clip")
        key = ArtifactKey.episode_video(episode, unit_id)
        status, blocker = observe_artifact_status(resolver=resolver, key=key, artifact_path=artifact_path)
        states[unit_id] = GenerationTargetState(
            candidate=GenerationCandidate(
                unit_id=unit_id,
                artifact_key=key,
                artifact_path=artifact_path if isinstance(artifact_path, str) else None,
            ),
            status=status,
            blocker=blocker,
        )
    return states


def artifact_state_tickets(states: Sequence[GenerationTargetState]) -> list[UnitAdmissionTicket]:
    """Fold targets whose artifact state is unreadable into admission tickets so they take part in the same
    all-or-nothing decision.

    This state can neither be judged reusable nor treated as missing to be regenerated. If it were only recorded in
    the result contract and not brought into admission, the healthy targets of the same batch would still enqueue
    and bill -- exactly the partial batch this gate is meant to prevent.
    """

    return [UnitAdmissionTicket(unit_id=state.unit_id, problems=(artifact_state_problem(state),)) for state in states]


def storyboard_item_id(item: dict[str, Any], id_field: str) -> object:
    """The id an entry reports for itself, taken in the fallback order shared by all entry points.

    Only fall back to the alias when the canonical field is missing or an empty string: falling back also when the
    canonical field holds a non-string like ``0`` / ``[]`` would let the alias sneak it past screening; the entry
    would be enqueued and billed under the alias, while execution locates only by the canonical field, and nobody
    could produce it.
    """

    canonical = item.get(id_field)
    if canonical is None or (isinstance(canonical, str) and not canonical.strip()):
        return item.get("scene_id") or item.get("segment_id")
    return canonical


def diagnostic_unit_id(base: str, taken: Collection[str]) -> str:
    """Entries that cannot become targets are named by position, and the name is guaranteed not to equal any valid id
    in the script.

    The result contract records each unit_id once: if a diagnostic name collided with a real id, two different
    entries would be treated as one and the second write would fail loud, giving the user a generic error instead of
    per-target verdicts.
    """

    unit_id = base
    while unit_id in taken:
        unit_id += "*"
    return unit_id


def screen_script_entries(
    entries: object,
    *,
    requested_ids: Collection[str] | None,
) -> tuple[list[dict[str, Any]], list[UnitAdmissionTicket]]:
    """Split video_units into "usable as targets" and "cannot become targets", naming the latter by position.

    Non-object entries, unit_id that is not a string, empty unit_id, and the same unit_id appearing more than once
    all make every later id-indexed step fail: when an entry is silently filtered out, the healthy units of the same
    batch enqueue and bill alone; when it hits a set lookup, the per-target refusal contract collapses into a
    generic error. Numeric, boolean and object ids can also slip through ``str()`` into the queue and only fail at
    execution when comparing by the original value cannot find the unit, by which time sibling entries may already
    be running and billed.

    Generate-missing treats the whole script as the target set, so every dirty entry anywhere in the script takes
    part in the decision; for named generation the target set is given by the caller, and only dirt on the named ids
    (copies of the same id) takes part, otherwise dirty data elsewhere would veto a precisely named redo.

    When the container itself is not an array it is also named here: iterating it would turn the request into a 500,
    and a falsy value (such as ``false``) would be reported as an empty batch that passed. Names use the bracketed
    position notation, which does not share a namespace with valid ids.
    """

    if not isinstance(entries, list):
        return [], [
            refused_ticket(
                "video_units",
                code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                detail=f"video_units must be an array, got {type(entries).__name__}",
                action=GenerationAction.FIX_INPUT,
            )
        ]

    clean: list[dict[str, Any]] = []
    tickets: list[UnitAdmissionTicket] = []
    seen: set[str] = set()
    taken = {
        entry["unit_id"].strip()
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("unit_id"), str)
    }
    named = set(requested_ids) if requested_ids is not None else None
    if named is not None:
        # Named IDs also occupy the naming space: when the caller names something not in the script, upstream also
        # records a "does not exist" entry for it, and a diagnostic name equal to it would merge the two into one.
        taken |= named
    for index, entry in enumerate(entries):
        detail: str | None = None
        unit_id = ""
        if not isinstance(entry, dict):
            detail = f"This entry is not an object, got {type(entry).__name__}"
        else:
            raw_id = entry.get("unit_id")
            if raw_id is not None and not isinstance(raw_id, str):
                detail = f"This unit's ID is not a string, got {type(raw_id).__name__}"
            else:
                unit_id = (raw_id or "").strip()
                if not unit_id:
                    detail = "This unit has no usable unit_id"
        if detail is not None:
            if named is None:
                tickets.append(
                    refused_ticket(
                        diagnostic_unit_id(f"video_units[{index}]", taken),
                        code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                        detail=detail,
                        action=GenerationAction.FIX_INPUT,
                    )
                )
            continue
        entry_dict = cast("dict[str, Any]", entry)
        if named is not None and unit_id not in named:
            clean.append(entry_dict)
            continue
        if unit_id in seen:
            tickets.append(
                refused_ticket(
                    diagnostic_unit_id(f"{unit_id}#{index}", taken),
                    code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                    detail=f"unit {unit_id} appears more than once in the script",
                    action=GenerationAction.FIX_INPUT,
                )
            )
            continue
        seen.add(unit_id)
        clean.append(entry_dict)
    return clean, tickets


def storyboard_item_aliases(item: dict[str, Any], id_field: str) -> set[str]:
    """All spellings that can address this entry when naming.

    Each entry point accepts both the canonical ``id_field`` and the ``scene_id`` alias, which can differ in the
    script; naming by either must point to the same entry, otherwise the same name would point to different entries
    at different entry points.
    """

    # Filter by type before building the set: list / dict aliases in a dirty script are unhashable, building the set
    # directly would raise TypeError, and the per-target refusal contract would collapse into a generic error.
    aliases = (item.get(id_field), item.get("scene_id"))
    return {alias.strip() for alias in aliases if isinstance(alias, str) and alias.strip()}


def screen_storyboard_items(
    items: Sequence[Any],
    id_field: str,
    *,
    requested_ids: Collection[str] | None,
) -> tuple[list[dict[str, Any]], list[UnitAdmissionTicket]]:
    """Split script entries into "usable as targets" and "cannot become targets", naming the latter by position.

    Non-object entries, id that is not a string, empty id, and the same id appearing more than once all make every
    later id-indexed step fail: when an entry is silently filtered out, the healthy targets of the same batch
    enqueue and bill alone; when it hits a set lookup, the per-target refusal contract collapses into a generic
    error. Numeric and boolean ids that slip through ``str()`` into the queue likewise cannot find the target at
    execution when comparing by the original value. Every entry point passes through this screen before reading ids,
    so all these failures become a named admission ticket.

    Generate-missing treats the whole script as the target set, so every dirty entry anywhere in the script takes
    part in the decision; for named generation the target set is given by the caller, and only dirt on the named ids
    (copies of the same id) takes part, otherwise dirty data elsewhere would veto a precisely named redo.

    Names use the bracketed position notation, which does not share a namespace with valid ids: a name collision
    would make the result contract treat two different entries as one, the second write would fail loud, and the
    user would again get a generic error.
    """

    clean: list[dict[str, Any]] = []
    tickets: list[UnitAdmissionTicket] = []
    seen: set[str] = set()
    addressable: list[tuple[dict[str, Any], str]] = []
    taken = {
        str(storyboard_item_id(item, id_field)).strip()
        for item in items
        if isinstance(item, dict) and isinstance(storyboard_item_id(item, id_field), str)
    }
    named = set(requested_ids) if requested_ids is not None else None
    if named is not None:
        # Named IDs also occupy the naming space: when something not in the script is named, upstream also records a
        # "does not exist" entry, and a diagnostic name equal to it would merge the two into one.
        taken |= named
    refused_names: set[str] = set()
    for index, item in enumerate(items):
        detail: str | None = None
        item_id = ""
        if not isinstance(item, dict):
            detail = "This entry is not an object"
        else:
            raw_id = storyboard_item_id(item, id_field)
            if raw_id is not None and not isinstance(raw_id, str):
                detail = "This entry's ID is not a string"
            else:
                item_id = (raw_id or "").strip()
                if not item_id:
                    detail = "This entry has no usable ID"
        if detail is not None:
            if named is None:
                tickets.append(
                    refused_ticket(
                        diagnostic_unit_id(f"items[{index}]", taken),
                        code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                        detail=detail,
                        action=GenerationAction.FIX_INPUT,
                    )
                )
            elif isinstance(item, dict):
                # The name points exactly at this dirty entry: give the verdict under the named spelling, otherwise
                # the caller only gets "does not exist" while the script clearly has an entry by that name.
                for name in sorted(storyboard_item_aliases(item, id_field) & named):
                    if name in refused_names:
                        continue
                    refused_names.add(name)
                    tickets.append(
                        refused_ticket(
                            name,
                            code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                            detail=detail,
                            action=GenerationAction.FIX_INPUT,
                        )
                    )
            continue
        if named is not None:
            addressable.append((item, item_id))
            continue
        if item_id in seen:
            tickets.append(
                refused_ticket(
                    diagnostic_unit_id(f"{item_id}#{index}", taken),
                    code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                    detail=f"ID {item_id} appears more than once in the script",
                    action=GenerationAction.FIX_INPUT,
                )
            )
            continue
        seen.add(item_id)
        clean.append(item)
    if named is None:
        return clean, tickets

    # Naming may use the canonical ID or the ``scene_id`` alias, which can differ in the script; execution locates the
    # target by canonical ID. So when counting how many entries a name points to, count "entries it addresses
    # directly" together with "siblings sharing their canonical ID": counting only by name misses entries with a
    # different alias but the same canonical ID, and each entry point, picking the first or last match by its own
    # lookup, would act on different entries for the same naming.
    by_canonical: dict[str, list[dict[str, Any]]] = {}
    for item, item_id in addressable:
        by_canonical.setdefault(item_id, []).append(item)
    ambiguous: set[int] = set()
    for name in sorted(named - refused_names):
        owners = {id(item) for item, _ in addressable if name in storyboard_item_aliases(item, id_field)}
        targets = {
            id(sibling) for item, item_id in addressable if id(item) in owners for sibling in by_canonical[item_id]
        }
        if len(targets) <= 1:
            continue
        ambiguous |= targets
        tickets.append(
            refused_ticket(
                name,
                code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                detail=f"ID {name} points to more than one entry in the script",
                action=GenerationAction.FIX_INPUT,
            )
        )
    clean.extend(item for item, _ in addressable if id(item) not in ambiguous)
    return clean, tickets


def resolve_reference_batch_targets(
    *,
    units: Sequence[Any],
    requested_ids: Sequence[str] | None,
    project: dict[str, Any],
    project_path: Path,
    episode: int,
    resolver: ArtifactCurrencyResolver | None = None,
) -> tuple[list[dict[str, Any]], GenerationSelection, dict[str, GenerationTargetState]]:
    """Resolve one request's stable target set before anything is evaluated.

    ``requested_ids`` of ``None`` means missing-only: a unit whose paid video is
    still usable — current *or* stale — stays out of the request, because a stale
    artifact is the user's to replace by naming it, not the batch's to silently
    re-bill. Named ids are taken as given and always regenerate.
    """

    if resolver is None:
        resolver = active_artifact_currency_resolver(project_path, project)
    states = video_target_states(units, "unit_id", episode=episode, resolver=resolver)
    selection = select_observed_targets(states.values(), requested_ids)
    target_ids = set(selection.target_ids)
    targets = [unit for unit in units if isinstance(unit, dict) and str(unit.get("unit_id") or "") in target_ids]
    return targets, selection, states


class PromptPendingAuthoringError(ValueError):
    """The entry is still marked as pending authoring; no video generation request can be built from it."""

    def __init__(self, unit_id: str) -> None:
        self.unit_id = unit_id
        super().__init__(f"The prompt of unit {unit_id} is pending authoring; write the prompt before generating")


def is_pending_authoring(item: object) -> bool:
    """Whether the entry is explicitly marked as pending authoring (missing or false counts as not pending, for older entries)."""

    return isinstance(item, Mapping) and item.get(PENDING_AUTHORING_FIELD) is True


def prompt_pending_problem(unit_id: str) -> GenerationProblem:
    """The shared blocking problem for an entry still pending authoring."""

    return GenerationProblem(
        code=PROMPT_PENDING_CODE,
        detail=f"The prompt of unit {unit_id} is pending authoring; write the prompt before generating",
        action=GenerationAction.FIX_INPUT,
        params={"segment_id": unit_id},
    )


def prompt_pending_ticket(unit_id: str) -> UnitAdmissionTicket:
    """The admission rejection ticket for an entry still pending authoring."""

    return UnitAdmissionTicket(unit_id=unit_id, problems=(prompt_pending_problem(unit_id),))


def reference_unit_task_spec(unit: object, script_file: str) -> TaskSpec:
    """TaskSpec construction for a single unit, so whole-batch admission, batch enqueue and duration precheck share the
    same structural validation (see ADR-0001) -- ``TaskSpec.from_request`` is the single source of truth for "can it
    be enqueued", and the several checks must not each keep their own copy and diverge (e.g. precheck allowing an
    empty-prompt unit that enqueue would reject).
    """

    # Normalize with .get: bad data missing unit_id (the Agent can write script JSON raw) is rejected by from_request
    # as an empty resource_id, instead of raising KeyError here and aborting the whole batch.
    if not isinstance(unit, dict):
        raise ValueError("unit must be an object")
    unit_id = str(unit.get("unit_id") or "")
    if is_pending_authoring(unit):
        raise PromptPendingAuthoringError(unit_id)
    if unit.get("needs_replan") is True:
        require_script_unit_admitted("video_units", unit)
    text = unit.get("text")
    if not isinstance(text, str):
        # Container validation sits at this one enqueue validation point: dirty values (dicts, numbers from imports /
        # raw Agent script writes) would, if not caught, raise TypeError downstream when assembling the prompt,
        # turning the whole batch into a 500 instead of letting this unit enter the admission verdict with its own
        # problem code.
        raise ValueError(f"text must be a string, got {type(text).__name__}")
    if not text.strip():
        raise ValueError("text is empty")
    spec = TaskSpec.from_request(
        task_type="reference_video",
        media_type="video",
        resource_id=unit_id,
        prompt=text,
        script_file=script_file,
    )
    require_script_unit_admitted("video_units", unit)
    return spec


_SPEECH_ACTIONS: dict[str, GenerationAction] = {
    "replan_unit": GenerationAction.REPLAN_UNIT,
    "assign_speaker": GenerationAction.FIX_INPUT,
    "fix_input": GenerationAction.FIX_INPUT,
}

_PROBLEM_ACTIONS: dict[str, GenerationAction] = {
    "replan_unit": GenerationAction.REPLAN_UNIT,
    "confirm_request_duration": GenerationAction.CONFIRM_REQUEST_DURATION,
    "configure_provider": GenerationAction.CONFIGURE_PROVIDER,
    "fix_input": GenerationAction.FIX_INPUT,
    "assign_speaker": GenerationAction.FIX_INPUT,
    "confirm_duration": GenerationAction.CONFIRM_REQUEST_DURATION,
    "configure_video_model": GenerationAction.CONFIGURE_PROVIDER,
    "enable_model_audio": GenerationAction.CONFIGURE_PROVIDER,
    "repair_reference_assets": GenerationAction.GENERATE_DEPENDENCY,
    "review_reference_selection": GenerationAction.FIX_INPUT,
    "review_request_configuration": GenerationAction.FIX_INPUT,
}


def generation_action_for(raw: object) -> GenerationAction:
    """Map a request-planning action onto the generation-result action set.

    Anything the planning modules add later degrades to ``FIX_INPUT``: telling a
    caller to look at its own request is the only next step that is safe when the
    verdict's meaning is not yet known here.
    """

    return _PROBLEM_ACTIONS.get(str(raw), GenerationAction.FIX_INPUT)


def _facts_failure_problem(failure: VideoRequestFactsFailure, unit_id: str) -> GenerationProblem:
    """Fold a video request facts failure into a blocking problem for that target: problem code, parameters and fix
    guidance go through the same exit as the projection side.
    """

    return _generation_problem(ProjectionProblem.from_request_facts_failure(failure), unit_id=unit_id)


def _generation_problem(problem: ProjectionProblem, *, unit_id: str) -> GenerationProblem:
    payload = problem.to_payload(unit_id=unit_id)
    params = payload.get("params")
    return GenerationProblem(
        code=problem.code,
        detail=str(payload.get("reason") or problem.code),
        action=generation_action_for(payload.get("action")),
        params=params if isinstance(params, dict) else {},
    )


def speech_admission_problems(admission: SpeechAdmission) -> tuple[GenerationProblem, ...]:
    """Lift every speech blocker into the shared generation problem contract."""

    payload = admission.to_dict()
    return tuple(
        GenerationProblem(
            code=problem.code.value,
            detail=problem.reason.value,
            action=_SPEECH_ACTIONS.get(problem.action.value, GenerationAction.FIX_INPUT),
            params={"unit_id": admission.unit_id, "speech_admission": payload},
        )
        for problem in admission.problems
    )


def _speech_problem(exc: SpeechAdmissionError) -> GenerationProblem:
    return speech_admission_problems(exc.admission)[0]


def active_task_problem(task: Mapping[str, Any]) -> GenerationProblem:
    return GenerationProblem(
        code=GenerationProblemCode.ACTIVE_TASK_CONFLICT,
        detail=f"This unit already has a task in progress (status: {task.get('status')}); wait for it to finish before submitting this batch",
        action=GenerationAction.WAIT_FOR_TASK,
        params={"task_id": str(task.get("id") or task.get("task_id") or ""), "status": str(task.get("status") or "")},
    )


async def _quote_for_display(cost: VideoRequestCostFacts | None) -> dict[str, object] | None:
    if cost is None:
        return None
    quote = await quote_video_request(cost, async_session_factory)
    return quote.to_payload() if quote is not None else None


async def _active_conflicts(
    *,
    project_name: str,
    task_type: str,
    script_file: str | None,
    unit_ids: Sequence[str],
    user_id: str = DEFAULT_USER_ID,
    queue: GenerationQueue | None = None,
) -> dict[str, dict[str, Any]]:
    """Map unit id → the active task that already occupies it, if any."""

    if not unit_ids:
        return {}
    active = await get_active_tasks_for_resources(
        project_name=project_name,
        task_type=task_type,
        resource_ids=list(unit_ids),
        script_file=script_file,
        user_id=user_id,
        queue=queue,
    )
    return {str(task["resource_id"]): task for task in active if task.get("resource_id")}


def request_options_for_unit(
    options: ReferenceRequestOptions,
    unit_id: str,
    confirmed: Mapping[str, int] | None,
) -> ReferenceRequestOptions:
    """Apply this request's per-unit tier consent, if the entry collected any.

    Admission and the task spec that follows it must read the same options, so
    both sides call this rather than re-deriving the consent from the request
    body — a second derivation is where the two can silently diverge.
    """

    if not confirmed or unit_id not in confirmed:
        return options
    return replace(options, confirmed_request_duration_seconds=confirmed[unit_id])


async def admit_reference_video_batch(
    *,
    project_name: str,
    project: dict[str, Any],
    project_path: Path,
    script: dict[str, Any],
    script_file: str,
    units: Sequence[dict[str, Any]],
    request_options: ReferenceRequestOptions,
    operation: str,
    selection: GenerationSelectionMode,
    confirmed_request_durations: Mapping[str, int] | None = None,
    spec_check: Callable[[dict[str, Any]], object] | None = None,
    extra_tickets: Sequence[UnitAdmissionTicket] = (),
    user_id: str = DEFAULT_USER_ID,
    queue: GenerationQueue | None = None,
    config_resolver: ConfigResolver | None = None,
    currency_resolver: ArtifactCurrencyResolver | None = None,
) -> BatchAdmission:
    """Evaluate every reference unit of one request against the current state.

    ``spec_check`` is the caller's own "can this unit be requested at all" guard
    (structural enqueue validation and speech admission). Sharing it keeps the
    admission and the later spec construction on one verdict instead of two.

    ``extra_tickets`` are targets the caller already refused before reaching this
    seam (an unreadable artifact state, an id that is not in the script). They
    belong to the same request, so they take part in the same all-or-nothing fold
    rather than being reported next to a batch that went ahead without them.
    """

    resolver = config_resolver or ConfigResolver(async_session_factory)
    request_facts_lookup = configured_reference_request_facts(project, resolver)
    asset_links = configured_asset_link_check(project_path=project_path, resolver=resolver)
    unit_ids = [str(unit.get("unit_id") or "") for unit in units if str(unit.get("unit_id") or "")]
    conflicts = await _active_conflicts(
        project_name=project_name,
        task_type="reference_video",
        script_file=script_file,
        unit_ids=unit_ids,
        user_id=user_id,
        queue=queue,
    )

    tickets: list[UnitAdmissionTicket] = list(extra_tickets)
    seen_ids: set[str] = set()
    expansion = None

    @functools.cache
    def shared_assets() -> MemoizedReferenceAssets:
        current = CurrentReferenceAssets(project_path, project, resolver=currency_resolver)
        current.preload([resolve_reference_assets(project, project_path, unit, expansion=expansion) for unit in units])
        return MemoizedReferenceAssets(current)

    for index, unit in enumerate(units):
        unit_id = str(unit.get("unit_id") or "")
        # Dirty data (missing unit_id, the same id appearing more than once) must not be quietly dropped from the
        # target set: the remaining healthy units would enqueue and bill alone, exactly the partial batch this gate
        # prevents. Missing ids are reported under a diagnostic id, duplicates have their copies refused, and both
        # stop the whole batch here for the user to fix the script.
        if not unit_id:
            tickets.append(
                refused_ticket(
                    f"video_units[{index}]",
                    code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                    detail="This unit has no usable unit_id",
                    action=GenerationAction.FIX_INPUT,
                )
            )
            continue
        if unit_id in seen_ids:
            tickets.append(
                refused_ticket(
                    f"{unit_id}#{index}",
                    code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                    detail=f"unit_id {unit_id} appears more than once in the script",
                    action=GenerationAction.FIX_INPUT,
                )
            )
            continue
        seen_ids.add(unit_id)
        problems: list[GenerationProblem] = []
        if unit_id in conflicts:
            problems.append(active_task_problem(conflicts[unit_id]))
        if spec_check is not None:
            try:
                spec_check(unit)
            except PromptPendingAuthoringError as exc:
                problems.append(prompt_pending_problem(exc.unit_id or unit_id))
            except SpeechAdmissionError as exc:
                problems.append(_speech_problem(exc))
            except ValueError as exc:
                problems.append(
                    GenerationProblem(
                        code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                        detail=f"Queue validation failed: {exc}",
                        action=GenerationAction.FIX_INPUT,
                    )
                )
        if problems:
            tickets.append(UnitAdmissionTicket(unit_id=unit_id, problems=tuple(problems)))
            continue

        if expansion is None:
            expansion = await asyncio.to_thread(ReferenceExpansionCache, project, project_path)
        unit_options = request_options_for_unit(request_options, unit_id, confirmed_request_durations)
        try:
            projection = await project_reference_unit_request(
                request_facts_lookup=request_facts_lookup,
                project=project,
                script=script,
                unit=unit,
                project_path=project_path,
                options=unit_options,
                resolver=resolver,
                expansion=expansion,
                shared_assets=shared_assets,
                asset_links=asset_links,
            )
        except VideoRequestFactsError as exc:
            tickets.append(
                UnitAdmissionTicket(unit_id=unit_id, problems=(_facts_failure_problem(exc.failure, unit_id),))
            )
            continue
        except ValueError as exc:
            # The projection reads values on the script (such as duration_seconds): a dirty value thrown here would
            # collapse the whole request into a generic error, and the verdicts for the other units would be lost.
            # Report it honestly as a per-unit enqueueability problem.
            tickets.append(
                refused_ticket(
                    unit_id,
                    code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                    detail=f"Request projection failed: {exc}",
                    action=GenerationAction.FIX_INPUT,
                )
            )
            continue
        tickets.append(await _reference_ticket(projection))

    return BatchAdmission(
        operation=operation,
        selection=selection,
        tickets=tuple(tickets),
    )


async def _reference_ticket(projection: ReferenceUnitRequestProjection) -> UnitAdmissionTicket:
    unit_id = projection.unit_id
    payload = projection.to_advisory_payload()
    request_duration = projection.request_duration.seconds if projection.request_duration is not None else None
    cost_payload = await _quote_for_display(projection.cost)
    problems = [_generation_problem(problem, unit_id=unit_id) for problem in projection.blocking_problems]
    if cost_payload is not None:
        payload["request_cost"] = cost_payload
    return UnitAdmissionTicket(
        unit_id=unit_id,
        problems=tuple(problems),
        request_duration_seconds=request_duration,
        request_cost=cost_payload,
        projection=payload,
    )


async def admit_storyboard_video_batch(
    *,
    project_name: str,
    project: dict[str, Any],
    script_file: str,
    items: Sequence[tuple[str, dict[str, Any]]],
    operation: str,
    selection: GenerationSelectionMode,
    extra_tickets: Sequence[UnitAdmissionTicket] = (),
    user_id: str = DEFAULT_USER_ID,
    queue: GenerationQueue | None = None,
    config_resolver: ConfigResolver | None = None,
    video_request_facts: VideoRequestFacts | VideoRequestFactsFailure | None = None,
    end_frame_facts: VideoRequestFacts | VideoRequestFactsFailure | None = None,
) -> BatchAdmission:
    """Evaluate every storyboard unit of one request against the current state.

    ``items`` are ``(resource_id, script item)`` pairs. This route takes its tier from
    the script alone at execution, so the shared gates here are the active-task
    conflict, reference admission and the route's video request facts; each remaining
    unit is admitted as it would be on its own.
    """

    resource_ids = [resource_id for resource_id, _item in items]
    conflicts = await _active_conflicts(
        project_name=project_name,
        task_type="video",
        script_file=script_file,
        unit_ids=resource_ids,
        user_id=user_id,
        queue=queue,
    )
    catalog = build_reference_catalog(project)
    has_end_frame = any(item.get("end_frame_image") for _, item in items)
    if items and (video_request_facts is None or (has_end_frame and end_frame_facts is None)):
        video_request_facts, end_frame_facts = await storyboard_video_request_facts(
            project,
            config_resolver,
            has_end_frame=has_end_frame,
            base=video_request_facts,
        )
    tickets: list[UnitAdmissionTicket] = list(extra_tickets)
    for resource_id, item in items:
        if resource_id in conflicts:
            tickets.append(
                UnitAdmissionTicket(unit_id=resource_id, problems=(active_task_problem(conflicts[resource_id]),))
            )
            continue
        reference_problems = reference_admission_problems(admit_storyboard_item(catalog, item), unit_id=resource_id)
        if isinstance(video_request_facts, VideoRequestFactsFailure):
            # Facts failures and reference gaps are both known problems of this target, reported all at once: after
            # fixing the model config the user should not then run into a reference gap.
            tickets.append(
                UnitAdmissionTicket(
                    unit_id=resource_id,
                    problems=(_facts_failure_problem(video_request_facts, resource_id), *reference_problems),
                )
            )
            continue
        unit_facts = end_frame_facts if item.get("end_frame_image") else video_request_facts
        duration = item.get("duration_seconds")
        if duration is None:
            duration = project.get("default_duration")
        failure = (
            unit_facts
            if isinstance(unit_facts, VideoRequestFactsFailure)
            else (
                end_frame_duration_failure(unit_facts, duration) if isinstance(unit_facts, VideoRequestFacts) else None
            )
        )
        problems = (_facts_failure_problem(failure, resource_id),) if failure is not None else ()
        tickets.append(UnitAdmissionTicket(unit_id=resource_id, problems=(*problems, *reference_problems)))

    return BatchAdmission(
        operation=operation,
        selection=selection,
        tickets=tuple(tickets),
    )


def speech_admission_ticket(unit_id: str, exc: SpeechAdmissionError) -> UnitAdmissionTicket:
    """Refuse a target on its speech admission, carrying that verdict through.

    The admission's own problem code and action are kept unchanged, so a caller
    never has to read the rendered text to decide what to do next.
    """

    problem = exc.admission.problems[0]
    return refused_ticket(
        unit_id or exc.admission.unit_id,
        code=problem.code.value,
        detail=f"Voice admission failed: {json.dumps(exc.admission.to_dict(), ensure_ascii=False)}",
        action=(GenerationAction.REPLAN_UNIT if problem.action.value == "replan_unit" else GenerationAction.FIX_INPUT),
        params={"speech_admission": exc.admission.to_dict()},
    )


def storyboard_video_prompt(
    item: dict[str, Any], *, content_mode: str, voice_characters: dict[str, Any] | None = None
) -> str:
    prompt = item.get("video_prompt")
    if not prompt:
        item_id = item.get("segment_id") or item.get("scene_id")
        raise ValueError(f"Storyboard item is missing the video_prompt field: {item_id}")
    if isinstance(prompt, dict) and not is_structured_video_prompt(prompt):
        item_id = item.get("segment_id") or item.get("scene_id")
        raise ValueError(f"Storyboard video_prompt is an object but not a valid structured prompt: {item_id}")
    if not isinstance(prompt, (dict, str)):
        item_id = item.get("segment_id") or item.get("scene_id")
        raise TypeError(f"Storyboard video_prompt has an invalid type (expected str or dict): {item_id}")
    # Shares render_storyboard_video_prompt with the execution path: the enqueue snapshot and the actually sent text
    # have the same structure, and the negative constraint tail is appended uniformly by that exit (idempotent at
    # execution time on strings that already carry it).
    return render_storyboard_video_prompt(prompt, item, content_mode=content_mode, voice_characters=voice_characters)


async def resolve_voice_context(project: dict[str, Any], content_mode: str) -> dict[str, Any] | None:
    """Character assets for Voice_Profiles injection (``None`` means no injection).

    Non-drama is not injected; drama is excluded by the silent criterion (class C models produce no audio, or audio
    is turned off for this episode -- both paths use the same convention). Dialogue lines are unaffected and sent as
    usual.
    """
    if content_mode != "drama":
        return None
    if await resolve_project_is_silent(project):
        return None
    return project.get("characters") or {}


async def audio_switch_conflict(
    project: dict[str, Any], *, request_facts: VideoRequestFacts | VideoRequestFactsFailure | None = None
) -> GenerationProblem | None:
    """Audio gate for storyboard-to-video (``assert_audio_switch_supported``, the same criterion as the WebUI submit
    entry).

    Models whose final output always has sound cannot take a request with audio off; letting it through would only
    make the silent criterion strip the voice constraints from the whole batch. The gate is independent of content
    mode; narration/ad are checked too.

    The call point is fixed after "there really are targets to request": when the whole episode is done, or all
    entries are filtered out by :func:`build_storyboard_video_specs`, no request would be made anyway, and refusing
    then would turn a normal no-op into an error. Reference-to-video gets the same audio capability decision from
    the shared request projection.

    Returns the conflict problem, with the conflicting provider and model in its parameters so the UI can render
    display names; returns ``None`` when there is no conflict. The caller folds it into per-target admission
    verdicts and reports it with the other gaps all at once before creating tasks.
    """
    try:
        await assert_audio_switch_supported(
            project,
            video_bucket_for_generation_mode(project.get("generation_mode")),
            request_facts=request_facts,
        )
    except AudioSwitchConflict as exc:
        return GenerationProblem(
            code="video_audio_switch_not_supported",
            detail=str(exc),
            action=GenerationAction.CONFIGURE_PROVIDER,
            params={"provider": exc.provider_id, "model": exc.model_id},
        )
    return None


def build_storyboard_video_specs(
    *,
    items: list[dict[str, Any]],
    id_field: str,
    content_mode: str,
    skeleton_kind: str,
    script_filename: str,
    project_dir: Path,
    skip_ids: list[str] | None,
    project: dict[str, Any] | None = None,
    episode: int = 1,
    resolver: ArtifactCurrencyResolver | None = None,
    voice_characters: dict[str, Any] | None = None,
) -> tuple[list[TaskSpec], list[UnitAdmissionTicket]]:
    """Build the Storyboard-mode specs, refusing each unit that cannot be requested.

    A unit whose speech, inputs or prompt are unusable is refused with its own code and next action instead of being
    dropped into a log line, so one bad unit never silently shrinks the batch — and, because the refusal is a ticket
    rather than a recorded block, it can hold the whole batch back before any task exists.

    ``skeleton_kind`` takes the script's actual skeleton kind given by the generation mode gate rather than
    inferring it from the content mode: historical forms within the family (narration data under the ``scenes`` key)
    would be adapted to the inferred value, and valid old scripts would be judged as parse failures wholesale.

    Speech admission runs here, matching the position that ``reference_unit_task_spec`` takes for
    reference-to-video: the step that builds the TaskSpec is the single convention for "can this unit be requested";
    the four storyboard entry points (whole episode / all / named / single) and the read-only workflow plan all go
    through it, so mixed speech and needs_replan hold back the whole batch before any task is created at every entry
    point, and the admission verdict previewed by the plan matches the real submission.

    Build the Storyboard-mode specs, refusing each unit that cannot be requested.

    A unit whose speech, inputs or prompt are unusable is refused with its own code
    and next action instead of being dropped into a log line, so one bad unit never
    silently shrinks the batch — and, because the refusal is a ticket rather than a
    recorded block, it can hold the whole batch back before any task exists.
    """

    item_type = "Shot"
    skip_set = set(skip_ids or [])

    specs: list[TaskSpec] = []
    refused: list[UnitAdmissionTicket] = []
    project = project or {}
    if resolver is None:
        resolver = active_artifact_currency_resolver(project_dir, project)
    for item in items:
        item_id = str(storyboard_item_id(item, id_field))
        if item_id in skip_set:
            continue

        if is_pending_authoring(item):
            refused.append(prompt_pending_ticket(item_id))
            continue

        try:
            require_script_unit_admitted(skeleton_kind, item)
        except SpeechAdmissionError as exc:
            # The per-ID contract coexists with the existing speech_admission payload: the former says "this ID was
            # not done, what to do next", the latter carries admission's own full location info.
            refused.append(speech_admission_ticket(str(item_id), exc))
            continue

        try:
            resolve_usable_storyboard_video_inputs(
                project_path=project_dir,
                project=project,
                episode=episode,
                resource_id=str(item_id),
                item=item,
                resolver=resolver,
            )
        except (OSError, ValueError) as exc:
            # An unusable storyboard image itself is the most common case; say what to run next instead of just
            # reporting the path.
            advice = "; run generate_storyboards first" if isinstance(exc, StoryboardImageUnavailable) else ""
            refused.append(
                refused_ticket(
                    str(item_id),
                    code=GenerationProblemCode.UNIT_INPUT_UNUSABLE,
                    detail=f"{item_type} {item_id}: video input unavailable: {exc}{advice}",
                    action=GenerationAction.GENERATE_DEPENDENCY,
                )
            )
            continue

        try:
            prompt = storyboard_video_prompt(item, content_mode=content_mode, voice_characters=voice_characters)
        except Exception as exc:
            refused.append(
                refused_ticket(
                    str(item_id),
                    code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                    detail=f"{item_type} {item_id}: invalid video_prompt: {exc}",
                    action=GenerationAction.FIX_INPUT,
                )
            )
            continue

        # duration is a capability dimension, left for the execution layer to validate after provider resolution (see
        # ADR-0001); pass the caller's explicitly specified value through as is, without int() truncating
        # normalization on the enqueue side (otherwise an invalid value the execution layer should reject would be
        # silently corrected). The default is closed out by the execution layer per caps.
        extra_payload: dict[str, Any] = {}
        duration = item.get("duration_seconds")
        if duration is not None:
            extra_payload["duration_seconds"] = duration

        # Building the TaskSpec is itself an enqueueability check (empty prompt, etc.; ``TaskSpecValidationError`` is
        # a ValueError subclass): if not caught, one bad entry would turn the whole batch into a generic error, and
        # the verdicts for the other entries would be lost.
        try:
            spec = TaskSpec.from_request(
                task_type="video",
                media_type="video",
                resource_id=item_id,
                prompt=prompt,
                script_file=script_filename,
                extra_payload=extra_payload or None,
            )
        except ValueError as exc:
            refused.append(
                refused_ticket(
                    str(item_id),
                    code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                    detail=f"{item_type} {item_id}: could not build the queue request: {exc}",
                    action=GenerationAction.FIX_INPUT,
                )
            )
            continue
        specs.append(spec)
    return specs, refused


async def storyboard_video_request_facts(
    project: dict[str, Any],
    config_resolver: ConfigResolver | None,
    *,
    has_end_frame: bool,
    base: VideoRequestFacts | VideoRequestFactsFailure | None = None,
) -> tuple[VideoRequestFacts | VideoRequestFactsFailure, VideoRequestFacts | VideoRequestFactsFailure | None]:
    resolver = config_resolver or ConfigResolver(async_session_factory)
    bucket = video_bucket_for_generation_mode(project.get("generation_mode"))
    if base is None:
        return await read_video_facts_pair(
            project, route="storyboard", generation_type=bucket, resolver=resolver, include_end_frame=has_end_frame
        )
    if isinstance(base, VideoRequestFactsFailure):
        return base, base if has_end_frame else None
    end = (
        await read_video_request_facts(
            project, route="storyboard", generation_type=bucket, resolver=resolver, uses_end_frame=True
        )
        if has_end_frame
        else None
    )
    return base, end


async def admit_storyboard_video_request(
    *,
    project_name: str,
    project: dict[str, Any],
    script_file: str,
    items: Sequence[dict[str, Any]],
    id_field: str,
    specs: Sequence[TaskSpec],
    operation: str,
    selection: GenerationSelectionMode,
    extra_tickets: Sequence[UnitAdmissionTicket],
    user_id: str = DEFAULT_USER_ID,
    queue: GenerationQueue | None = None,
    config_resolver: ConfigResolver | None = None,
    video_request_facts: VideoRequestFacts | VideoRequestFactsFailure | None = None,
    end_frame_facts: VideoRequestFacts | VideoRequestFactsFailure | None = None,
) -> BatchAdmission:
    """Admit one Storyboard-mode request from the specs it would actually enqueue.

    The target set is taken from the specs about to be enqueued; refused units are not in it.
    ``video_request_facts`` is passed in by callers that already evaluated it (batch preview also quotes with the
    same facts), and evaluated here by default.

    Audio switch conflicts are a known config gap of the request itself and are folded here into the same batch of
    per-target verdicts as the other gaps: returning early would report only this one, and the user would only hit
    the next known gap after fixing the config and retrying.

    Admit one Storyboard-mode request from the specs it would actually enqueue.
    """

    items_by_id = {str(storyboard_item_id(item, id_field) or ""): item for item in items}
    targets: list[tuple[str, dict[str, Any]]] = []
    for spec in specs:
        item = items_by_id.get(spec.resource_id)
        if item is None:
            raise ValueError(f"Item to generate not found: {spec.resource_id}")
        targets.append((spec.resource_id, item))
    request_facts = video_request_facts
    if specs and request_facts is None:
        request_facts, end_frame_facts = await storyboard_video_request_facts(
            project, config_resolver, has_end_frame=any(item.get("end_frame_image") for _, item in targets)
        )
    conflict = await audio_switch_conflict(project, request_facts=request_facts) if specs else None
    admission = await admit_storyboard_video_batch(
        project_name=project_name,
        project=project,
        script_file=script_file,
        items=targets,
        operation=operation,
        selection=selection,
        extra_tickets=extra_tickets,
        user_id=user_id,
        queue=queue,
        config_resolver=config_resolver,
        video_request_facts=request_facts,
        end_frame_facts=end_frame_facts,
    )
    if conflict is None:
        return admission
    # Audio switch conflicts and the projection side's gaps go into the same batch of tickets: returning early would
    # report only this one, and the user would only hit the next known gap after fixing the config and retrying --
    # exactly the one-at-a-time probing this gate is meant to spare.
    target_ids = {spec.resource_id for spec in specs}
    return replace(
        admission,
        tickets=tuple(
            replace(ticket, problems=(*ticket.problems, conflict)) if ticket.unit_id in target_ids else ticket
            for ticket in admission.tickets
        ),
    )


__all__ = [
    "PromptPendingAuthoringError",
    "active_task_problem",
    "admit_reference_video_batch",
    "admit_storyboard_video_batch",
    "admit_storyboard_video_request",
    "artifact_state_tickets",
    "audio_switch_conflict",
    "build_storyboard_video_specs",
    "is_pending_authoring",
    "prompt_pending_problem",
    "prompt_pending_ticket",
    "reference_unit_task_spec",
    "request_options_for_unit",
    "resolve_reference_batch_targets",
    "resolve_voice_context",
    "screen_storyboard_items",
    "speech_admission_problems",
    "speech_admission_ticket",
    "storyboard_item_aliases",
    "storyboard_video_prompt",
    "storyboard_video_request_facts",
    "video_target_states",
]
