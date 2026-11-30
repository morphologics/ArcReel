"""Host-neutral tool for narration audio (TTS) generation.

The tool's return text is agent-facing (no i18n); the display name is registered in ``ARCREEL_MCP_TOOL_IDS`` with
all three languages.

The missing-only selection only serves this entry point, where the user explicitly asks for narration audio: video
requests with post-production voiceover do not go through here, and on that path missing TTS is neither filled in
automatically nor counted as a workflow gap.

Host-neutral tool for narration audio (TTS) generation.
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from lib.artifacts.artifact_activation import (
    ArtifactCurrencyResolver,
    active_artifact_currency_resolver,
    resolve_artifact_episode,
)
from lib.artifacts.artifact_manifest import ArtifactKey
from lib.catalog.errors import ModelNotInCatalogError
from lib.generation.generation_queue_client import TaskSpec
from lib.generation.generation_result import (
    GenerationAction,
    GenerationCandidate,
    GenerationProblem,
    GenerationProblemCode,
    GenerationResultBuilder,
    GenerationSelection,
    normalize_requested_ids,
    record_batch_outcomes,
    select_generation_targets,
)
from lib.i18n import _ as i18n_message
from lib.infra.api_errors import UnprocessableError
from lib.infra.async_thread import run_sync_transaction
from lib.project.resource_paths import resource_relative_path
from lib.script.script_editor import resolve_items
from lib.script.script_models import get_generated_assets, resolve_content_mode
from lib.script.script_skeleton import ensure_route_skeleton
from lib.speech.narration_config import NarrationConfigError, tts_group_fields
from lib.speech.narration_delivery import canonical_narration_text
from lib.speech.speech_composition import SpeechAdmission, SpeechMode, admit_script_unit
from server.media_tools.context import (
    GenerationToolValue,
    RequestedIds,
    ScriptFilename,
    generation_batch_submission_outcome,
    generation_result_outcome,
    tool_error,
    tool_problem,
)
from server.tool_runtime import (
    CallerContext,
    ProjectScope,
    Services,
    ToolOutcome,
    ToolRequest,
    model_not_in_catalog_problem,
    submit_media_generation,
)

_OPERATION = "generate_narration_audio"

_NARRATION_CONFIG_DETAILS = {
    "narration_delivery_post_production": (
        "the project's narration delivery is post-production dubbing, so ArcReel does not generate narration audio; if the user wants TTS narration, ask them to switch to TTS in the project settings"
    ),
    "narration_tts_model_required": "TTS narration is selected but no TTS model is set; ask the user to pick one in project settings",
    "narration_tts_voice_required": "TTS narration is selected but no narrator voice is set; ask the user to set one in project settings",
    "narration_tts_speed_invalid": "the narration speed is invalid; ask the user to fix or clear it in project settings",
}


def _tts_admission_problem(admission: SpeechAdmission) -> GenerationProblem | None:
    """Classify why one unit cannot receive narrator TTS, if it cannot."""

    if not admission.allowed:
        first = admission.problems[0]
        return GenerationProblem(
            code=first.code.value,
            detail=f"unit {admission.unit_id} did not pass speech admission: {first.reason.value}",
            action=(
                GenerationAction.REPLAN_UNIT if first.action.value == "replan_unit" else GenerationAction.FIX_INPUT
            ),
            params={"speech_action": first.action.value},
        )
    if admission.mode is not SpeechMode.NARRATOR_VOICEOVER:
        return GenerationProblem(
            code="tts_not_applicable",
            detail=f"the speech of unit {admission.unit_id} is not narration, no TTS is produced",
            action=GenerationAction.NONE,
        )
    if not canonical_narration_text(admission.preparation):
        return GenerationProblem(
            code=GenerationProblemCode.UNIT_REQUEST_INVALID,
            detail=f"unit {admission.unit_id} has no narration text to synthesize",
            action=GenerationAction.FIX_INPUT,
        )
    return None


def _candidates(
    items: list[dict[str, Any]],
    id_field: str,
    kind: str,
    *,
    episode: int,
    resolver: ArtifactCurrencyResolver,
    explicit: bool,
) -> tuple[list[GenerationCandidate], dict[str, GenerationProblem]]:
    """Build the addressable TTS units plus the reasons some cannot be generated.

    Units whose speech is not narrator-owned are candidates only when the caller
    named them: a missing-only sweep must not present them as gaps.
    """

    candidates: list[GenerationCandidate] = []
    problems: dict[str, GenerationProblem] = {}
    for item in items:
        resource_id = item.get(id_field)
        if not isinstance(resource_id, str) or not resource_id:
            continue
        problem = _tts_admission_problem(admit_script_unit(kind, item))
        if problem is not None:
            if not explicit:
                continue
            problems[resource_id] = problem
        candidates.append(
            GenerationCandidate(
                unit_id=resource_id,
                artifact_key=ArtifactKey.episode_audio(episode, resource_id),
                artifact_path=get_generated_assets(item).get("narration_audio"),
            )
        )
    return candidates, problems


class GenerateNarrationAudioRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    script: ScriptFilename = Field(description="剧本纯文件名（不含目录），如 episode_1.json")
    segment_ids: RequestedIds | SkipJsonSchema[None] = Field(
        default=None,
        description="当前剧本骨架的单元 ID 列表；省略则只选缺旁白配音的 narrator 单元",
    )


async def generate_narration_audio(
    request: ToolRequest[GenerateNarrationAudioRequest],
    scope: ProjectScope,
    caller: CallerContext,
    services: Services,
) -> ToolOutcome[GenerationToolValue]:
    try:
        script_filename = request.value.script
        segment_ids = normalize_requested_ids(request.value.segment_ids, field="segment_ids")

        def load_inputs() -> tuple[dict[str, Any], dict[str, Any]]:
            return (
                services.projects.load_script(scope.project_name, script_filename),
                services.projects.load_project(scope.project_name),
            )

        script, project = await run_sync_transaction(load_inputs)
        try:
            settings = await services.capabilities.resolve_tts_synthesis_settings(project)
        except NarrationConfigError as exc:
            return tool_problem(_NARRATION_CONFIG_DETAILS[exc.code], code=exc.code)
        except ModelNotInCatalogError as exc:
            return ToolOutcome(problem=model_not_in_catalog_problem(exc))
        except UnprocessableError as exc:
            return tool_problem(i18n_message(exc.key, "zh", **exc.params), code=exc.key)
        content_mode = resolve_content_mode(script, project)
        ensure_route_skeleton(script, content_mode, project.get("generation_mode"))
        items, id_field, kind = resolve_items(script)
        if not items:
            raise ValueError("the script has no units to narrate")
        episode = (
            resolve_artifact_episode(
                project=project,
                script=script,
                script_filename=script_filename,
            )
            or 1
        )

        def select_targets() -> tuple[ArtifactCurrencyResolver, GenerationSelection, dict[str, GenerationProblem]]:
            # Building the artifact freshness checker and judging freshness by file content are both synchronous file
            # reads/writes and hashing
            resolver = active_artifact_currency_resolver(
                services.projects.get_project_path(scope.project_name), project
            )
            candidates, admission_problems = _candidates(
                items,
                id_field,
                kind,
                episode=episode,
                resolver=resolver,
                explicit=segment_ids is not None,
            )
            selection = select_generation_targets(
                candidates=candidates,
                requested_ids=segment_ids,
                resolver=resolver,
            )
            return resolver, selection, admission_problems

        resolver, selection, admission_problems = await asyncio.to_thread(select_targets)
        builder = GenerationResultBuilder.from_selection(_OPERATION, selection)

        targets = []
        for state in selection.targets:
            problem = admission_problems.get(state.unit_id)
            if problem is not None:
                builder.block(
                    state.unit_id,
                    problem=problem,
                    artifact_key=state.artifact_key,
                    artifact_path=state.artifact_path,
                    artifact_status=state.status,
                )
                continue
            targets.append(state)

        by_id = {state.unit_id: state for state in targets}
        specs = [
            TaskSpec.from_request(
                task_type="tts",
                media_type="audio",
                resource_id=state.unit_id,
                prompt=None,
                extra_payload={"tts_settings": tts_group_fields(settings)},
                script_file=script_filename,
                unit_id=state.unit_id,
                source=caller.task_source,
            )
            for state in targets
        ]

        submitted = await submit_media_generation(
            scope=scope,
            caller=caller,
            services=services,
            operation=_OPERATION,
            preflight=builder.build(),
            pending_ids=[state.unit_id for state in targets],
            specs=specs,
            states=by_id,
        )
        if submitted.successes is None or submitted.failures is None:
            return generation_batch_submission_outcome(submitted.batch)
        if specs:
            await asyncio.to_thread(
                record_batch_outcomes,
                builder,
                successes=submitted.successes,
                failures=submitted.failures,
                states=by_id,
                resolver=resolver,
                fallback_path=lambda rid: resource_relative_path("audio", rid),
            )

        return generation_result_outcome(builder.build(), batch_id=submitted.batch.batch_id)
    except Exception as exc:
        return tool_error(_OPERATION, exc)


__all__ = ["GenerateNarrationAudioRequest", "generate_narration_audio"]
