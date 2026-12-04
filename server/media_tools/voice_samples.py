"""Two-step character voice sample tools: generate a preview candidate (Step 1) and confirm it as the reference audio (Step 2).

The two steps are strictly separate:
- ``generate_character_voice_sample`` only submits a ``voice_sample`` TTS preview task and returns ``task_id``,
    never rewrites ``project.json`` or binds ``reference_audio``;
- ``confirm_character_voice_sample``, only with the ``task_id`` of a succeeded ``voice_sample`` task of the same project and character,
    writes the preview audio through ``idle_asset_write`` as the character's ``reference_audio``.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from lib.catalog.errors import ModelNotInCatalogError
from lib.config.resolver import NoAvailableProviderError
from lib.generation.asset_admission import AssetResourceBusy, AssetTarget, idle_asset_write
from lib.generation.generation_queue import ActiveTaskRequestConflict
from lib.generation.generation_queue_client import TaskSpec
from lib.i18n import _ as i18n_message
from lib.infra.async_thread import run_sync_transaction
from lib.infra.path_safety import safe_exists, safe_join
from lib.project.asset_types import resolve_asset_key, validate_asset_name
from lib.project.project_change_hints import build_change_label, emit_project_change_batch, project_change_source
from lib.video_runtime.audio import AudioRuntime
from server.media_tools.context import tool_error, tool_problem
from server.tool_runtime import (
    CallerContext,
    ProjectScope,
    Services,
    ToolOutcome,
    ToolRequest,
    model_not_in_catalog_problem,
)

VOICE_SAMPLE_TEXT_MAX_LENGTH = 200


class GenerateCharacterVoiceSampleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    character_name: str = Field(min_length=1, description="目标角色名")
    voice: str = Field(
        min_length=1,
        description="音色 ID（可先调用 get_model_capabilities(media_type='audio') 查询当前音频模型可用音色）",
    )
    text: str = Field(
        min_length=1,
        max_length=VOICE_SAMPLE_TEXT_MAX_LENGTH,
        description=f"试听台词文本（1-{VOICE_SAMPLE_TEXT_MAX_LENGTH} 字符）",
    )


class GenerateCharacterVoiceSampleResult(BaseModel):
    character_name: str
    task_id: str
    voice: str
    text: str
    deduped: bool = False
    confirmed: bool = False


class ConfirmCharacterVoiceSampleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    character_name: str = Field(min_length=1, description="目标角色名")
    task_id: str = Field(
        min_length=1,
        description="已成功完成的 voice_sample 候选任务 ID（由 generate_character_voice_sample 返回）",
    )


class ConfirmCharacterVoiceSampleResult(BaseModel):
    character_name: str
    task_id: str
    reference_audio: str


async def generate_character_voice_sample(
    request: ToolRequest[GenerateCharacterVoiceSampleRequest],
    scope: ProjectScope,
    caller: CallerContext,
    services: Services,
) -> ToolOutcome[GenerateCharacterVoiceSampleResult]:
    value = request.value
    text = value.text.strip()
    voice = value.voice.strip()
    if not text:
        return tool_problem("The preview line text must not be empty", code="prompt_text_empty")
    if len(text) > VOICE_SAMPLE_TEXT_MAX_LENGTH:
        return tool_problem(
            f"The preview line text is too long (at most {VOICE_SAMPLE_TEXT_MAX_LENGTH} characters)",
            code="voice_sample_text_too_long",
            params={"max_length": VOICE_SAMPLE_TEXT_MAX_LENGTH},
        )
    if not voice:
        return tool_problem(
            "The voice ID must not be empty; call get_model_capabilities(media_type='audio') first to see the available voices",
            code="voice_sample_voice_required",
            action="get_model_capabilities",
        )

    def _load() -> tuple[dict[str, Any], str]:
        project = services.projects.load_project(scope.project_name)
        char_name = validate_asset_name(value.character_name)
        canonical = resolve_asset_key(project.get("characters"), char_name)
        if canonical is None:
            raise KeyError(char_name)
        return project, canonical

    try:
        project, char_name = await asyncio.to_thread(_load)
    except ValueError:
        return tool_problem(f"Invalid character name: {value.character_name!r}", code="asset_invalid_name")
    except KeyError:
        return tool_problem(
            f"Character '{value.character_name}' does not exist; call get_project_content first to check the character name",
            code="character_not_found",
            action="get_project_content",
            params={"character_name": value.character_name},
        )
    except FileNotFoundError as exc:
        return tool_problem(f"Project not found or no project.json: {exc}", code="project_not_found")
    except Exception as exc:
        return tool_error("generate_character_voice_sample", exc)

    try:
        resolved = await AudioRuntime(services.capabilities).read_identity(project)
        provider_id = resolved.provider_id
    except ModelNotInCatalogError as exc:
        return ToolOutcome(problem=model_not_in_catalog_problem(exc))
    except NoAvailableProviderError:
        return tool_problem(
            "No default audio model is configured, so a character voice sample cannot be generated; configure an audio provider and default model in the global settings",
            code="audio_default_model_not_set",
        )
    except ValueError:
        return tool_problem(
            "No usable audio provider is configured, so a character voice sample cannot be generated",
            code="audio_provider_not_configured",
        )
    except Exception as exc:
        return tool_error("generate_character_voice_sample", exc)

    try:
        spec = TaskSpec.from_request(
            task_type="voice_sample",
            media_type="audio",
            resource_id=char_name,
            prompt=text,
            extra_payload={"voice": voice},
            source="agent",
        )
        enqueued = await services.queue.enqueue_task(
            project_name=scope.project_name,
            task_type=spec.task_type,
            media_type=spec.media_type,
            resource_id=spec.resource_id,
            payload=spec.payload,
            source="agent",
            user_id=caller.user_id,
            provider_id=provider_id,
        )
    except ActiveTaskRequestConflict as exc:
        return tool_problem(
            f"Character '{char_name}' already has a voice sample task with a different voice or line in progress ({exc.existing_task_id}); wait for it to finish or cancel it, then try again",
            code="active_task_request_conflict",
            action="wait_for_task",
            params={"character_name": char_name, "existing_task_id": exc.existing_task_id},
        )
    except Exception as exc:
        return tool_error("generate_character_voice_sample", exc)

    return ToolOutcome(
        value=GenerateCharacterVoiceSampleResult(
            character_name=char_name,
            task_id=str(enqueued["task_id"]),
            voice=voice,
            text=text,
            deduped=bool(enqueued.get("deduped", False)),
            confirmed=False,
        )
    )


async def confirm_character_voice_sample(
    request: ToolRequest[ConfirmCharacterVoiceSampleRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[ConfirmCharacterVoiceSampleResult]:
    value = request.value
    try:
        requested_name = validate_asset_name(value.character_name)
    except ValueError:
        return tool_problem(f"Invalid character name: {value.character_name!r}", code="asset_invalid_name")

    def _resolve_char_name() -> str:
        project = services.projects.load_project(scope.project_name)
        canonical = resolve_asset_key(project.get("characters"), requested_name)
        if canonical is None:
            raise KeyError(requested_name)
        return canonical

    try:
        char_name = await asyncio.to_thread(_resolve_char_name)
    except KeyError:
        return tool_problem(
            f"Character '{value.character_name}' does not exist; call get_project_content first to check the character name",
            code="character_not_found",
            action="get_project_content",
            params={"character_name": value.character_name},
        )
    except FileNotFoundError as exc:
        return tool_problem(f"Project not found or no project.json: {exc}", code="project_not_found")
    except Exception as exc:
        return tool_error("confirm_character_voice_sample", exc)

    try:
        task = await services.queue.get_task(value.task_id)
    except Exception as exc:
        return tool_error("confirm_character_voice_sample", exc)

    if (
        task is None
        or task.get("project_name") != scope.project_name
        or task.get("task_type") != "voice_sample"
        or task.get("resource_id") != char_name
    ):
        return tool_problem(
            f"No voice sample task {value.task_id!r} found for character '{char_name}' of the current project",
            code="task_not_found",
            params={"character_name": char_name, "task_id": value.task_id},
        )
    if task.get("status") != "succeeded":
        return tool_problem(
            f"Voice sample task {value.task_id!r} is in state {task.get('status')!r} and has not finished generating; it cannot be confirmed",
            code="voice_sample_not_ready",
            params={"task_id": value.task_id, "status": task.get("status")},
        )

    result = task.get("result") or {}
    sample_rel = result.get("file_path")
    if not isinstance(sample_rel, str) or not sample_rel:
        return tool_problem(
            f"Voice sample task {value.task_id!r} has no output path; it cannot be confirmed",
            code="voice_sample_not_ready",
            params={"task_id": value.task_id},
        )

    def _install() -> str:
        project_dir = services.projects.get_project_path(scope.project_name)
        if not safe_exists(project_dir, sample_rel):
            raise FileNotFoundError(sample_rel)
        sample_abs = safe_join(project_dir, sample_rel)
        content = sample_abs.read_bytes()
        ref_audio_rel = f"characters/refs_audio/{char_name}.wav"
        target_path = project_dir / ref_audio_rel
        with project_change_source("worker"):
            services.projects.install_character_reference_audio(
                scope.project_name,
                char_name,
                ref_audio_rel,
                content,
            )
        with contextlib.suppress(Exception):
            emit_project_change_batch(
                scope.project_name,
                [
                    {
                        "entity_type": "character",
                        "action": "updated",
                        "entity_id": char_name,
                        **build_change_label("character_reference_audio", id=char_name),
                        "focus": None,
                        "important": False,
                        "asset_fingerprints": {ref_audio_rel: target_path.stat().st_mtime_ns},
                    }
                ],
                source="worker",
            )
        return ref_audio_rel

    try:
        async with idle_asset_write(
            scope.project_name,
            AssetTarget("character", char_name, "voice"),
            session_factory=services.sessions,
        ):
            ref_audio_rel = await run_sync_transaction(_install)
    except FileNotFoundError:
        return tool_problem(
            f"The voice sample output file does not exist ({sample_rel}); generate a new candidate sample",
            code="voice_sample_file_missing",
            action="generate_character_voice_sample",
            params={"task_id": value.task_id},
        )
    except KeyError:
        return tool_problem(f"Character '{char_name}' does not exist", code="character_not_found")
    except AssetResourceBusy as exc:
        return tool_problem(i18n_message(exc.key), code=exc.key)
    except Exception as exc:
        return tool_error("confirm_character_voice_sample", exc)

    return ToolOutcome(
        value=ConfirmCharacterVoiceSampleResult(
            character_name=char_name,
            task_id=value.task_id,
            reference_audio=ref_audio_rel,
        )
    )


def generate_character_voice_sample_summary(value: GenerateCharacterVoiceSampleResult) -> str:
    return (
        f"Submitted a voice sample candidate task for character '{value.character_name}' (task_id={value.task_id}, voice={value.voice}); "
        "the character's reference audio is not bound yet; after the preview is approved, call confirm_character_voice_sample to adopt it."
    )


def confirm_character_voice_sample_summary(value: ConfirmCharacterVoiceSampleResult) -> str:
    return f"✅ Confirmed the voice sample of task {value.task_id} as the reference audio of character '{value.character_name}' ({value.reference_audio})"


__all__ = [
    "VOICE_SAMPLE_TEXT_MAX_LENGTH",
    "ConfirmCharacterVoiceSampleRequest",
    "ConfirmCharacterVoiceSampleResult",
    "GenerateCharacterVoiceSampleRequest",
    "GenerateCharacterVoiceSampleResult",
    "confirm_character_voice_sample",
    "confirm_character_voice_sample_summary",
    "generate_character_voice_sample",
    "generate_character_voice_sample_summary",
]
