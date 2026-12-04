"""
Generation API routes

Handles generation requests for storyboard images, videos, character images and clue images.
All generation requests are enqueued to GenerationQueue and executed asynchronously by GenerationWorker.

Error handling: route function bodies keep only the happy path. Domain exceptions (``lib.infra.api_errors``) and
lib-layer exceptions (``FileNotFoundError`` / ``ScriptEditError`` / ``TaskSpecValidationError`` / unexpected
exceptions) are mapped uniformly to HTTP responses and sanitized by the app-level exception handlers (see
``server/error_handlers.py``).
"""

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from lib.artifacts.artifact_activation import (
    active_artifact_currency_resolver,
    artifact_is_usable,
    resolve_artifact_episode,
    resolve_usable_episode_script_input,
    resolve_usable_storyboard_video_inputs,
)
from lib.artifacts.artifact_manifest import ArtifactKey
from lib.backends.image_errors import ImageCapabilityError
from lib.catalog.errors import ModelNotInCatalogError
from lib.artifacts.generation_input import asset_sheet_input, project_input_observation, storyboard_image_input
from lib.artifacts.video_visual_provenance import resolve_video_aspect_ratio
from lib.config.resolver import (
    VIDEO_MODEL_OVERRIDE_KEY,
    ConfigResolver,
    ImageBucketCapabilityError,
    NoAvailableProviderError,
    video_bucket_for_generation_mode,
)
from lib.generation.asset_admission import AssetTarget, idle_asset_write
from lib.generation.generation_queue import get_generation_queue
from lib.generation.generation_queue_client import TaskSpec
from lib.generation.video_request_facts import (
    VideoRequestFactsFailure,
    end_frame_duration_failure,
)
from lib.infra.api_errors import BadRequestError, ConflictError, NotFoundError, UnprocessableError
from lib.infra.async_thread import run_sync_transaction
from lib.infra.json_io import domain_error_on_value_error
from lib.infra.path_safety import safe_exists, safe_join
from lib.project.asset_derivatives import DERIVATIVE_TASK_TYPE, DerivativeSheetSource, resolve_derivative_sheet_source
from lib.project.asset_types import ASSET_SPECS, resolve_asset_key, validate_asset_name
from lib.project.project_change_hints import build_change_label, emit_project_change_batch, project_change_source
from lib.project.project_manager import get_project_manager, is_reference_video_project
from lib.script.script_editor import resolve_items
from lib.script.script_models import PENDING_AUTHORING_FIELD, get_generated_assets
from lib.script.script_skeleton import resolve_script_kind
from lib.script.storyboard_sequence import (
    EndFrameImageUnavailable,
    StoryboardImageUnavailable,
    find_storyboard_item,
    get_storyboard_items,
)
from lib.speech.narration_config import NarrationConfigError, TtsSynthesisSettings, tts_group_fields
from lib.speech.narration_delivery import canonical_narration_text
from lib.speech.speech_composition import SpeechMode, admit_script_unit
from lib.video_runtime.resolution import read_video_request_facts
from server.auth import CurrentUser
from server.client_identity import RequestClient
from server.i18n import Translator
from server.routers._validators import require_audio_switch_supported, require_video_bucket_capability
from server.services.admission.image_references import (
    active_storyboard_ids,
    check_asset_image_limit,
    check_storyboard_image_limit,
    planned_previous_storyboard_id,
    reference_image_limit,
)
from server.services.admission.cost_estimation import chosen_image_identity, quote_image_models, quote_video_request
from server.services.admission.reference_admission import require_admitted_storyboard_references
from server.services.tasks.derivative_sheet_tasks import build_derivative_sheet_instruction
from server.services.tasks.generation_context import AudioLaneRequest, resolve_generation_context
from server.services.tasks.image_edit_tasks import (
    EDITABLE_RESOURCE_TYPES,
    resolve_usable_image_edit_source,
)

logger = logging.getLogger(__name__)

router = APIRouter()


def _resolve_request_artifact_episode(
    project: dict,
    script: dict,
    script_file: str,
) -> int:
    """Validate the submitted script's live project binding before enqueue."""

    with domain_error_on_value_error(lambda _exc: BadRequestError("invalid_script_file", name=script_file)):
        return resolve_artifact_episode(
            project=project,
            script=script,
            script_filename=script_file,
        )


class GenerateStoryboardRequest(BaseModel):
    prompt: str | dict
    script_file: str
    # "provider/model" for this request only ("Generate with …"); None uses the configured image model
    image_model: str | None = Field(default=None, pattern=r"^[^/\s]+/\S.*$", max_length=200)


class ImageModelQuotesRequest(BaseModel):
    script_file: str
    models: list[str] = Field(max_length=60)


class GenerateAssetRequest(BaseModel):
    # "provider/model" for this request only ("Generate with …"); None uses the configured image model
    image_model: str | None = Field(default=None, pattern=r"^[^/\s]+/\S.*$", max_length=200)


class ImageLaneQuotesRequest(BaseModel):
    lane: Literal["t2i", "i2i"]
    reference_count: int = Field(default=0, ge=0, le=16)
    aspect_ratio: str = Field(default="16:9", max_length=16)
    models: list[str] = Field(default_factory=list, max_length=60)


class AssetModelQuotesRequest(BaseModel):
    models: list[str] = Field(default_factory=list, max_length=60)


def _asset_sheet_lane(project_name: str, asset_type: str, name: str) -> tuple[dict, str, int, str]:
    """The project, the asset sheet's image lane (i2i with reference images, else t2i), its reference count and
    canvas ratio, as the asset task will assemble them. Unknown asset → ``KeyError``."""
    pm_local = get_project_manager()
    project = pm_local.load_project(project_name)
    try:
        generation_input = asset_sheet_input(
            project,
            asset_type=asset_type,
            name=name,
            observation=project_input_observation(pm_local.get_project_path(project_name)),
        )
    except ValueError as exc:
        raise KeyError(name) from exc
    references = len(generation_input.references)
    return project, "i2i" if references else "t2i", references, generation_input.canvas_ratio


async def _chosen_image_model_payload(project: dict, lane: str, image_model: str) -> dict[str, object]:
    """The task payload for an image model chosen for one request ("Generate with …"), checked now through the
    generation gate: an unknown provider would otherwise fall back to the configured model, and a model the lane
    can't use would fail in the queue."""
    from lib.db import async_session_factory

    provider_id, _, model_id = image_model.partition("/")
    payload: dict[str, object] = {"image_provider": provider_id, "image_model": model_id}
    try:
        await chosen_image_identity(project, lane, provider_id, model_id, ConfigResolver(async_session_factory))
    except ModelNotInCatalogError:
        raise
    except ValueError as exc:
        raise BadRequestError("image_model_unavailable", model=image_model) from exc
    return payload


def _storyboard_image_lane(project_name: str, segment_id: str, script_file: str) -> tuple[dict, str, int, str]:
    """The project, the shot's image lane (i2i with reference images, else t2i), its reference count and canvas
    ratio, as the storyboard task will assemble them."""
    pm_local = get_project_manager()
    project = pm_local.load_project(project_name)
    project_path = pm_local.get_project_path(project_name)
    script = pm_local.load_script(project_name, script_file)
    script_input = resolve_usable_episode_script_input(
        project_path=project_path, project=project, script=script, script_filename=script_file
    )
    generation_input = storyboard_image_input(
        project,
        script,
        episode=script_input.episode,
        resource_id=segment_id,
        observation=project_input_observation(project_path),
    )
    references = len(generation_input.references)
    return project, "i2i" if references else "t2i", references, generation_input.canvas_ratio


class GenerateVideoRequest(BaseModel):
    # The narration delivery method is project config and does not affect the video request; the deleted per-request
    # delivery field is rejected as an unknown field.
    model_config = ConfigDict(extra="forbid")

    prompt: str | dict
    script_file: str
    duration_seconds: int | None = Field(default=None, gt=0)
    seed: int | None = None
    # "provider/model" for this request only ("Regenerate with …"); None uses the configured video model
    video_model: str | None = Field(default=None, pattern=r"^[^/\s]+/\S.*$", max_length=200)


class VideoModelQuotesRequest(BaseModel):
    script_file: str
    duration_seconds: int = Field(gt=0)
    models: list[str] = Field(max_length=60)


class GenerateTtsRequest(BaseModel):
    script_file: str


class GenerateVoiceSampleRequest(BaseModel):
    text: str
    voice: str


class ConfirmVoiceSampleRequest(BaseModel):
    task_id: str


class GenerateAuditionRequest(BaseModel):
    """An audition picture (YouReel G27): the caller's own prompt and inputs, never the asset's sheet.

    试镜图（YouReel G27）：调用方自己的提示词与输入，从不写资产图。"""

    prompt: str = Field(min_length=1, max_length=8000)
    # "provider/model" for this picture; None uses the project's configured image model
    image_model: str | None = Field(default=None, pattern=r"^[^/\s]+/\S.*$", max_length=200)
    aspect_ratio: str | None = Field(default=None, max_length=16)
    # the provider's size (e.g. "1K", "2K"); None uses the project's setting for the model
    image_size: str | None = Field(default=None, max_length=16)
    # project-relative paths, most important first; the model's limit trims the rest
    reference_images: list[str] = Field(default_factory=list, max_length=16)
    # YouReel calls (lib/reel_call): the model, endpoint and key come with the request; image_model is then ignored
    reel_call: dict | None = None


class GenerateAuditionVideoRequest(BaseModel):
    """An audition video (YouReel Director): the caller's own prompt, frames and settings, never a shot's video.
    The file is ``auditions/{audition_id}.mp4``; making one the shot's video is the client's next step (the shot
    upload route)."""

    prompt: str = Field(min_length=1, max_length=8000)
    # project-relative pictures (e.g. "storyboards/scene_E1S01.png", "auditions/a1.png"); an end image needs a start
    start_image: str | None = Field(default=None, max_length=500)
    end_image: str | None = Field(default=None, max_length=500)
    # project-relative pictures for a model that takes reference pictures (also edits: e.g. a look to apply), most
    # important first; the model's limit trims the rest
    reference_images: list[str] = Field(default_factory=list, max_length=16)
    # a video EDIT (e.g. Runware PixVerse Modify): a provider-side media reference for the clip to edit (Runware media
    # UUID or https URL), passed to the model as is; never a project path. With it the frames are optional and the
    # length may be None (the output has the input's length). YouReel calls only.
    input_video: str | None = Field(default=None, max_length=500)
    # None: the model's default length (8 s; in YouReel calls the nearest of the call's params.durations)
    duration_seconds: int | None = Field(default=None, ge=1, le=60)
    # None: the project's video aspect ratio
    aspect_ratio: str | None = Field(default=None, max_length=16)
    # None: the project's setting for the model (YouReel calls: the call's params.resolution)
    resolution: str | None = Field(default=None, max_length=16)
    # None: the project's audio setting
    generate_audio: bool | None = None
    # "provider/model" for this video; None uses the project's configured video model
    video_model: str | None = Field(default=None, pattern=r"^[^/\s]+/\S.*$", max_length=200)
    # YouReel calls (lib/reel_call, media "video"): model, endpoint and key come with the request; video_model is
    # then ignored
    reel_call: dict | None = None


class EditImageRequest(BaseModel):
    resource_type: str
    resource_id: str
    instruction: str
    script_file: str | None = None


@router.post("/projects/{project_name}/generate/storyboard/{segment_id}")
async def generate_storyboard(
    project_name: str,
    segment_id: str,
    req: GenerateStoryboardRequest,
    user: CurrentUser,
    client: RequestClient,
    _t: Translator,
):
    """
    提交分镜图生成任务到队列，立即返回 task_id。

    生成由 GenerationWorker 异步执行，状态通过 SSE 推送。
    """

    def _sync():
        pm_local = get_project_manager()
        project = pm_local.load_project(project_name)
        script = pm_local.load_script(project_name, req.script_file)
        episode = _resolve_request_artifact_episode(project, script, req.script_file)
        items, id_field, _, _, _ = get_storyboard_items(script)
        resolved = find_storyboard_item(items, id_field, segment_id)
        if resolved is None:
            raise NotFoundError("segment_not_found", id=segment_id)
        # The final script's prompt is the generation basis: refuse when the entry's prompt is pending generation; the
        # prompt in the request body cannot replace it.
        if resolved[0].get("image_prompt") is None:
            raise ConflictError("script_prompt_pending", segment_id=segment_id)
        require_admitted_storyboard_references(project, [resolved[0]])
        previous_id = planned_previous_storyboard_id(items, id_field, resolved[1])

        return project, script, episode, pm_local.get_project_path(project_name), previous_id

    project, script, episode, path, previous_id = await run_sync_transaction(_sync)
    queue = get_generation_queue()
    maximum, model = await reference_image_limit(project_name, project, path)
    if maximum is not None:
        planned_ids = await active_storyboard_ids(
            queue,
            project_name=project_name,
            resource_ids=[previous_id] if previous_id is not None else [],
            script_file=req.script_file,
            user_id=user.id,
        )

        def check_limit() -> None:
            current_script = (
                get_project_manager().load_script(project_name, req.script_file) if previous_id is not None else script
            )
            check_storyboard_image_limit(
                project,
                current_script,
                path,
                episode=episode,
                resource_id=segment_id,
                limit=(maximum, model),
                planned_ids=planned_ids,
            )

        try:
            await run_sync_transaction(check_limit)
        except ImageCapabilityError as exc:
            raise BadRequestError(exc.code, **exc.params).with_diagnostic(
                {"code": exc.code, "params": exc.params}
            ) from exc

    extra_payload: dict[str, object] | None = None
    if req.image_model:
        project, lane, _refs, _ratio = await run_sync_transaction(
            lambda: _storyboard_image_lane(project_name, segment_id, req.script_file)
        )
        extra_payload = await _chosen_image_model_payload(project, lane, req.image_model)

    # Structural validation + construction go through a single guard point (same source as SDK enqueueing, rules do
    # not fork); validation failure raises TaskSpecValidationError, mapped to 400 by the app-level handler
    spec = TaskSpec.from_request(
        task_type="storyboard",
        media_type="image",
        resource_id=segment_id,
        prompt=req.prompt,
        script_file=req.script_file,
        **({"extra_payload": extra_payload} if extra_payload else {}),
    )

    result = await queue.enqueue_task(
        project_name=project_name,
        task_type=spec.task_type,
        media_type=spec.media_type,
        resource_id=spec.resource_id,
        script_file=spec.script_file,
        payload=spec.payload,
        source=client,
        user_id=user.id,
    )

    return {
        "success": True,
        "task_id": result["task_id"],
        "deduped": result.get("deduped", False),
        "message": _t("storyboard_task_submitted", segment_id=segment_id),
    }


@router.post("/projects/{project_name}/generate/storyboard/{segment_id}/model-quotes")
async def quote_storyboard_image_models(project_name: str, segment_id: str, req: ImageModelQuotesRequest):
    """What generating this shot's storyboard image would cost with each of the given models ("Generate with …"),
    on the lane the task will use (image-to-image when the shot has reference images); plus the configured model."""
    from lib.db import async_session_factory

    project, lane, references, ratio = await run_sync_transaction(
        lambda: _storyboard_image_lane(project_name, segment_id, req.script_file)
    )
    resolver = ConfigResolver(async_session_factory)
    try:
        from lib.video_runtime.image_resolution import ImageRuntime

        configured, _ = await ImageRuntime(resolver).read_identity(project, lane)
        current: str | None = f"{configured.provider_id}/{configured.model_id}"
    except ValueError:  # includes the capability and catalogue errors
        current = None
    quotes = await quote_image_models(
        project,
        lane,
        req.models,
        aspect_ratio=ratio,
        reference_count=references,
        resolver=resolver,
        session_factory=async_session_factory,
    )
    return {"current": current, "lane": lane, "quotes": quotes}


# ==================== 视频生成 ====================


@router.post("/projects/{project_name}/generate/video/{segment_id}")
async def generate_video(
    project_name: str,
    segment_id: str,
    req: GenerateVideoRequest,
    user: CurrentUser,
    client: RequestClient,
    _t: Translator,
):
    """
    提交视频生成任务到队列，立即返回 task_id。

    需要先有分镜图作为起始帧。生成由 GenerationWorker 异步执行。

    仅服务分镜图生视频：参考生视频没有分镜图这一步，在此拒绝并指引换入口。
    """

    def _sync() -> tuple[dict, dict]:
        pm_local = get_project_manager()
        project = pm_local.load_project(project_name)
        project_path = pm_local.get_project_path(project_name)

        # The generation mode check comes before the storyboard image existence check: reference-to-video projects
        # have no storyboard image step, and would otherwise get the misleading guidance "please generate storyboard
        # images first". Storyboard images on disk that do not apply to the current mode do not take part in the check
        # even if they exist; the generation mode takes project.json as the single source of truth, ensuring request
        # execution and cost estimation use the same axis.
        if is_reference_video_project(project):
            raise ConflictError("video_route_is_reference_video")

        # Consistent with the worker: storyboard images only count via the explicit binding in
        # generated_assets.storyboard_image, not inferred from same-named files. Grid projects pointing to
        # scene_{id}_first.png still resolve normally.
        # Missing script (FileNotFoundError) / dirty script (corrupted shot array key, ScriptEditError) both fail
        # fast: must not silently degrade to the default path; when the default file happens to exist, the request
        # would "first return submitted successfully, then fail when the worker parses the script", breaking user
        # expectations. Both are mapped uniformly by the app-level handler to sanitized responses (404 / 400).
        script = pm_local.load_script(project_name, req.script_file)
        artifact_episode = _resolve_request_artifact_episode(project, script, req.script_file)
        items, id_field, _, _, _ = get_storyboard_items(script)
        resolved = find_storyboard_item(items, id_field, segment_id)
        if resolved is None:
            raise NotFoundError("segment_not_found", id=segment_id)
        require_admitted_storyboard_references(project, [resolved[0]])
        # At execution the worker generates from the script's current video_prompt; the request prompt in the enqueued
        # payload takes no part in execution; utterance admission is therefore based on the unit on disk.
        admission = admit_script_unit(resolve_script_kind(script), resolved[0])
        if not admission.allowed:
            raise HTTPException(status_code=409, detail=admission.to_dict())
        # Same as the storyboard image endpoint: pending generation is judged by the final script's video_prompt; the
        # prompt in the request body cannot replace it.
        if resolved[0].get(PENDING_AUTHORING_FIELD) is True or resolved[0].get("video_prompt") is None:
            raise ConflictError("script_prompt_pending", segment_id=segment_id)
        # Field values come from the script JSON on disk and are untrusted; path validation and the explicit binding
        # requirement after schema activation share the same resolver with the worker / current baseline rebuild.
        try:
            resolve_usable_storyboard_video_inputs(
                project_path=project_path,
                project=project,
                episode=artifact_episode,
                resource_id=segment_id,
                item=resolved[0],
            )
        except EndFrameImageUnavailable:
            raise BadRequestError("invalid_end_frame_image_path", segment_id=segment_id) from None
        except StoryboardImageUnavailable:
            raise BadRequestError("generate_storyboard_first", segment_id=segment_id) from None
        except ValueError:
            raise BadRequestError("invalid_storyboard_image_path", segment_id=segment_id) from None
        return project, resolved[0]

    project, item = await run_sync_transaction(_sync)

    # Bucketing is evaluated by the project generation mode (docs/adr/0054), same source as the execution layer's lane
    # declaration, without hard-coding i2v a second time; the generation mode check above already blocks
    # reference-to-video, so for reachable projects this is always i2v. The resolve-gate pre-check lets missing
    # capabilities / dangling references return fix guidance at the submission entry, rather than an async failure in
    # the task panel.
    _video_bucket = video_bucket_for_generation_mode(project.get("generation_mode"))
    override = {VIDEO_MODEL_OVERRIDE_KEY: req.video_model} if req.video_model else None
    if override is None:
        await require_video_bucket_capability(project, _video_bucket)
        await require_audio_switch_supported(project, _video_bucket)
        if item.get("end_frame_image"):
            from lib.db import async_session_factory

            facts = await read_video_request_facts(
                project,
                route="storyboard",
                generation_type=_video_bucket,
                resolver=ConfigResolver(async_session_factory),
                uses_end_frame=True,
            )
            if isinstance(facts, VideoRequestFactsFailure):
                raise UnprocessableError(facts.code, **facts.parameters())
            duration = item.get("duration_seconds")
            if duration is None:
                duration = project.get("default_duration")
            if (failure := end_frame_duration_failure(facts, duration)) is not None:
                raise UnprocessableError(failure.code, **failure.parameters())
    else:
        # a chosen model goes through the same gate; the audio-switch check reads the configured model, so a
        # chosen model's audio form is checked by the worker
        # a chosen model goes through the same gate; the audio-switch and end-frame checks read the configured
        # model, so a chosen model's are checked by the worker
        await require_video_bucket_capability(project, _video_bucket, override)

    # Structural validation + construction go through a single guard point (same source as SDK enqueueing, rules do
    # not fork).
    # duration is a capability dimension, validated by the execution layer after provider resolution (see ADR-0001).
    extra_payload: dict[str, object] = {
        "seed": req.seed,
        "duration_seconds": req.duration_seconds,
    }
    if override is not None:
        extra_payload.update(override)
    spec = TaskSpec.from_request(
        task_type="video",
        media_type="video",
        resource_id=segment_id,
        prompt=req.prompt,
        script_file=req.script_file,
        extra_payload=extra_payload,
    )

    # Enqueue (the provider is resolved automatically by the service layer from config; callers need not pass it)
    result = await get_generation_queue().enqueue_task(
        project_name=project_name,
        task_type=spec.task_type,
        media_type=spec.media_type,
        resource_id=spec.resource_id,
        script_file=spec.script_file,
        payload=spec.payload,
        source=client,
        user_id=user.id,
    )

    return {
        "success": True,
        "task_id": result["task_id"],
        "deduped": result.get("deduped", False),
        "message": _t("video_task_submitted", segment_id=segment_id),
    }


@router.post("/projects/{project_name}/generate/video/{segment_id}/model-quotes")
async def quote_video_models(project_name: str, segment_id: str, req: VideoModelQuotesRequest):
    """What regenerating this shot's video would cost with each of the given models ("Regenerate with …").

    Per model: the price of a request of ``duration_seconds`` at the project's aspect ratio (None when unpriced),
    whether the model takes that duration, or the reason it can't run this task; plus the configured model.
    """
    from lib.db import async_session_factory
    from lib.generation.video_request_facts import VideoRequestCostFacts, VideoRequestFacts, snapshot_video_request_facts
    from lib.video_runtime.resolution import VideoRuntime

    project = await run_sync_transaction(lambda: get_project_manager().load_project(project_name))
    if is_reference_video_project(project):
        raise ConflictError("video_route_is_reference_video")
    bucket = video_bucket_for_generation_mode(project.get("generation_mode"))
    aspect_ratio = resolve_video_aspect_ratio(project)
    runtime = VideoRuntime(ConfigResolver(async_session_factory))
    try:
        configured = (await runtime.read_bucket(project, bucket)).snapshot
        current: str | None = f"{configured.provider_id}/{configured.model_id}"
    except ValueError:  # includes the capability and catalogue errors
        current = None

    quotes: dict[str, dict[str, object]] = {}
    for pair in dict.fromkeys(req.models):
        provider_id, _, model_id = pair.partition("/")
        if not provider_id or not model_id:
            continue
        try:
            read = await runtime.read_bucket(project, bucket, payload={VIDEO_MODEL_OVERRIDE_KEY: pair})
        except ValueError as exc:  # the model can't run this task (capability, catalogue, provider gone)
            quotes[pair] = {"unavailable": getattr(exc, "code", None) or "video_model_unavailable"}
            continue
        facts = snapshot_video_request_facts(
            read.snapshot, project, route="storyboard", generation_type=bucket, requested_audio=read.requested_audio
        )
        if not isinstance(facts, VideoRequestFacts):
            quotes[pair] = {"unavailable": facts.code}
            continue
        quote = await quote_video_request(
            VideoRequestCostFacts(facts, req.duration_seconds, aspect_ratio=aspect_ratio, has_first_frame=True),
            async_session_factory,
        )
        quotes[pair] = {
            "cost": quote.to_payload() if quote is not None else None,
            "duration_supported": facts.duration_endpoint_fixed or req.duration_seconds in facts.allowed_durations,
            "supported_durations": list(facts.allowed_durations),
        }
    return {"current": current, "quotes": quotes}


async def _require_audio_provider_configured(project: dict) -> str:
    """Return 400 immediately when no audio provider is configured, so the user sees a clear hint at the generation
    entry.

    Resolution failure (no global default and auto-resolve finds no ready audio provider) counts as not configured;
    runtime errors after successful resolution, such as an invalid credential, are left to the worker to surface in
    the task panel, consistent with image/video.
    Returns the resolved provider_id, reused directly when enqueueing, to avoid resolving again for every segment.
    """
    from lib.db import async_session_factory
    from lib.video_runtime.audio import AudioRuntime

    try:
        resolved = await AudioRuntime(ConfigResolver(async_session_factory)).read_identity(project)
    except ModelNotInCatalogError:
        # The referenced model is not in the provider list: let the app-level handler return a 400 asking to choose
        # another model (a ValueError subclass, must be caught before it)
        raise
    except NoAvailableProviderError as exc:
        raise BadRequestError("audio_default_model_not_set") from exc
    except ValueError as exc:
        raise BadRequestError("audio_provider_not_configured") from exc
    return resolved.provider_id


async def _require_project_tts(project: dict) -> TtsSynthesisSettings:
    """冻结当前项目生效的旁白执行组，单条与批量入队共用。"""

    try:
        from lib.db import async_session_factory

        return await ConfigResolver(async_session_factory).resolve_tts_synthesis_settings(project)
    except NarrationConfigError as exc:
        raise BadRequestError(exc.code) from exc


async def _enqueue_tts_segment(
    *,
    project_name: str,
    segment_id: str,
    script_file: str,
    user_id: str,
    settings: TtsSynthesisSettings,
    client: str,
) -> dict:
    spec = TaskSpec.from_request(
        task_type="tts",
        media_type="audio",
        resource_id=segment_id,
        script_file=script_file,
        extra_payload={"tts_settings": tts_group_fields(settings)},
    )

    queue = get_generation_queue()
    return await queue.enqueue_task(
        project_name=project_name,
        task_type=spec.task_type,
        media_type=spec.media_type,
        resource_id=spec.resource_id,
        script_file=spec.script_file,
        payload=spec.payload,
        source=client,
        user_id=user_id,
        provider_id=settings.provider_id,
    )


@router.post("/projects/{project_name}/generate/tts/{segment_id}")
async def generate_tts(
    project_name: str,
    segment_id: str,
    req: GenerateTtsRequest,
    user: CurrentUser,
    client: RequestClient,
    _t: Translator,
):
    """显式提交一个 narrator-owned unit 的旁白配音任务。"""

    def _sync() -> tuple[dict, dict]:
        pm_local = get_project_manager()
        _project = pm_local.load_project(project_name)
        script = pm_local.load_script(project_name, req.script_file)
        _resolve_request_artifact_episode(_project, script, req.script_file)
        items, id_field, kind = resolve_items(script)
        resolved = find_storyboard_item(items, id_field, segment_id)
        if resolved is None:
            raise NotFoundError("segment_not_found", id=segment_id)
        item = resolved[0]
        admission = admit_script_unit(kind, item)
        narration_text = canonical_narration_text(admission.preparation)
        if not admission.allowed:
            if not narration_text:
                raise BadRequestError("tts_narration_text_missing", segment_id=segment_id)
            raise HTTPException(status_code=409, detail=admission.to_dict())
        if admission.mode is not SpeechMode.NARRATOR_VOICEOVER or not narration_text:
            raise BadRequestError("tts_not_applicable", segment_id=segment_id)
        return _project, item

    project, _segment = await run_sync_transaction(_sync)

    settings = await _require_project_tts(project)

    result = await _enqueue_tts_segment(
        project_name=project_name,
        segment_id=segment_id,
        script_file=req.script_file,
        user_id=user.id,
        settings=settings,
        client=client,
    )

    return {
        "success": True,
        "task_id": result["task_id"],
        "deduped": result.get("deduped", False),
        "message": _t("tts_task_submitted", segment_id=segment_id),
    }


@router.post("/projects/{project_name}/generate/tts")
async def generate_tts_batch(
    project_name: str,
    req: GenerateTtsRequest,
    user: CurrentUser,
    client: RequestClient,
    _t: Translator,
):
    """批量提交旁白配音任务：只入队缺少 narration_audio 的 narrator-owned 单元。"""

    def _sync() -> tuple[dict, list[str]]:
        pm_local = get_project_manager()
        _project = pm_local.load_project(project_name)
        script = pm_local.load_script(project_name, req.script_file)
        items, id_field, kind = resolve_items(script)
        episode = _resolve_request_artifact_episode(_project, script, req.script_file)
        currency = active_artifact_currency_resolver(pm_local.get_project_path(project_name), _project)
        missing: list[str] = []
        for item in items:
            admission = admit_script_unit(kind, item)
            if not admission.allowed or admission.mode is not SpeechMode.NARRATOR_VOICEOVER:
                continue
            if not canonical_narration_text(admission.preparation):
                continue
            seg_id = item.get(id_field)
            if seg_id and not artifact_is_usable(
                currency,
                ArtifactKey.episode_audio(episode, str(seg_id)),
                get_generated_assets(item).get("narration_audio"),
            ):
                missing.append(str(seg_id))
        return _project, missing

    project, missing_ids = await run_sync_transaction(_sync)
    settings = await _require_project_tts(project)

    if not missing_ids:
        return {
            "success": True,
            "task_ids": [],
            "task_ids_by_segment": {},
            "deduped": False,
            "message": _t("tts_batch_none_missing"),
        }

    task_ids: list[str] = []
    # Give each segment its own task row: the caller's optimistic occupancy markers must each wait on their own; using
    # the whole batch list would make every segment wait until the whole batch is saved; skipped segments are not in
    # the mapping, and the caller uses that to not mark them.
    task_ids_by_segment: dict[str, str] = {}
    deduped_flags: list[bool] = []
    for seg_id in missing_ids:
        result = await _enqueue_tts_segment(
            project_name=project_name,
            segment_id=seg_id,
            script_file=req.script_file,
            user_id=user.id,
            settings=settings,
            client=client,
        )
        task_ids.append(result["task_id"])
        task_ids_by_segment[seg_id] = result["task_id"]
        deduped_flags.append(bool(result.get("deduped", False)))

    message = _t("tts_batch_submitted", count=len(task_ids)) if task_ids else _t("tts_batch_none_missing")
    # Batch semantics: only counts as deduped when every enqueue hit an existing task (no new task created this time)
    return {
        "success": True,
        "task_ids": task_ids,
        "task_ids_by_segment": task_ids_by_segment,
        "deduped": bool(task_ids) and all(deduped_flags),
        "message": message,
    }


# Rough guard on preview text length (same value as the frontend VOICE_SAMPLE_TEXT_MAX_LENGTH). Reference audio must
# be 2-10 seconds, and "how many characters synthesize to how many seconds" varies with language and voice and cannot
# be determined exactly before submission; this only blocks certain failures and needless billing caused by pasting a
# whole passage, while the real duration check still happens in the execution layer after saving.
VOICE_SAMPLE_TEXT_MAX_LENGTH = 200


@router.get("/projects/{project_name}/audio-backend/voices")
async def get_audio_backend_voices(project_name: str, _t: Translator):
    """返回当前项目实际生效的 audio backend 音色枚举，供 TTS 试听弹窗选择音色。

    未配置任何 audio 供应商时返回 configured=false + 空列表，不 400——前端据此禁用
    生成入口而非报错，与角色卡「audio_backend 未配置该入口不可用」的口径一致。
    """
    project = await asyncio.to_thread(get_project_manager().load_project, project_name)
    try:
        await _require_audio_provider_configured(project)
    except BadRequestError:
        return {"configured": False, "provider_id": None, "model": None, "voices": []}

    ctx = await resolve_generation_context(
        project_name,
        None,
        project=project,
        audio=AudioLaneRequest(),
    )
    audio = ctx.audio
    # For providers carrying descriptive text, such as DashScope, the backend's VoiceOption.label stores a lib/i18n
    # translation key (not literal text), rendered by this layer in the request locale; for providers without
    # description info whose label equals the id anyway (e.g. OpenAI), _t() returns the original string unchanged when
    # no key is found, with no side effects.
    return {
        "configured": True,
        "provider_id": audio.provider_model.provider_id,
        "model": audio.backend_model,
        "voices": [{"id": v.id, "label": _t(v.label)} for v in audio.voices],
    }


@router.post("/projects/{project_name}/characters/{name}/voice-sample")
async def generate_character_voice_sample(
    project_name: str,
    name: str,
    req: GenerateVoiceSampleRequest,
    user: CurrentUser,
    client: RequestClient,
    _t: Translator,
):
    """提交角色 TTS 试听样本生成任务：文本/音色显式传入，不落回全局旁白配置。

    生成产物是预览件，仅在 confirm 端点被显式提升为角色 reference_audio；本端点
    只负责入队，走既有 audio 生成通道（并发/限速/记账与旁白配音完全同一套）。
    """
    text = req.text.strip()
    voice = req.voice.strip()
    if not text:
        raise BadRequestError("prompt_text_empty")
    if len(text) > VOICE_SAMPLE_TEXT_MAX_LENGTH:
        raise BadRequestError("voice_sample_text_too_long", max_length=VOICE_SAMPLE_TEXT_MAX_LENGTH)
    if not voice:
        raise BadRequestError("voice_sample_voice_required")

    def _sync() -> tuple[dict, str]:
        pm_local = get_project_manager()
        project = pm_local.load_project(project_name)
        try:
            char_name = validate_asset_name(name)
        except ValueError as exc:
            raise BadRequestError("asset_invalid_name", name=name) from exc
        if resolve_asset_key(project.get("characters"), char_name) is None:
            raise NotFoundError("character_not_found", name=char_name)
        return project, char_name

    project, char_name = await asyncio.to_thread(_sync)
    provider_id = await _require_audio_provider_configured(project)

    spec = TaskSpec.from_request(
        task_type="voice_sample",
        media_type="audio",
        resource_id=char_name,
        prompt=text,
        extra_payload={"voice": voice},
        source=client,
    )
    queue = get_generation_queue()
    result = await queue.enqueue_task(
        project_name=project_name,
        task_type=spec.task_type,
        media_type=spec.media_type,
        resource_id=spec.resource_id,
        payload=spec.payload,
        source=client,
        user_id=user.id,
        provider_id=provider_id,
    )
    return {
        "success": True,
        "task_id": result["task_id"],
        "deduped": result.get("deduped", False),
        "message": _t("voice_sample_task_submitted", name=char_name),
    }


@router.post("/projects/{project_name}/characters/{name}/voice-sample/confirm")
async def confirm_character_voice_sample(
    project_name: str,
    name: str,
    req: ConfirmVoiceSampleRequest,
    _t: Translator,
):
    """把已生成、已试听的 TTS 样本提升为角色 reference_audio；不确认不落资产。

    只信一个 task_id 指向的 voice_sample 任务结果，不接受客户端直传文件路径——
    产物已在执行层过一遍与上传同口径的格式/时长/大小校验（见
    ``execute_character_voice_sample_task``），此处只做「任务确属本角色、已成功」
    的归属校验后原样落盘，不重复校验。
    """
    try:
        char_name = validate_asset_name(name)
    except ValueError as exc:
        raise BadRequestError("asset_invalid_name", name=name) from exc
    queue = get_generation_queue()
    task = await queue.get_task(req.task_id)
    if (
        task is None
        or task.get("project_name") != project_name
        or task.get("task_type") != "voice_sample"
        or task.get("resource_id") != char_name
    ):
        raise NotFoundError("task_not_found", id=req.task_id)
    if task.get("status") != "succeeded":
        raise BadRequestError("voice_sample_not_ready")

    result = task.get("result") or {}
    sample_rel = result.get("file_path")
    if not isinstance(sample_rel, str) or not sample_rel:
        raise BadRequestError("voice_sample_not_ready")

    def _sync() -> dict:
        pm_local = get_project_manager()
        project_dir = pm_local.get_project_path(project_name)
        if not safe_exists(project_dir, sample_rel):
            raise NotFoundError("voice_sample_file_missing")
        sample_abs = safe_join(project_dir, sample_rel)
        content = sample_abs.read_bytes()

        filename = f"{char_name}.wav"
        ref_audio_rel = f"characters/refs_audio/{filename}"
        target_path = project_dir / ref_audio_rel
        try:
            with project_change_source("webui"):
                pm_local.install_character_reference_audio(project_name, char_name, ref_audio_rel, content)
        except KeyError as exc:
            raise NotFoundError("character_not_found", name=char_name) from exc

        # The target file name is fixed as {char_name}.wav: when confirming again after regeneration, the
        # reference_audio field value is unchanged (the same path string), so the field-level diff of project.json
        # detects no change and does not broadcast a refresh event automatically, but the saved bytes have really been
        # replaced. Explicitly send a character:updated event carrying the new mtime fingerprint, so other clients
        # with this project open can cache-bust the audio file too, instead of only syncing by chance on the next
        # unrelated project refresh.
        try:
            emit_project_change_batch(
                project_name,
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
                source="webui",
            )
        except Exception:
            logger.exception(
                "Failed to send the preview sample confirmation project event project=%s character=%s",
                project_name,
                char_name,
            )

        return {"path": ref_audio_rel}

    async with idle_asset_write(project_name, AssetTarget("character", char_name, "voice")):
        saved = await run_sync_transaction(_sync)
    return {
        "success": True,
        "path": saved["path"],
        "url": f"/api/v1/files/{project_name}/{saved['path']}",
    }


_ASSET_GENERATE_I18N: dict[str, dict[str, str]] = {
    "character": {"not_found": "character_not_found", "submitted": "character_task_submitted"},
    "scene": {"not_found": "project_scene_not_found", "submitted": "scene_task_submitted"},
    "prop": {"not_found": "prop_not_found", "submitted": "prop_task_submitted"},
    "product": {"not_found": "product_not_found", "submitted": "product_task_submitted"},
}


async def _check_asset_limit(
    project_name: str, project: dict, asset_type: str, name: str, owner: str | None = None
) -> None:
    path = await asyncio.to_thread(get_project_manager().get_project_path, project_name)
    limit = await reference_image_limit(project_name, project, path)
    try:
        await asyncio.to_thread(check_asset_image_limit, project, path, asset_type, name, owner=owner, limit=limit)
    except ImageCapabilityError as exc:
        raise BadRequestError(exc.code, **exc.params).with_diagnostic({"code": exc.code, "params": exc.params}) from exc


async def _enqueue_asset_generation(
    *,
    asset_type: str,
    project_name: str,
    resource_name: str,
    user_id: str,
    client: str,
    _t: Translator,
    image_model: str | None = None,
) -> dict:
    """Shared enqueue logic for sheet generation of project-level assets (character / scene / prop / product).

    The request body has no prompt: the description is taken only from the entry stored in the project, re-read from
    the project state at execution time.
    """
    spec = ASSET_SPECS[asset_type]
    keys = _ASSET_GENERATE_I18N[asset_type]

    def _sync() -> tuple[dict, str]:
        project = get_project_manager().load_project(project_name)
        # Existing keys may be NFD; resolve existence via the coordinate system and take the real saved key; malformed
        # buckets that are non-dict / explicit null are treated as empty buckets by resolve_asset_key
        resolved = resolve_asset_key(project.get(spec.bucket_key), resource_name)
        if resolved is None:
            raise NotFoundError(keys["not_found"], name=resource_name)
        entry = project[spec.bucket_key][resolved]
        description = entry.get("description") if isinstance(entry, dict) else None
        if not isinstance(description, str) or not description.strip():
            raise BadRequestError("asset_description_required", name=resolved)
        return project, resolved

    project, resource_key = await asyncio.to_thread(_sync)
    if asset_type in {"product", "character"}:
        await _check_asset_limit(project_name, project, asset_type, resource_key)

    extra_payload: dict[str, object] | None = None
    if image_model:
        # a model chosen for this request ("Generate with …"), checked against the lane the task will use
        try:
            project, lane, _refs, _ratio = await asyncio.to_thread(
                _asset_sheet_lane, project_name, asset_type, resource_key
            )
        except KeyError as exc:
            raise NotFoundError(keys["not_found"], name=resource_name) from exc
        extra_payload = await _chosen_image_model_payload(project, lane, image_model)

    task_spec = TaskSpec.from_request(
        task_type=asset_type,
        media_type="image",
        resource_id=resource_key,
        **({"extra_payload": extra_payload} if extra_payload else {}),
    )

    queue = get_generation_queue()
    result = await queue.enqueue_task(
        project_name=project_name,
        task_type=task_spec.task_type,
        media_type=task_spec.media_type,
        resource_id=task_spec.resource_id,
        payload=task_spec.payload,
        source=client,
        user_id=user_id,
    )

    return {
        "success": True,
        "task_id": result["task_id"],
        "deduped": result.get("deduped", False),
        "message": _t(keys["submitted"], name=resource_name),
    }


@router.post("/projects/{project_name}/generate/character/{char_name}")
async def generate_character(
    project_name: str,
    char_name: str,
    user: CurrentUser,
    client: RequestClient,
    _t: Translator,
    req: GenerateAssetRequest | None = None,
):
    """提交角色资产图生成任务到队列，立即返回 task_id。"""
    return await _enqueue_asset_generation(
        asset_type="character",
        project_name=project_name,
        resource_name=char_name,
        user_id=user.id,
        client=client,
        _t=_t,
        image_model=req.image_model if req else None,
    )


@router.post("/projects/{project_name}/generate/character/{char_name}/derivatives/{derivative_name}")
async def generate_character_derivative(
    project_name: str,
    char_name: str,
    derivative_name: str,
    user: CurrentUser,
    client: RequestClient,
    _t: Translator,
    req: GenerateAssetRequest | None = None,
):
    """提交角色衍生资产图生成任务到队列，立即返回 task_id。

    衍生图是对本体资产图的一次编辑，指令由衍生自己的外观变化描述加固定守卫构成，请求体
    因此没有 prompt——入队与执行都按当次的项目状态取，避免两侧各持一份指令。本体没有
    资产图、或衍生还没写变化描述时在此拒绝，不建任务。
    """

    def _sync() -> tuple[dict, DerivativeSheetSource]:
        project = get_project_manager().load_project(project_name)
        return project, resolve_derivative_sheet_source(project, char_name, derivative_name)

    try:
        project, source = await asyncio.to_thread(_sync)
    except KeyError as exc:
        raise NotFoundError("character_not_found", name=char_name) from exc

    await _check_asset_limit(project_name, project, "character", source.derivative_key, source.owner_key)
    provider_id = await _require_i2i_image_provider_configured(project)
    # a model chosen for this request ("Generate with …"): a derivative is an image edit, so the i2i lane
    extra_payload = (
        await _chosen_image_model_payload(project, "i2i", req.image_model) if req and req.image_model else None
    )
    if extra_payload:
        provider_id = str(extra_payload["image_provider"])

    spec = TaskSpec.from_request(
        task_type=DERIVATIVE_TASK_TYPE,
        media_type="image",
        resource_id=source.target.artifact_id,
        prompt=build_derivative_sheet_instruction(source.description),
        **({"extra_payload": extra_payload} if extra_payload else {}),
    )
    result = await get_generation_queue().enqueue_task(
        project_name=project_name,
        task_type=spec.task_type,
        media_type=spec.media_type,
        resource_id=spec.resource_id,
        payload=spec.payload,
        source=client,
        user_id=user.id,
        provider_id=provider_id,
    )
    return {
        "success": True,
        "task_id": result["task_id"],
        "deduped": result.get("deduped", False),
        "message": _t("derivative_task_submitted", name=source.target.derivative_key),
    }


@router.post("/projects/{project_name}/generate/scene/{scene_name}")
async def generate_scene(
    project_name: str,
    scene_name: str,
    user: CurrentUser,
    client: RequestClient,
    _t: Translator,
    req: GenerateAssetRequest | None = None,
):
    """提交场景资产图生成任务到队列，立即返回 task_id。"""
    return await _enqueue_asset_generation(
        asset_type="scene",
        project_name=project_name,
        resource_name=scene_name,
        user_id=user.id,
        client=client,
        _t=_t,
        image_model=req.image_model if req else None,
    )


@router.post("/projects/{project_name}/generate/prop/{prop_name}")
async def generate_prop(
    project_name: str,
    prop_name: str,
    user: CurrentUser,
    client: RequestClient,
    _t: Translator,
    req: GenerateAssetRequest | None = None,
):
    """提交道具资产图生成任务到队列，立即返回 task_id。"""
    return await _enqueue_asset_generation(
        asset_type="prop",
        project_name=project_name,
        resource_name=prop_name,
        user_id=user.id,
        client=client,
        _t=_t,
        image_model=req.image_model if req else None,
    )


@router.post("/projects/{project_name}/generate/product/{product_name}")
async def generate_product(
    project_name: str,
    product_name: str,
    user: CurrentUser,
    client: RequestClient,
    _t: Translator,
    req: GenerateAssetRequest | None = None,
):
    """提交商品标准参考图（product sheet）生成任务到队列，立即返回 task_id。"""
    return await _enqueue_asset_generation(
        asset_type="product",
        project_name=project_name,
        resource_name=product_name,
        user_id=user.id,
        client=client,
        _t=_t,
        image_model=req.image_model if req else None,
    )


@router.post("/projects/{project_name}/generate/audition/{audition_id}")
async def generate_audition(
    project_name: str,
    audition_id: str,
    req: GenerateAuditionRequest,
    user: CurrentUser,
    client: RequestClient,
):
    """Queue one audition picture (YouReel G27) and return its task_id at once.

    The picture is ``auditions/{audition_id}.png`` (a new version each time); the asset's sheet, description and
    references are untouched.

    把一张试镜图（YouReel G27）入队，立即返回 task_id。图为 ``auditions/{audition_id}.png``（每次一个新版本）；
    资产图、描述与参考图不动。"""
    from server.services.tasks.audition_tasks import AUDITION_ID, AUDITION_TASK_TYPE, resolve_audition_references

    if not AUDITION_ID.match(audition_id):
        raise BadRequestError("audition_id_invalid", id=audition_id)
    prompt = req.prompt.strip()
    if not prompt:
        raise BadRequestError("audition_prompt_required")

    def _sync() -> dict:
        pm_local = get_project_manager()
        project = pm_local.load_project(project_name)
        try:
            resolve_audition_references(pm_local.get_project_path(project_name), req.reference_images)
        except ValueError as exc:
            raise BadRequestError("audition_reference_invalid", detail=str(exc)) from exc
        return project

    project = await asyncio.to_thread(_sync)
    payload: dict[str, object] = {"prompt": prompt, "reference_images": list(req.reference_images)}
    if req.aspect_ratio:
        payload["aspect_ratio"] = req.aspect_ratio
    if req.image_size:
        payload["image_size"] = req.image_size
    provider_id: str | None = None
    if req.reel_call is not None:
        from lib.reel_call import YOUREEL_PROVIDER, ReelCallError, parse_call

        try:
            parse_call(req.reel_call, media="image")
        except ReelCallError as exc:
            raise BadRequestError("reel_call_invalid", detail=str(exc)) from exc
        payload["reel_call"] = req.reel_call
        provider_id = YOUREEL_PROVIDER   # queued under its own lane; the worker builds the backend from the call
    elif req.image_model:
        payload.update(
            await _chosen_image_model_payload(project, "i2i" if req.reference_images else "t2i", req.image_model)
        )
    result = await get_generation_queue().enqueue_task(
        project_name=project_name,
        task_type=AUDITION_TASK_TYPE,
        media_type="image",
        resource_id=audition_id,
        payload=payload,
        source=client,
        user_id=user.id,
        provider_id=provider_id,
    )
    return {
        "success": True,
        "task_id": result["task_id"],
        "deduped": result.get("deduped", False),
        "file_path": f"auditions/{audition_id}.png",
    }


async def _chosen_video_model_payload(project: dict, bucket: str | None, video_model: str) -> dict[str, object]:
    """The task payload for a video model chosen for one audition video, checked now through the generation gate
    (an unknown provider would otherwise fall back to the configured model)."""
    from lib.db import async_session_factory

    from lib.video_runtime.resolution import VideoRuntime

    payload: dict[str, object] = {VIDEO_MODEL_OVERRIDE_KEY: video_model}
    try:
        snapshot = (
            await VideoRuntime(ConfigResolver(async_session_factory)).read_bucket(project, bucket, payload=payload)
        ).snapshot
    except ModelNotInCatalogError:
        raise
    except ValueError as exc:
        raise BadRequestError("video_model_unavailable", model=video_model) from exc
    if f"{snapshot.provider_id}/{snapshot.model_id}" != video_model:
        raise BadRequestError("video_model_unavailable", model=video_model)
    return payload


@router.post("/projects/{project_name}/generate/audition-video/{audition_id}")
async def generate_audition_video(
    project_name: str,
    audition_id: str,
    req: GenerateAuditionVideoRequest,
    user: CurrentUser,
    client: RequestClient,
):
    """Queue one audition video (YouReel Director) and return its task_id at once.

    The video is ``auditions/{audition_id}.mp4`` (a new version each time); the shot's video, the script and the
    manifest are untouched."""
    from server.services.tasks.audition_tasks import (
        AUDITION_ID,
        AUDITION_VIDEO_TASK_TYPE,
        is_input_video_reference,
        resolve_audition_frame,
        resolve_audition_references,
    )

    if not AUDITION_ID.match(audition_id):
        raise BadRequestError("audition_id_invalid", id=audition_id)
    prompt = req.prompt.strip()
    if not prompt:
        raise BadRequestError("audition_prompt_required")
    if req.end_image and not req.start_image:
        raise BadRequestError("audition_reference_invalid", detail="an end image needs a start image")
    input_video = (req.input_video or "").strip() or None
    if input_video is not None:
        if not is_input_video_reference(input_video):
            raise BadRequestError("audition_reference_invalid", detail="input_video must be a media UUID or an https URL")
        if req.reel_call is None:
            # only a YouReel call's declarative definition can carry the clip; a studio model would silently ignore it
            raise BadRequestError("audition_reference_invalid", detail="input_video needs a reel_call")

    def _sync() -> dict:
        pm_local = get_project_manager()
        project = pm_local.load_project(project_name)
        project_path = pm_local.get_project_path(project_name)
        try:
            resolve_audition_frame(project_path, req.start_image, "start image")
            resolve_audition_frame(project_path, req.end_image, "end image")
            resolve_audition_references(project_path, req.reference_images)
        except ValueError as exc:
            raise BadRequestError("audition_reference_invalid", detail=str(exc)) from exc
        return project

    project = await asyncio.to_thread(_sync)
    payload: dict[str, object] = {"prompt": prompt}
    for key in ("start_image", "end_image", "duration_seconds", "aspect_ratio", "resolution", "generate_audio"):
        value = getattr(req, key)
        if value is not None and value != "":
            payload[key] = value
    if req.reference_images:
        payload["reference_images"] = list(req.reference_images)
    if input_video is not None:
        payload["input_video"] = input_video
    provider_id: str | None = None
    if req.reel_call is not None:
        from lib.reel_call import YOUREEL_PROVIDER, ReelCallError, parse_call

        try:
            parse_call(req.reel_call, media="video")
        except ReelCallError as exc:
            raise BadRequestError("reel_call_invalid", detail=str(exc)) from exc
        payload["reel_call"] = req.reel_call
        provider_id = YOUREEL_PROVIDER   # queued under its own lane; the worker builds the backend from the call
    elif req.video_model:
        payload.update(
            await _chosen_video_model_payload(
                project,
                "i2v" if req.start_image else ("r2v" if req.reference_images else None),
                req.video_model,
            )
        )
    result = await get_generation_queue().enqueue_task(
        project_name=project_name,
        task_type=AUDITION_VIDEO_TASK_TYPE,
        media_type="video",
        resource_id=audition_id,
        payload=payload,
        source=client,
        user_id=user.id,
        provider_id=provider_id,
    )
    return {
        "success": True,
        "task_id": result["task_id"],
        "deduped": result.get("deduped", False),
        "file_path": f"auditions/{audition_id}.mp4",
    }


@router.post("/projects/{project_name}/generate/image/model-quotes")
async def quote_image_lane_models(project_name: str, req: ImageLaneQuotesRequest):
    """The configured image model of a lane and what one image costs with it (and with each given model), for a
    request the caller describes (e.g. a character derivative: image-to-image with one reference, the owner sheet)."""
    from lib.db import async_session_factory

    project = await run_sync_transaction(lambda: get_project_manager().load_project(project_name))
    resolver = ConfigResolver(async_session_factory)
    try:
        configured = await resolver.resolve_image_backend(project, None, generation_type=req.lane)
        current: str | None = f"{configured.provider_id}/{configured.model_id}"
    except ValueError:  # includes the capability and catalogue errors
        current = None
    models = [*req.models, *([current] if current and current not in req.models else [])]
    quotes = await quote_image_models(
        project,
        req.lane,
        models,
        aspect_ratio=req.aspect_ratio,
        reference_count=req.reference_count,
        resolver=resolver,
        session_factory=async_session_factory,
    )
    return {"current": current, "lane": req.lane, "quotes": quotes}


@router.post("/projects/{project_name}/generate/{asset_type}/{name}/model-quotes")
async def quote_asset_sheet_models(project_name: str, asset_type: str, name: str, req: AssetModelQuotesRequest):
    """What generating this asset's sheet would cost with each of the given models ("Generate with …"), on the
    lane the task will use (image-to-image with reference images); plus the configured model."""
    from lib.db import async_session_factory

    if asset_type not in _ASSET_GENERATE_I18N:
        raise NotFoundError("resource_not_found")
    try:
        project, lane, references, ratio = await run_sync_transaction(
            lambda: _asset_sheet_lane(project_name, asset_type, name)
        )
    except KeyError as exc:
        raise NotFoundError(_ASSET_GENERATE_I18N[asset_type]["not_found"], name=name) from exc
    resolver = ConfigResolver(async_session_factory)
    try:
        from lib.video_runtime.image_resolution import ImageRuntime

        configured, _ = await ImageRuntime(resolver).read_identity(project, lane)
        current: str | None = f"{configured.provider_id}/{configured.model_id}"
    except ValueError:  # includes the capability and catalogue errors
        current = None
    quotes = await quote_image_models(
        project,
        lane,
        req.models,
        aspect_ratio=ratio,
        reference_count=references,
        resolver=resolver,
        session_factory=async_session_factory,
    )
    return {"current": current, "lane": lane, "quotes": quotes}


# ==================== 图片指令式编辑（image edit） ====================


async def _require_i2i_image_provider_configured(project: dict) -> str:
    """Return 400 immediately without creating a task when the project's i2i slot cannot resolve a usable provider.

    Image editing is always i2i and known at enqueue time (the only exception, see ``docs/adr/0001`` and "image
    editing" in GLOSSARY.md), so resolution is moved forward to enqueue; the capability gating in the execution
    layer's ``generate_image_async`` remains as a fallback.
    Returns the resolved provider_id, reused directly when enqueueing (rate-limit pool routing bills exactly against
    the i2i slot).
    """
    from lib.db import async_session_factory
    from lib.video_runtime.image_resolution import ImageRuntime

    try:
        snapshot = await ImageRuntime(ConfigResolver(async_session_factory)).read_bucket(project, "i2i")
    except ImageBucketCapabilityError as exc:
        raise BadRequestError(exc.code, **exc.params) from exc
    except ModelNotInCatalogError:
        # The referenced model is not in the provider list: let the app-level handler return a 400 asking to choose
        # another model (a ValueError subclass, must be caught before it)
        raise
    except ValueError as exc:
        raise BadRequestError("image_edit_i2i_unavailable") from exc
    return snapshot.provider_id


@router.post("/projects/{project_name}/edit/image")
async def edit_image(
    project_name: str,
    req: EditImageRequest,
    user: CurrentUser,
    client: RequestClient,
    _t: Translator,
):
    """提交图片指令式编辑任务到队列，立即返回 task_id。

    以当前图为唯一参考图、编辑指令为唯一 prompt 走 i2i；新图覆盖 current、旧图自动进
    版本历史，原 image_prompt 不回写（编辑语义见 ``docs/adr/0050``）。
    """
    if req.resource_type not in EDITABLE_RESOURCE_TYPES:
        raise BadRequestError("image_edit_resource_type_invalid", resource_type=req.resource_type)
    instruction = req.instruction.strip()
    if not instruction:
        raise BadRequestError("image_edit_instruction_required")
    is_storyboard = req.resource_type == "storyboard"
    script_file = req.script_file.strip() if req.script_file else None
    if is_storyboard and not script_file:
        raise BadRequestError("image_edit_script_file_required")

    def _sync() -> dict:
        pm_local = get_project_manager()
        project = pm_local.load_project(project_name)
        project_path = pm_local.get_project_path(project_name)
        script = pm_local.load_script(project_name, str(script_file)) if is_storyboard else None
        artifact_episode = None
        if script is not None:
            artifact_episode = _resolve_request_artifact_episode(project, script, str(script_file))
        try:
            source = resolve_usable_image_edit_source(
                project=project,
                project_path=project_path,
                resource_type=req.resource_type,
                resource_id=req.resource_id,
                script=script,
                artifact_episode=artifact_episode,
                resolver=active_artifact_currency_resolver(project_path, project),
            )
        except KeyError as exc:
            if is_storyboard:
                raise NotFoundError("segment_not_found", id=req.resource_id) from exc
            if req.resource_type == DERIVATIVE_TASK_TYPE:
                raise NotFoundError("asset_derivative_not_found", name=req.resource_id) from exc
            raise NotFoundError(_ASSET_GENERATE_I18N[req.resource_type]["not_found"], name=req.resource_id) from exc
        if source is None:
            raise BadRequestError("image_edit_no_current_image", id=req.resource_id)
        return project

    project = await run_sync_transaction(_sync)

    provider_id = await _require_i2i_image_provider_configured(project)

    # Structural validation + construction go through a single guard point (same source as SDK enqueueing, rules do
    # not fork)
    spec = TaskSpec.from_request(
        task_type="image_edit",
        media_type="image",
        resource_id=req.resource_id,
        prompt=instruction,
        script_file=script_file if is_storyboard else None,
        extra_payload={"resource_type": req.resource_type},
    )

    queue = get_generation_queue()
    result = await queue.enqueue_task(
        project_name=project_name,
        task_type=spec.task_type,
        media_type=spec.media_type,
        resource_id=spec.resource_id,
        script_file=spec.script_file,
        # image_edit shares the same task_type across the four asset types + storyboard, and resource_id namespaces
        # are not mutually exclusive (a character and a prop may share a name); include it in the dedup key to avoid
        # misjudging tasks of different types as duplicates.
        resource_type=req.resource_type,
        payload=spec.payload,
        source=client,
        user_id=user.id,
        provider_id=provider_id,
    )

    return {
        "success": True,
        "task_id": result["task_id"],
        "deduped": result.get("deduped", False),
        "message": _t("image_edit_task_submitted", id=req.resource_id),
    }
