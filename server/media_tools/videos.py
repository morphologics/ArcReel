"""Host-neutral tools for video generation (episode / scene / all / selected)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator
from pydantic.json_schema import SkipJsonSchema

from lib.artifacts.artifact_activation import (
    ArtifactCurrencyResolver,
    active_artifact_currency_resolver,
    artifact_is_usable,
    resolve_artifact_episode,
)
from lib.artifacts.artifact_manifest import ArtifactKey, ArtifactManifestError, ArtifactStatus
from lib.artifacts.video_visual_provenance import resolve_video_aspect_ratio
from lib.episode.episode_ids import describe_episode_for_agent
from lib.generation.batch_admission import (
    BatchAdmission,
    BatchAdmissionDecision,
    UnitAdmissionTicket,
    refused_ticket,
)
from lib.generation.generation_batch import GenerationBatchReadModel
from lib.generation.generation_queue_client import (
    BatchTaskResult,
    TaskSpec,
)
from lib.generation.generation_result import (
    GenerationAction,
    GenerationBatchResult,
    GenerationCandidate,
    GenerationProblemCode,
    GenerationResultBuilder,
    GenerationSelection,
    GenerationSelectionMode,
    GenerationTargetState,
    artifact_is_reusable,
    normalize_requested_ids,
    record_batch_outcomes,
    select_observed_targets,
)
from lib.generation.video_request_facts import VideoRequestFacts, VideoRequestFactsFailure
from lib.infra.async_thread import run_sync_transaction
from lib.project.project_manager import ProjectManager, is_reference_video_project
from lib.script.reference_video.request_projection import ReferenceRequestOptions
from lib.script.script_models import get_generated_assets, resolve_content_mode
from lib.script.script_skeleton import ensure_route_skeleton, resolve_script_kind
from lib.script.storyboard_sequence import get_storyboard_items
from lib.speech.speech_composition import (
    SpeechAdmissionError,
    video_unit_replan_problems,
)
from server.media_tools.context import (
    GenerationToolValue,
    RequestedIds,
    ScriptFilename,
    generation_batch_submission_outcome,
    generation_result_outcome,
    tool_error,
)
from server.services.admission.video_batch_admission import (
    PromptPendingAuthoringError,
    admit_reference_video_batch,
    admit_storyboard_video_request,
    artifact_state_tickets,
    build_storyboard_video_specs,
    prompt_pending_ticket,
    reference_unit_task_spec,
    request_options_for_unit,
    resolve_voice_context,
    screen_script_entries,
    screen_storyboard_items,
    speech_admission_ticket,
    storyboard_item_aliases,
    storyboard_item_id,
    storyboard_video_request_facts,
    video_target_states,
)
from server.services.admission.video_quote import quote_sheet, quote_storyboard_video_units
from server.tool_runtime import (
    CallerContext,
    ProjectScope,
    Services,
    ToolOutcome,
    ToolProblem,
    ToolRequest,
    submit_media_generation,
)

logger = logging.getLogger(__name__)

#: Retired parameter name -> how to write it now. The keys are all spellings that once really existed or share names
#: with the old video-unit structure: the first three are old id parameters for naming targets, ``shots`` and the
#: reference lists are fields deleted from video units, and ``narration_delivery`` is the deleted per-request delivery
#: method. Video units now only hold ``text`` and ``duration_seconds``; reference images are derived at execution time
#: from the first-mention order of ``@[name]`` in the body; the narration delivery method is project config and does
#: not affect the video request.
_RETIRED_PARAMS: dict[str, str] = {
    "resume": "query the durable batch, then resend only the unsuccessful IDs with selected scope and force=false",
    "shot_ids": "use target.ids instead, with scene (single) or selected (batch) scope",
    "unit_id": "use target.ids instead: reference-to-video projects pass the unit_id directly, with scene scope",
    "unit_ids": "use target.ids instead: reference-to-video projects pass the unit_id list directly, with selected scope",
    "shots": "video units no longer have a shots array; the body lives in the script's text field, edit it via patch_episode_script",
    "references": "video units no longer have a reference list; reference images are derived at run time from @[name] mentions in the body",
    "reference_images": "video units no longer have a reference list; reference images are derived at run time from @[name] mentions in the body",
    "narration_delivery": "video generation no longer picks a narration delivery method per request; videos are always requested at the script's planned duration, and narration delivery is a project setting",
}


def _reject_retired_params(args: Mapping[str, Any]) -> None:
    """Fail loud when a retired parameter name appears in the input, and state how to write it now.

    Raises:
        ValueError: hit :data:`_RETIRED_PARAMS`.


    Raises:
    """
    for name, guidance in _RETIRED_PARAMS.items():
        if name in args:
            raise ValueError(f"parameter {name!r} no longer exists: {guidance}")


_PositiveInt = Annotated[StrictInt, Field(ge=1)]


class EpisodeTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["episode"] = Field(description="整集：只补缺视频的单元，已有可用成片一律复用")
    episode_id: _PositiveInt = Field(description="集 ID，须与 script 所属那一集的集 ID 一致")


class AllTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["all"] = Field(description="剧本内全部单元：只补缺视频的单元，已有可用成片一律复用")


class SceneTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["scene"] = Field(description="单个单元")
    ids: list[str] = Field(
        min_length=1,
        max_length=1,
        description="恰好一个目标 ID：分镜图生视频为 segment_id / scene_id，参考生视频为 unit_id",
    )


class SelectedTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["selected"] = Field(description="点名的一批单元")
    ids: RequestedIds = Field(description="目标 ID 列表：分镜图生视频为 segment_id / scene_id，参考生视频为 unit_id")


VideoTarget = Annotated[
    EpisodeTarget | AllTarget | SceneTarget | SelectedTarget,
    Field(discriminator="scope"),
]


class GenerateVideosRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    script: ScriptFilename = Field(description="剧本纯文件名（不含目录），如 episode_1.json")
    target: VideoTarget = Field(description="目标选择器；scope 取 episode / all / scene / selected")
    force: StrictBool = Field(
        default=False,
        description="是否强制重生已有可用成片；默认复用 current / stale 成片，只允许用于 scene / selected",
    )
    confirmed_request_duration_seconds: _PositiveInt | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            "用户明确接受的本次视频请求秒数档位；仅参考生视频在返回跨档确认后填写。"
            "它不冻结正文、引用或供应商，当前投影改到其它档位时必须重新确认。"
        ),
    )
    confirmed_request_durations: dict[str, _PositiveInt] | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            '按 unit_id 记的档位确认（{"E1U1": 8}）；一次请求里多个 unit 档位不同时用它，'
            "让原目标集合仍作为一批重发——拆成几次调用会让先入队的那一档先花掉钱。"
            "与 confirmed_request_duration_seconds 同时给出时，本字段按 unit 覆盖。"
            "预检结果里的同名字段可以原样传入；其中没有点名的 unit 不受影响。"
        ),
    )
    preview: StrictBool = Field(
        default=False,
        description=(
            "true 时只预检、不入队：按正式提交同一份准入，返回 video_quote 报价单"
            "（逐 unit 的去向、编排时长、申请档位、是否变档、预计费用与缺口）。"
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _refuse_retired_params(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            _reject_retired_params(data)
        return data

    @model_validator(mode="after")
    def _force_needs_explicit_ids(self) -> Self:
        if self.force and self.target.scope not in ("scene", "selected"):
            raise ValueError("force=true is only allowed for scene/selected scope with explicit IDs")
        return self


@dataclass(frozen=True, slots=True)
class _VideoCall:
    """One video tool call: target project, caller and collaborators."""

    scope: ProjectScope
    caller: CallerContext
    services: Services
    #: Pre-check only, no enqueue: go as far as whole-batch admission and return the conclusion folded into a quote.
    preview: bool = False

    @property
    def project_name(self) -> str:
        return self.scope.project_name

    @property
    def projects(self) -> ProjectManager:
        return self.services.projects

    @property
    def project_path(self) -> Path:
        return self.services.projects.get_project_path(self.scope.project_name)

    def stop_on_failure_caller(self) -> CallerContext:
        """Callers for which the waiter stops waiting for the remaining tasks as soon as any task in the batch fails."""
        return self.caller.waiting_with(stop_on_failure=True)


_OPERATION = "generate_videos"


def _batch_video_is_reusable(
    *,
    currency: ArtifactCurrencyResolver,
    episode: int,
    resource_id: str,
    artifact_path: object,
) -> bool:
    """Admit a batch skip from verified currency; uploads are registered like any other video."""

    return artifact_is_usable(
        currency,
        ArtifactKey.episode_video(episode, resource_id),
        artifact_path,
    )


def _state_for(states: dict[str, GenerationTargetState], unit_id: str) -> GenerationTargetState:
    return states.get(unit_id) or GenerationTargetState(candidate=GenerationCandidate(unit_id=unit_id))


def _missing_only_reusable_ids(states: dict[str, GenerationTargetState]) -> list[str]:
    """Shots kept as-is under missing-only: the Manifest judges them current / stale (including registered uploaded
    videos).
    """

    return [unit_id for unit_id, state in states.items() if artifact_is_reusable(state)]


def _sole_speech_admission(result: GenerationBatchResult) -> dict[str, Any]:
    """When the whole request is blocked only on one unit's utterance admission, carry the admission payload as-is to
    the top level of the response.

    Unit-level location info (which dialogue line, which path) is one level finer than the per-ID contract; callers
    naming a single unit need it to get to the spot to fix in one step; batch requests have no "this one" unit to
    point at, so it is not included.
    """

    admissions = [
        item.problem.params["speech_admission"]
        for item in result.items
        if item.problem is not None and "speech_admission" in item.problem.params
    ]
    if len(result.requested) == 1 and len(admissions) == 1:
        return {"speech_admission": admissions[0]}
    return {}


def _reference_request_options(request: GenerateVideosRequest) -> ReferenceRequestOptions:
    """Fold the tool input into the projection options of one reference-to-video request."""

    return ReferenceRequestOptions(confirmed_request_duration_seconds=request.confirmed_request_duration_seconds)


def _speech_admission_error(name: str, exc: SpeechAdmissionError, log: list[str] | None = None) -> ToolOutcome[Any]:
    payload = exc.admission.to_dict()
    text = f"{name} failed: unit {exc.admission.unit_id} did not pass speech admission; fix it per the action in problems"
    if log:
        text = "\n".join([text, *log])
    return ToolOutcome(problem=ToolProblem("speech_admission_refused", text, params={"speech_admission": payload}))


@dataclass(frozen=True)
class ReferenceGenerationComplete:
    """Reference unit generation result and the pre-enqueue current-state projection."""

    projections: list[dict[str, object]]
    batch: GenerationBatchReadModel | None = None


@dataclass(frozen=True)
class BatchAdmissionRefused:
    """Whole-batch admission failed: this call produces no tasks."""

    admission: BatchAdmission


@dataclass(frozen=True)
class ReferenceGenerationPreview:
    """Pre-check: whole-batch admission conclusion for reference units, not enqueued."""

    admission: BatchAdmission


def _preview_outcome(
    admission: BatchAdmission | None,
    builder: GenerationResultBuilder,
    log: list[str],
    *,
    storyboard_durations: Mapping[str, object] | None = None,
    storyboard_costs: Mapping[str, Mapping[str, object] | None] | None = None,
) -> ToolOutcome[Any]:
    """Fold the pre-check admission conclusion and reuse records into a quote response."""

    sheet = quote_sheet(
        admission,
        reused_ids=[item.unit_id for item in builder.build().skipped],
        storyboard_durations=storyboard_durations,
        storyboard_costs=storyboard_costs,
    )
    return ToolOutcome(value={"video_quote": sheet.to_payload(), "summary": sheet.summary(log)})


def _confirmation_lines(admission: BatchAdmission) -> list[str]:
    lines = ["The following units would use a different video duration option and need user confirmation first; no tasks were queued this time:"]
    for tier in admission.confirmation_tiers():
        # When the duration option cannot be resolved, this group has no confirmable seconds; say so plainly.
        # Interpolating "None s option" would make the caller think there is an option called None.
        tier_label = (
            f"{tier.request_duration_seconds}s option" if tier.request_duration_seconds is not None else "option undetermined"
        )
        headline = f"- {tier_label} × {tier.unit_count}: {', '.join(tier.unit_ids)}"
        if tier.cost_amount is not None:
            suffix = " (priced units only)" if tier.unpriced_count else ""
            headline += f"; total {tier.cost_amount} {tier.cost_currency}{suffix}"
        if tier.unpriced_count:
            headline += f"; {tier.unpriced_count} of these units are unpriced, cost unknown, tell the user so"
        lines.append(headline)
    for ticket in admission.tickets:
        if not ticket.confirmation_only:
            continue
        planned = ticket.problems[0].params.get("script_duration")
        requested = ticket.request_duration_seconds
        # Give the difference from the script's planned duration directly: the option number itself does not say
        # whether the final cut gets longer or shorter.
        delta = ""
        if isinstance(planned, int) and isinstance(requested, int) and requested != planned:
            direction = "longer" if requested > planned else "shorter"
            delta = f" (final cut {direction} by {abs(requested - planned)}s)"
        requested_label = f"{requested}s" if isinstance(requested, int) else "option undetermined"
        lines.append(f"  · {ticket.unit_id}: script duration {planned}s, will request {requested_label}{delta}")
    lines.append(
        "Video cost is calculated from the requested options above; confirmation applies to this request only. Once "
        "the user agrees, resend the original batch of targets in one call with "
        "confirmed_request_durations={<unit_id>: <request_duration>}; "
        "when the whole batch has a single option you can also use confirmed_request_duration_seconds=<request_duration>. "
        "Do not split it into several calls per option: the option queued first has already cost money, and the batch "
        "would no longer be one all-or-nothing request."
    )
    return lines


def _blocked_lines(admission: BatchAdmission) -> list[str]:
    lines = ["This batch request did not pass admission; no tasks were queued. Gaps per unit:"]
    for ticket in admission.refused_tickets:
        lines.extend(
            f"- {ticket.unit_id}: {problem.code} (next step: {problem.action.value}) {problem.detail}"
            for problem in ticket.problems
        )
    lines.append("Fix all gaps and retry to submit the whole batch at once.")
    return lines


def _batch_admission_response(
    refusal: BatchAdmissionRefused,
    log: list[str],
    builder: GenerationResultBuilder,
    states: dict[str, GenerationTargetState] | None = None,
) -> ToolOutcome[Any]:
    """Relay a whole-batch refusal: zero tasks enqueued, each target with its own machine-readable conclusion.

    A duration option awaiting confirmation is a normal interception point before enqueueing, not an error;
    ``is_error`` does not follow blocked, since this batch of units is still waiting for the user's decision and
    does not mean the request failed.
    """

    admission = refusal.admission
    admission.record_refusal(builder, states=states)
    confirmation_required = admission.decision is BatchAdmissionDecision.CONFIRMATION_REQUIRED
    lines = [*log, *(_confirmation_lines(admission) if confirmation_required else _blocked_lines(admission))]
    result = builder.build()
    payload: dict[str, Any] = {
        "generation_result": result,
        "batch_admission": admission.to_payload(),
        "request_projections": admission.projections(),
        **_sole_speech_admission(result),
        "summary": "\n".join(lines),
    }
    return ToolOutcome(value=payload)


async def _admit_storyboard_specs(
    *,
    call: _VideoCall,
    project: dict[str, Any],
    script: dict[str, Any],
    script_filename: str,
    items: list[dict[str, Any]],
    id_field: str,
    specs: list[TaskSpec],
    operation: str,
    selection: GenerationSelectionMode,
    extra_tickets: list[UnitAdmissionTicket],
    video_request_facts: VideoRequestFacts | VideoRequestFactsFailure | None = None,
    end_frame_facts: VideoRequestFacts | VideoRequestFactsFailure | None = None,
) -> BatchAdmission:
    """Admit the Storyboard-mode specs.

    The admission is the shared one the read-only plan also consults, so a preview
    and the submission it predicts cannot reach different verdicts.
    """

    return await admit_storyboard_video_request(
        project_name=call.project_name,
        project=project,
        script_file=script_filename,
        items=items,
        id_field=id_field,
        specs=specs,
        operation=operation,
        selection=selection,
        extra_tickets=extra_tickets,
        user_id=call.caller.user_id,
        queue=call.services.queue,
        config_resolver=call.services.capabilities,
        video_request_facts=video_request_facts,
        end_frame_facts=end_frame_facts,
    )


def _resolve_reference_route(call: _VideoCall, script: dict[str, Any]) -> str | None:
    """Decide the generation mode and guard the skeleton gate.

    Returns ``"reference"`` when the project uses reference-to-video, ``None`` for storyboard mode.
    The generation mode takes ``generation_mode`` in project.json as the single source of truth; all content modes
    share the same ``video_units`` skeleton.

    Raises:
        SkeletonRouteMismatchError: the script skeleton does not match the project generation mode, and generation
                                    is refused.



    Raises:
    """
    project = call.projects.load_project(call.project_name)
    content_mode = resolve_content_mode(script, project)
    ensure_route_skeleton(script, content_mode, project.get("generation_mode"))
    if not is_reference_video_project(project):
        return None
    return "reference"


def _build_reference_specs(
    *,
    units: list[Any],
    script_filename: str,
    skip_ids: list[str] | None,
) -> tuple[list[TaskSpec], list[UnitAdmissionTicket]]:
    """Build the reference-route specs, refusing each unit that cannot be requested."""

    skip_set = set(skip_ids or [])
    specs: list[TaskSpec] = []
    refused: list[UnitAdmissionTicket] = []
    # Units reaching here have been screened / selected by name, so unit_id is always a non-empty scalar: no fallback
    # name is kept for records anymore.
    for unit in units:
        unit_id = str(unit["unit_id"])
        if unit_id in skip_set:
            continue
        # Any invalid unit (no shots, empty prompt, or a bare ValueError raised by from_request for an empty
        # resource_id) is recorded as blocked, so one bad unit does not abort the whole batch. TaskSpecValidationError
        # is a ValueError subclass, so catching ValueError covers both.
        try:
            spec = reference_unit_task_spec(unit, script_filename)
        except PromptPendingAuthoringError as exc:
            refused.append(prompt_pending_ticket(exc.unit_id or unit_id))
            continue
        except SpeechAdmissionError as exc:
            refused.append(speech_admission_ticket(unit_id, exc))
            continue
        except ValueError as exc:
            refused.append(
                refused_ticket(
                    unit_id,
                    code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                    detail=f"enqueue validation failed: {exc}",
                    action=GenerationAction.FIX_INPUT,
                )
            )
            continue
        specs.append(spec)
    return specs, refused


def _scene_fallback_relpath(resource_id: str) -> str:
    return f"videos/scene_{resource_id}.mp4"


def _reference_fallback_relpath(resource_id: str) -> str:
    return f"reference_videos/{resource_id}.mp4"


async def _generate_reference_units(
    *,
    call: _VideoCall,
    units: list[Any],
    builder: GenerationResultBuilder,
    states: dict[str, GenerationTargetState],
    resolver: ArtifactCurrencyResolver,
    build_specs: Callable[[list[Any], list[str]], tuple[list[TaskSpec], list[UnitAdmissionTicket]]],
    project: dict[str, Any],
    script: dict[str, Any],
    script_filename: str,
    request_options: ReferenceRequestOptions,
    confirmed_request_durations: Mapping[str, int],
    reuse_existing: Callable[[dict[str, Any]], bool],
    operation: str,
    selection: GenerationSelectionMode,
    extra_tickets: list[UnitAdmissionTicket] | None = None,
) -> ReferenceGenerationComplete | ReferenceGenerationPreview | BatchAdmissionRefused:
    """Shared skeleton for unit batch generation: duration confirmation + produced-output scan + durable batch commit.

    The ``video_units`` of all content modes share the same construction path. ``build_specs`` is this batch's only
    enqueueability rule: it runs before admission, and units that cannot build a TaskSpec go straight into the
    admission conclusion with their own issue codes, without being resolved or quoted.

    ``reuse_existing`` decides whether an existing ``{unit_id}.mp4`` on disk can be reused as the unit's current
    artifact. Callers must judge by persisted asset ownership, not guess from the existence of a same-named file;
    the shared skeleton also applies the replan gate first, so old artifacts kept by migration cannot let
    ``needs_replan`` units bypass repair.

    Admission is one-shot: all targets are evaluated together by :func:`admit_reference_video_batch`; if any target
    has a problem, :class:`BatchAdmissionRefused` is returned and this call produces no tasks (sharing the same
    determination as the Web batch entry). Cross-option units whose requested option does not exactly equal
    ``confirmed_request_duration_seconds`` also fail; after the user agrees, the caller calls again with the
    corresponding option to complete enqueueing.
    """

    def scan_existing() -> tuple[Path, list[UnitAdmissionTicket], list[TaskSpec], list[UnitAdmissionTicket]]:
        """Read the project directory and artifact freshness, record reuse of existing usable final cuts, and build
        this batch's TaskSpecs.
        """

        project_dir = call.project_path
        output_dir = project_dir / "reference_videos"
        output_dir.mkdir(parents=True, exist_ok=True)

        already_done: list[str] = []
        manifest_blocked: list[str] = []
        refused: list[UnitAdmissionTicket] = list(extra_tickets or [])
        for unit in units:
            if not isinstance(unit, dict):
                continue
            unit_id = str(unit.get("unit_id") or "")
            if not unit_id:
                continue
            candidate = output_dir / f"{unit_id}.mp4"
            reusable = False
            if candidate.exists() and not video_unit_replan_problems(unit):
                try:
                    reusable = reuse_existing(unit)
                except ArtifactManifestError:
                    # Reuse check (the ``reuse_existing`` passed by the name-forced route is always False and never
                    # reaches ``artifact_is_usable``; only the whole-episode route's reuse check consults the
                    # Manifest) fails loud on the BLOCKED state: if an existing final cut cannot be compared, it must
                    # not turn the whole batch into a tool_error; instead each unit is recorded as blocked and handed
                    # back to the repair sidecar.
                    refused.append(
                        refused_ticket(
                            unit_id,
                            code=GenerationProblemCode.ARTIFACT_STATE_UNAVAILABLE,
                            detail=f"artifact state of unit {unit_id} is unreadable, skipping automatic regeneration",
                            action=GenerationAction.REPAIR_ARTIFACT_STATE,
                        )
                    )
                    manifest_blocked.append(unit_id)
                    continue
            if reusable:
                already_done.append(unit_id)
                state = _state_for(states, unit_id)
                builder.skip_unit(
                    unit_id,
                    artifact_key=state.artifact_key,
                    artifact_path=state.artifact_path,
                    artifact_status=state.status,
                )

        # Enqueueability is checked first: whether a TaskSpec can be built is the boundary of this batch's target set;
        # non-enqueueable units enter admission with their own issue codes, neither resolved nor silently dropped.
        specs, spec_refused = build_specs(units, [*already_done, *manifest_blocked])
        return project_dir, refused, specs, spec_refused

    project_dir, refused, specs, spec_refused = await asyncio.to_thread(scan_existing)
    buildable = {spec.resource_id for spec in specs}
    targets = [unit for unit in units if isinstance(unit, dict) and str(unit.get("unit_id") or "") in buildable]
    admission = await admit_reference_video_batch(
        project_name=call.project_name,
        project=project,
        project_path=project_dir,
        script=script,
        script_file=script_filename,
        units=targets,
        request_options=request_options,
        confirmed_request_durations=confirmed_request_durations,
        operation=operation,
        selection=selection,
        extra_tickets=[*refused, *spec_refused],
        user_id=call.caller.user_id,
        queue=call.services.queue,
        config_resolver=call.services.capabilities,
        currency_resolver=resolver,
    )
    if call.preview:
        return ReferenceGenerationPreview(admission)
    if not admission.admitted:
        return BatchAdmissionRefused(admission)
    projections = admission.projections()
    admission.record_blocked_units(builder, states=states)
    admitted = {ticket.unit_id: ticket for ticket in admission.tickets if ticket.admitted}
    specs = [spec for spec in specs if spec.resource_id in admitted]

    for spec in specs:
        unit_options = request_options_for_unit(request_options, spec.resource_id, confirmed_request_durations)
        spec.payload = {**(spec.payload or {}), "reference_request_options": unit_options.to_payload()}
        spec.advisory_provider_id = admitted[spec.resource_id].advisory_provider_id
        spec.unit_id = spec.resource_id
        spec.source = call.caller.task_source

    submitted = await submit_media_generation(
        scope=call.scope,
        caller=call.stop_on_failure_caller(),
        services=call.services,
        operation=operation,
        preflight=builder.build(),
        pending_ids=[spec.resource_id for spec in specs],
        specs=specs,
        states=states,
        admission={str(item["unit_id"]): item for item in projections},
    )
    if submitted.successes is None or submitted.failures is None:
        return ReferenceGenerationComplete(projections=projections, batch=submitted.batch)
    await asyncio.to_thread(
        record_batch_outcomes,
        builder,
        successes=submitted.successes,
        failures=submitted.failures,
        states=states,
        resolver=resolver,
        fallback_path=_reference_fallback_relpath,
    )
    return ReferenceGenerationComplete(projections=projections, batch=submitted.batch)


def _reference_episode(project: dict[str, Any], script: dict[str, Any], script_filename: str) -> int:
    """Episode number for reference-to-video: the bound identity first, falling back to inference from the script /
    file name.
    """

    return resolve_artifact_episode(
        project=project,
        script=script,
        script_filename=script_filename,
    )


async def _run_reference_batch(
    *,
    call: _VideoCall,
    project: dict[str, Any],
    script: dict[str, Any],
    script_filename: str,
    episode: int,
    units: list[Any],
    selection: GenerationSelectionMode,
    extra_tickets: list[UnitAdmissionTicket],
    reuse_existing: Callable[[ArtifactCurrencyResolver, dict[str, Any]], bool],
    request_options: ReferenceRequestOptions,
    confirmed_request_durations: Mapping[str, int],
    log: list[str],
    operation: str,
) -> ToolOutcome[Any]:
    """Shared finishing for reference-to-video: target state -> batch generation -> admission refusal or result
    response.

    ``reuse_existing`` takes the currency resolver and the unit, so the whole-episode route's reuse check and the
    named route's "never reuse" share the same seam.
    """

    def load_states() -> tuple[ArtifactCurrencyResolver, dict[str, GenerationTargetState]]:
        resolver = active_artifact_currency_resolver(call.project_path, project)
        return resolver, video_target_states(units, "unit_id", episode=episode, resolver=resolver)

    currency, states = await asyncio.to_thread(load_states)
    builder = GenerationResultBuilder(operation, selection)
    result = await _generate_reference_units(
        call=call,
        units=units,
        builder=builder,
        states=states,
        resolver=currency,
        build_specs=lambda u, skip: _build_reference_specs(units=u, script_filename=script_filename, skip_ids=skip),
        project=project,
        script=script,
        script_filename=script_filename,
        request_options=request_options,
        confirmed_request_durations=confirmed_request_durations,
        operation=operation,
        selection=selection,
        extra_tickets=extra_tickets,
        reuse_existing=lambda unit: reuse_existing(currency, unit),
    )
    if isinstance(result, ReferenceGenerationPreview):
        return _preview_outcome(result.admission, builder, log)
    if isinstance(result, BatchAdmissionRefused):
        return _batch_admission_response(result, log, builder, states)
    if call.caller.source == "mcp" and result.batch is not None:
        return generation_batch_submission_outcome(result.batch)
    batch = builder.build()
    return generation_result_outcome(
        batch,
        log,
        request_projections=result.projections,
        batch_id=result.batch.batch_id if result.batch is not None else None,
        **_sole_speech_admission(batch),
    )


async def _run_reference_episode(
    *,
    call: _VideoCall,
    script: dict[str, Any],
    script_filename: str,
    request_options: ReferenceRequestOptions,
    confirmed_request_durations: Mapping[str, int],
    log: list[str],
    operation: str,
) -> ToolOutcome[Any]:
    """Run reference_video-mode generation and format the tool response.

    All 4 video handlers fall through to whole-episode reference generation
    when ``_resolve_reference_route`` reports the episode branch; this captures
    the shared tail (resolve episode → generate units → header + log).
    """
    project = await asyncio.to_thread(call.projects.load_project, call.project_name)
    episode = _reference_episode(project, script, script_filename)
    units = script.get("video_units")
    if "video_units" in script and not isinstance(units, list):
        # The generation-mode gate only asks whether the key exists, not the value's type, so container validation
        # lands here: otherwise dirty values (dicts, strings produced by import / external edits) would be passed all
        # the way down to unit iteration and raise an untraceable TypeError.
        logger.debug("episode %d video_units has an invalid type: %s (%s)", episode, type(units).__name__, script_filename)
        raise ValueError(f"video_units of {describe_episode_for_agent(project, episode)} must be an array: {script_filename}")
    if not units:
        raise ValueError(f"video_units of {describe_episode_for_agent(project, episode)} is empty: {script_filename}")
    units, malformed = screen_script_entries(units, requested_ids=None)
    return await _run_reference_batch(
        call=call,
        project=project,
        script=script,
        script_filename=script_filename,
        episode=episode,
        units=units,
        selection=GenerationSelectionMode.MISSING_ONLY,
        extra_tickets=malformed,
        reuse_existing=lambda currency, unit: _batch_video_is_reusable(
            currency=currency,
            episode=episode,
            resource_id=str(unit.get("unit_id") or ""),
            artifact_path=get_generated_assets(unit).get("video_clip"),
        ),
        request_options=request_options,
        confirmed_request_durations=confirmed_request_durations,
        log=log,
        operation=operation,
    )


def _select_reference_units(
    script: dict[str, Any], unit_ids: list[str]
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Pick units by unit_id from ``video_units``.

    Returns ``(selected, unmatched_ids, duplicated_ids)``: nonexistent IDs are reported by the caller as blocked one
    by one, not silently dropped here, and they do not abort the remaining units; when a named ID appears more than
    once in the script it cannot be decided which to use, so it does not enter the target set and the caller refuses
    the whole batch, rather than quietly enqueueing and billing the first one.
    """
    indexed = script.get("video_units")
    by_id: dict[str, dict[str, Any]] = {}
    duplicated: set[str] = set()
    if isinstance(indexed, list):
        for unit in indexed:
            if isinstance(unit, dict) and isinstance(unit.get("unit_id"), str) and unit["unit_id"]:
                if unit["unit_id"] in by_id:
                    duplicated.add(unit["unit_id"])
                    continue
                by_id[unit["unit_id"]] = unit

    selected: list[dict[str, Any]] = []
    unmatched: list[str] = []
    named = list(dict.fromkeys(unit_ids))
    for unit_id in named:
        if unit_id in duplicated:
            continue
        unit = by_id.get(unit_id)
        if unit is None:
            unmatched.append(unit_id)
            continue
        selected.append(unit)
    return selected, unmatched, [unit_id for unit_id in named if unit_id in duplicated]


async def _run_reference_units(
    *,
    call: _VideoCall,
    script_filename: str,
    unit_ids: list[str],
    request_options: ReferenceRequestOptions,
    confirmed_request_durations: Mapping[str, int],
    log: list[str],
    operation: str,
    force: bool = True,
) -> ToolOutcome[Any]:
    """Generate named reference-to-video units; the unified entry reuses existing usable final cuts by default."""

    def load_inputs() -> tuple[dict[str, Any], dict[str, Any]]:
        return (
            call.projects.load_project(call.project_name),
            call.projects.load_script(call.project_name, script_filename),
        )

    project, script = await run_sync_transaction(load_inputs)
    episode = _reference_episode(project, script, script_filename)

    selected, unmatched, duplicated = _select_reference_units(script, unit_ids)
    if selected:
        action = "Regenerate (existing final cuts are overwritten)" if force else "Generate (usable final cuts are reused)"
        log.append(f"{action} {len(selected)} unit(s): {', '.join(u['unit_id'] for u in selected)}")

    unmatched_tickets = [
        refused_ticket(
            unit_id,
            code=GenerationProblemCode.UNIT_NOT_FOUND,
            detail=f"unit {unit_id} is not in video_units",
            action=GenerationAction.FIX_INPUT,
        )
        for unit_id in unmatched
    ]
    unmatched_tickets += [
        refused_ticket(
            unit_id,
            code=GenerationProblemCode.UNIT_REQUEST_INVALID,
            detail=f"unit {unit_id} appears more than once in the script",
            action=GenerationAction.FIX_INPUT,
        )
        for unit_id in duplicated
    ]

    return await _run_reference_batch(
        call=call,
        project=project,
        script=script,
        script_filename=script_filename,
        episode=episode,
        units=selected,
        selection=GenerationSelectionMode.EXPLICIT,
        extra_tickets=unmatched_tickets,
        reuse_existing=lambda currency, unit: (
            not force
            and _batch_video_is_reusable(
                currency=currency,
                episode=episode,
                resource_id=str(unit.get("unit_id") or ""),
                artifact_path=get_generated_assets(unit).get("video_clip"),
            )
        ),
        request_options=request_options,
        confirmed_request_durations=confirmed_request_durations,
        log=log,
        operation=operation,
    )


@dataclass(frozen=True)
class _VideoRequestContext:
    """Request prelude of the video tool: input projection, script and generation mode determination."""

    script_filename: str
    request_options: ReferenceRequestOptions
    confirmed_request_durations: dict[str, int]
    project_dir: Path
    script: dict[str, Any]
    reference_route: str | None


def _video_request_context(call: _VideoCall, request: GenerateVideosRequest) -> _VideoRequestContext:
    """Fold the input into this request's projection options, load the script, and decide which generation mode to use."""

    script = call.projects.load_script(call.project_name, request.script)
    return _VideoRequestContext(
        script_filename=request.script,
        request_options=_reference_request_options(request),
        confirmed_request_durations=dict(request.confirmed_request_durations or {}),
        project_dir=call.project_path,
        script=script,
        reference_route=_resolve_reference_route(call, script),
    )


@dataclass(frozen=True)
class _StoryboardScreening:
    """Target entries, ID field, skeleton kind and screening records for storyboard mode."""

    items: list[dict[str, Any]]
    id_field: str
    skeleton_kind: str
    refused: list[UnitAdmissionTicket]


def _screen_script_targets(
    script: dict[str, Any],
    *,
    requested_ids: Collection[str] | None,
) -> _StoryboardScreening:
    """Fetch shot entries and filter out dirty entries that cannot be targets.

    The skeleton kind is taken from the script's actual shape (the same determination as the generation-mode gate),
    so historical shapes within the family are not misjudged as parse failures by a kind inferred from the content
    mode.
    """

    items, id_field, _chars, _scenes, _props = get_storyboard_items(script)
    skeleton_kind = resolve_script_kind(script)
    items, screen_refused = screen_storyboard_items(items, id_field, requested_ids=requested_ids)
    return _StoryboardScreening(
        items=items,
        id_field=id_field,
        skeleton_kind=skeleton_kind,
        refused=screen_refused,
    )


@dataclass(frozen=True)
class _StoryboardContext:
    """Project-side context for storyboard mode: project, episode number and content mode."""

    project: dict[str, Any]
    episode: int
    content_mode: str


def _storyboard_context(call: _VideoCall, request: _VideoRequestContext) -> _StoryboardContext:
    project = call.projects.load_project(call.project_name)
    episode = resolve_artifact_episode(
        project=project,
        script=request.script,
        script_filename=request.script_filename,
    )
    return _StoryboardContext(
        project=project,
        episode=episode,
        content_mode=resolve_content_mode(request.script, project),
    )


@dataclass(frozen=True)
class _StoryboardBatch:
    """Batch context of one storyboard-mode request: target rules, admission identity and result builder.

    The four scopes differ in target set and submission method, but building TaskSpecs, whole-batch admission and
    recording per-target conclusions share one set of rules; centralizing them here means changing a check never
    updates only one of the entries.
    """

    call: _VideoCall
    request: _VideoRequestContext
    sb: _StoryboardContext
    screening: _StoryboardScreening
    resolver: ArtifactCurrencyResolver
    operation: str
    selection: GenerationSelectionMode
    builder: GenerationResultBuilder
    states: dict[str, GenerationTargetState]
    log: list[str]

    def result(self) -> ToolOutcome[Any]:
        """Fold the recorded per-target conclusions into a response; into a quote during pre-check."""

        if self.call.preview:
            return _preview_outcome(None, self.builder, self.log)
        return generation_result_outcome(self.builder.build(), self.log)

    async def build_specs(
        self,
        *,
        items: list[dict[str, Any]],
        skip_ids: list[str] | None,
    ) -> tuple[list[TaskSpec], list[UnitAdmissionTicket]]:
        """Build storyboard-mode TaskSpecs for this request's target entries."""

        voice_characters = await resolve_voice_context(self.sb.project, self.sb.content_mode)
        # Freshness of shot reference images and first/last frames is judged by file content, which is synchronous
        # file I/O and hashing
        return await asyncio.to_thread(
            build_storyboard_video_specs,
            items=items,
            id_field=self.screening.id_field,
            content_mode=self.sb.content_mode,
            skeleton_kind=self.screening.skeleton_kind,
            script_filename=self.request.script_filename,
            project_dir=self.request.project_dir,
            project=self.sb.project,
            episode=self.sb.episode,
            resolver=self.resolver,
            skip_ids=skip_ids,
            voice_characters=voice_characters,
        )

    def _record(self, successes: list[BatchTaskResult], failures: list[BatchTaskResult]) -> None:
        record_batch_outcomes(
            self.builder,
            successes=successes,
            failures=failures,
            states=self.states,
            resolver=self.resolver,
            fallback_path=_scene_fallback_relpath,
        )

    async def admit_and_submit(
        self,
        *,
        items: list[dict[str, Any]],
        specs: list[TaskSpec],
        extra_tickets: list[UnitAdmissionTicket],
    ) -> ToolOutcome[Any]:
        """Submit after whole-batch admission; if admission fails, relay the refusal with zero tasks enqueued; for
        pre-check, only quote.
        """

        items_by_id = {str(storyboard_item_id(item, self.screening.id_field) or ""): item for item in items}
        facts, end_frame_facts = (
            await storyboard_video_request_facts(
                self.sb.project,
                self.call.services.capabilities,
                has_end_frame=any(items_by_id[spec.resource_id].get("end_frame_image") for spec in specs),
            )
            if specs
            else (None, None)
        )
        admission = await _admit_storyboard_specs(
            call=self.call,
            project=self.sb.project,
            script=self.request.script,
            script_filename=self.request.script_filename,
            items=items,
            id_field=self.screening.id_field,
            specs=specs,
            operation=self.operation,
            selection=self.selection,
            extra_tickets=extra_tickets,
            video_request_facts=facts,
            end_frame_facts=end_frame_facts,
        )
        if self.call.preview:
            durations = {spec.resource_id: items_by_id[spec.resource_id].get("duration_seconds") for spec in specs}
            return _preview_outcome(
                admission,
                self.builder,
                self.log,
                storyboard_durations=durations,
                storyboard_costs=await quote_storyboard_video_units(
                    {key: end_frame_facts if items_by_id[key].get("end_frame_image") else facts for key in durations},
                    durations,
                    aspect_ratio=resolve_video_aspect_ratio(self.sb.project),
                ),
            )
        if not admission.admitted:
            return _batch_admission_response(BatchAdmissionRefused(admission), self.log, self.builder, self.states)

        for spec in specs:
            spec.unit_id = spec.resource_id
            spec.source = self.call.caller.task_source

        submitted = await submit_media_generation(
            scope=self.call.scope,
            caller=self.call.stop_on_failure_caller(),
            services=self.call.services,
            operation=self.operation,
            preflight=self.builder.build(),
            pending_ids=[spec.resource_id for spec in specs],
            specs=specs,
            states=self.states,
            admission={str(item["unit_id"]): item for item in admission.projections()},
        )
        if submitted.successes is None or submitted.failures is None:
            return generation_batch_submission_outcome(submitted.batch)
        await asyncio.to_thread(self._record, submitted.successes, submitted.failures)
        return generation_result_outcome(self.builder.build(), self.log, batch_id=submitted.batch.batch_id)


def _check_target_episode(call: _VideoCall, request: _VideoRequestContext, episode: int) -> None:
    """The episode ID named by the whole-episode selector must be the episode the script belongs to: naming the wrong
    episode must not spend money on the script's episode.
    """

    project = call.projects.load_project(call.project_name)
    actual_episode = resolve_artifact_episode(
        project=project,
        script=request.script,
        script_filename=request.script_filename,
    ) or ProjectManager.resolve_episode_from_script(request.script, request.script_filename)
    if episode != actual_episode:
        raise ValueError(f"target.episode_id={episode} does not match the script's episode ID {actual_episode}")


async def _generate_episode(call: _VideoCall, request: _VideoRequestContext, log: list[str]) -> ToolOutcome[Any]:
    script_filename = request.script_filename
    project_dir = request.project_dir

    if request.reference_route is not None:
        return await _run_reference_episode(
            call=call,
            script=request.script,
            script_filename=script_filename,
            request_options=request.request_options,
            confirmed_request_durations=request.confirmed_request_durations,
            log=log,
            operation=_OPERATION,
        )
    screening = _screen_script_targets(request.script, requested_ids=None)
    items, id_field, screen_refused = screening.items, screening.id_field, screening.refused
    sb = await asyncio.to_thread(_storyboard_context, call, request)
    episode = sb.episode
    if not items and not screen_refused:
        raise ValueError(f"the script of {describe_episode_for_agent(sb.project, episode)} is empty: {script_filename}")

    def load_states() -> tuple[ArtifactCurrencyResolver, dict[str, GenerationTargetState]]:
        resolver = active_artifact_currency_resolver(project_dir, sb.project)
        return resolver, video_target_states(items, id_field, episode=episode, resolver=resolver)

    currency, states = await asyncio.to_thread(load_states)
    # Whole-episode generation only fills in missing ones and never forces regeneration: still-usable old shots
    # (including stale and uploaded videos) are kept as-is.
    already_done = _missing_only_reusable_ids(states)
    builder = GenerationResultBuilder(_OPERATION, GenerationSelectionMode.MISSING_ONLY)
    batch = _StoryboardBatch(
        call=call,
        request=request,
        sb=sb,
        screening=screening,
        resolver=currency,
        operation=_OPERATION,
        selection=GenerationSelectionMode.MISSING_ONLY,
        builder=builder,
        states=states,
        log=log,
    )
    for done_id in already_done:
        state = _state_for(states, str(done_id))
        builder.skip(state)

    # A third state besides currency: the Manifest cannot read the shot's artifact state (BLOCKED); it can neither be
    # judged reusable (into already_done) nor safely treated as missing and enqueued, since unreadable does not mean
    # absent, and paying to regenerate might overwrite a shot that is actually still usable. The all scope, via
    # select_generation_targets, already folds this state into selection.unavailable; this is another hand-written leg
    # of the same check and must handle it in sync.
    already_done_set = set(already_done)
    blocked_states = [
        state
        for unit_id, state in states.items()
        if unit_id not in already_done_set and state.status == ArtifactStatus.BLOCKED
    ]
    blocked_ids = [state.unit_id for state in blocked_states]
    refused = artifact_state_tickets(blocked_states)
    refused.extend(screen_refused)

    specs, spec_refused = await batch.build_specs(
        items=items,
        skip_ids=[*already_done, *blocked_ids],
    )
    refused.extend(spec_refused)

    if not specs and not refused and not builder.recorded_ids:
        raise RuntimeError("no storyboard shots to generate")

    return await batch.admit_and_submit(
        items=items,
        specs=specs,
        extra_tickets=refused,
    )


async def _generate_all(call: _VideoCall, request: _VideoRequestContext, log: list[str]) -> ToolOutcome[Any]:
    script_filename = request.script_filename
    project_dir = request.project_dir

    if request.reference_route is not None:
        return await _run_reference_episode(
            call=call,
            script=request.script,
            script_filename=script_filename,
            request_options=request.request_options,
            confirmed_request_durations=request.confirmed_request_durations,
            log=log,
            operation=_OPERATION,
        )
    screening = _screen_script_targets(request.script, requested_ids=None)
    items, id_field, screen_refused = screening.items, screening.id_field, screening.refused
    sb = await asyncio.to_thread(_storyboard_context, call, request)

    def select_targets() -> tuple[ArtifactCurrencyResolver, dict[str, GenerationTargetState], GenerationSelection]:
        resolver = active_artifact_currency_resolver(project_dir, sb.project)
        states = video_target_states(items, id_field, episode=sb.episode, resolver=resolver)
        selection = select_observed_targets(states.values(), None)
        return resolver, states, selection

    currency, states, selection = await asyncio.to_thread(select_targets)
    # Targets whose artifact state is unreadable are reported by admission (folded into admission tickets) and not
    # recorded again in the result contract: recording the same unit twice would make the result builder fail loud.
    unavailable_tickets = artifact_state_tickets(selection.unavailable)
    builder = GenerationResultBuilder.from_selection(_OPERATION, replace(selection, unavailable=()))
    batch = _StoryboardBatch(
        call=call,
        request=request,
        sb=sb,
        screening=screening,
        resolver=currency,
        operation=_OPERATION,
        selection=GenerationSelectionMode.MISSING_ONLY,
        builder=builder,
        states=states,
        log=log,
    )
    if not selection.targets and not unavailable_tickets and not screen_refused:
        if call.preview:
            return batch.result()
        submitted = await submit_media_generation(
            scope=call.scope,
            caller=call.caller,
            services=call.services,
            operation=_OPERATION,
            preflight=builder.build(),
            pending_ids=[],
            specs=[],
            states=states,
        )
        if submitted.successes is None:
            return generation_batch_submission_outcome(submitted.batch)
        return generation_result_outcome(
            builder.build(),
            log,
            batch_id=submitted.batch.batch_id,
        )

    # Uses the same ID fallback rules as ``_video_target_states``: if an entry lacks ``id_field`` but has
    # ``scene_id``/``segment_id``, selection has already recorded it as a target by the fallback ID; recognizing only
    # ``id_field`` here would filter it out, so it would be in requested but never enqueued.
    target_id_set = set(selection.target_ids)
    pending = [item for item in items if str(storyboard_item_id(item, id_field) or "") in target_id_set]
    specs, refused = await batch.build_specs(items=pending, skip_ids=None)
    # Shots with an unreadable artifact state are excluded from targets by the target selection step, but they belong
    # to this request: if not brought into admission, the healthy shots of the same batch would be enqueued and billed
    # as usual, and this one would be silently skipped.
    refused.extend(unavailable_tickets)
    refused.extend(screen_refused)
    if not specs and not refused:
        return batch.result()

    return await batch.admit_and_submit(
        items=pending,
        specs=specs,
        extra_tickets=refused,
    )


async def _generate_selected(
    call: _VideoCall,
    request: _VideoRequestContext,
    log: list[str],
    *,
    scene_ids: list[str],
    force: bool,
) -> ToolOutcome[Any]:
    script_filename = request.script_filename
    project_dir = request.project_dir

    if request.reference_route is not None:
        return await _run_reference_units(
            call=call,
            script_filename=script_filename,
            unit_ids=scene_ids,
            request_options=request.request_options,
            confirmed_request_durations=request.confirmed_request_durations,
            log=log,
            operation=_OPERATION,
            force=force,
        )

    screening = _screen_script_targets(request.script, requested_ids=set(scene_ids))
    items, id_field, screen_refused = screening.items, screening.id_field, screening.refused
    sb = await asyncio.to_thread(_storyboard_context, call, request)
    episode = sb.episode

    items_by_id: dict[str, dict[str, Any]] = {}
    for item in items:
        # Build the index on the same "spellings that can address it": using the raw value directly as a key, list /
        # dict aliases in a dirty script would raise TypeError, and per-target conclusions would collapse into one
        # generic error.
        for alias in storyboard_item_aliases(item, id_field):
            items_by_id[alias] = item

    builder = GenerationResultBuilder(_OPERATION, GenerationSelectionMode.EXPLICIT)
    selected: list[dict[str, Any]] = []
    refused: list[UnitAdmissionTicket] = []
    seen_canonical: set[str] = set()
    # ``items_by_id`` indexes the same item by both ``id_field`` and ``scene_id``; if the caller lists both values in
    # ``scene_ids``, the same shot would be enqueued twice, so dedupe again by the canonical ``id_field``.
    screened_ids = {ticket.unit_id for ticket in screen_refused}
    for sid in scene_ids:
        if sid in screened_ids:
            # Screening already recorded a conclusion under this name; recording it again would hit the result
            # contract's uniqueness.
            continue
        if sid not in items_by_id:
            refused.append(
                refused_ticket(
                    sid,
                    code=GenerationProblemCode.UNIT_NOT_FOUND,
                    detail=f"storyboard shot '{sid}' does not exist",
                    action=GenerationAction.FIX_INPUT,
                )
            )
            continue
        item = items_by_id[sid]
        canonical = str(item.get(id_field, ""))
        if canonical and canonical in seen_canonical:
            continue
        seen_canonical.add(canonical)
        selected.append(item)
    if not selected and not refused and not screen_refused:
        if call.preview:
            return _preview_outcome(None, builder, log)
        return generation_result_outcome(builder.build(), log)

    def load_states() -> tuple[ArtifactCurrencyResolver, dict[str, GenerationTargetState]]:
        resolver = active_artifact_currency_resolver(project_dir, sb.project)
        return resolver, video_target_states(selected, id_field, episode=episode, resolver=resolver)

    currency, states = await asyncio.to_thread(load_states)
    already_done: list[str] = []
    if not force:
        already_done = list(dict.fromkeys(state.unit_id for state in states.values() if artifact_is_reusable(state)))
    for done_id in already_done:
        builder.skip(_state_for(states, str(done_id)))
    batch = _StoryboardBatch(
        call=call,
        request=request,
        sb=sb,
        screening=screening,
        resolver=currency,
        operation=_OPERATION,
        selection=GenerationSelectionMode.EXPLICIT,
        builder=builder,
        states=states,
        log=log,
    )

    specs, spec_refused = await batch.build_specs(items=selected, skip_ids=already_done)
    refused.extend(spec_refused)
    refused.extend(screen_refused)

    return await batch.admit_and_submit(
        items=selected,
        specs=specs,
        extra_tickets=refused,
    )


async def generate_videos(
    request: ToolRequest[GenerateVideosRequest],
    scope: ProjectScope,
    caller: CallerContext,
    services: Services,
) -> ToolOutcome[GenerationToolValue]:
    args = request.value
    call = _VideoCall(scope=scope, caller=caller, services=services, preview=args.preview)
    target = args.target
    log: list[str] = []
    try:
        context = await run_sync_transaction(_video_request_context, call, args)
        if isinstance(target, EpisodeTarget):
            await asyncio.to_thread(_check_target_episode, call, context, target.episode_id)
            return await _generate_episode(call, context, log)
        if isinstance(target, AllTarget):
            return await _generate_all(call, context, log)
        # Dedupe to avoid enqueueing the same ID twice; keep first-occurrence order for human-readable logs.
        scene_ids = normalize_requested_ids(target.ids, field="target.ids") or []
        return await _generate_selected(call, context, log, scene_ids=scene_ids, force=args.force)
    except SpeechAdmissionError as exc:
        return _speech_admission_error(_OPERATION, exc, log)
    except Exception as exc:
        return tool_error(_OPERATION, exc, log)


__all__ = [
    "AllTarget",
    "EpisodeTarget",
    "GenerateVideosRequest",
    "SceneTarget",
    "SelectedTarget",
    "generate_videos",
]
