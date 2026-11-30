"""KlingVideoBackend — 可灵 Kling 视频生成后端（JWT 直连 / Bearer 中转双模式，异步轮询）。

走可灵原生视频端点：submit ``POST /v1/videos/{text2video|image2video}`` 取 ``data.task_id`` →
轮询 ``GET /v1/videos/{subpath}/{task_id}`` 至 ``task_status=succeed`` 取
``task_result.videos[0].url`` → 下载本地。复用 base.py 的 submit/poll/download helpers，
自包含异步状态机、不依赖 DashScope async 机制。

双模式（对齐 ``GeminiVideoBackend`` 的 ``backend_type`` 先例）：
- ``auth_mode="jwt"``（内置 provider）：接 access_key + secret_key，走 ``KlingJWTManager``，
  每次 HTTP 调用前检查过期、距过期 <60s 按需重签——异步渲染可能超单 token 寿命。
- ``auth_mode="bearer"``（自定义 endpoint）：接静态 api_key + base_url，旁路 JWT 管理器。

各视频模型接受哪些输入（文生视频、首尾帧、多图主体参考）记在模型条目上，与本通道的声明两侧求值（docs/adr/0104）。
音轨字段、尾帧的 pro 档限制由所选调用端点声明；请求档位与执行子路径决定本次生效值，
再与条目共同求值。多图主体子路径没有音轨字段，各端点均声明该路径无声。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

import httpx

from arcreel_catalog_core import CatalogEntry
from arcreel_market_core.video_backend_contract import (
    VideoAudioMode,
    VideoCapabilities,
    VideoCapabilityError,
    VideoGenerationRequest,
    VideoGenerationResult,
)
from lib.backends.artifact_download_guard import artifact_http_client
from lib.backends.backend_runtime import (
    ProviderJobIdPersistenceMixin,
    download_resumable_video,
    read_video_images,
    recording_poll,
    resume_expiry_gate,
)
from lib.backends.input_limits import excess_image_names
from lib.backends.kling_backend_base import KlingBackendBase
from lib.backends.kling_shared import (
    extract_kling_video_url,
)
from lib.backends.providers import PROVIDER_KLING
from lib.backends.transport_layer import TransportLayer
from lib.backends.video_backends.metering import video_usage
from lib.backends.video_backends.name_family import EntryBoundCapabilities
from lib.backends.video_capabilities import (
    VideoEndpointCapabilities,
    channel_projection,
    reference_image_limit,
)
from lib.billing.metering import Usage
from lib.capabilities.kernel import AudioProtocol, Endpoint, PathRestriction, RequestConditions

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "kling-v2-5-turbo"

_TEXT2VIDEO = "text2video"
_IMAGE2VIDEO = "image2video"
_MULTI_IMAGE2VIDEO = "multi-image2video"
_RESUMABLE_SUBPATHS = frozenset({_TEXT2VIDEO, _IMAGE2VIDEO, _MULTI_IMAGE2VIDEO})

# Reference image limit for multi-image subject (R2V), declared separately in the backend caps (read by both orchestration-layer trimming and generation-time defense).
# Conservative value: the official docs do not state this limit explicitly.
_R2V_MAX_REFERENCE_IMAGES = 4


@dataclass(frozen=True)
class KlingVideoEndpoint:
    """可灵调用端点随请求档位与子路径变化的请求形态（官方一手核实）。

    型号接受哪些输入（文生视频、尾帧、参考图）是模型事实，记在模型条目上，不在这张表里（docs/adr/0104）。
    这里只留随请求档位变化、无档位上下文时求不出来的部分。
    """

    # last_frame=True but only usable on the pro tier (official docs: first and end frames of kling-v2-5-turbo and
    # kling-v2-6 are both marked "pro only"); an image_tail request body submitted on the std tier
    # is accepted, but the end-frame constraint does not take effect — video_capabilities_for_tier narrows last_frame on
    # std/4k tiers by this bit, and _build_payload rejects image_tail accordingly instead of letting through a request the
    # caller thinks takes effect but is actually ignored; when the user has loosened the end frame, the user wins.
    last_frame_requires_pro: bool
    # Can produce in-video voices (the "joint audio-video output" column of the official capability map): v2-6 / v3 /
    # v3-omni ✅. This bit also decides whether the request body carries the audio switch sound — default is off on every
    # tier officially, and models without the capability do not send the field rather than sending "off" to suppress it.
    # The external audio track form (VideoCapabilities.audio_track) is projected from this bit by `_audio_track_for`; the
    # display layer and enqueue precheck read that, not this bit directly.
    generate_audio: bool
    # Audio only works at 1080P (official v2-6 text: "when generating video with audio, only 1080P is supported"). Kling
    # request bodies have no resolution field — the output tier is decided by mode alone, so the execution-time criterion
    # sits on mode (see `_effective_audio`).
    # The v3 line officially declares no resolution or tier restriction, hence False.
    audio_requires_1080p: bool


_UNRECOGNIZED_VIDEO_CAPS = KlingVideoEndpoint(
    last_frame_requires_pro=False,
    generate_audio=False,
    audio_requires_1080p=False,
)

KLING_PRO_SILENT = KlingVideoEndpoint(True, False, False)
KLING_PRO_AUDIO = KlingVideoEndpoint(True, True, True)
KLING_AUDIO = KlingVideoEndpoint(False, True, False)
KLING_SILENT = _UNRECOGNIZED_VIDEO_CAPS


# mode → output resolution tier (Kling official: std 720P, pro 1080P, the 4k tier is 4K).
_MODE_RESOLUTIONS = {"std": "720p", "pro": "1080p", "4k": "4k"}


def _valid_frames(images: list[Path] | None) -> list[Path]:
    """保留每个提供的槽位，由共享读取器报告无效路径。"""
    if not images:
        return []
    return [Path(img or "") for img in images]


def _has_start_image(request: VideoGenerationRequest) -> bool:
    start_image = request.start_image
    return start_image is not None


def _has_end_image(request: VideoGenerationRequest) -> bool:
    end_image = request.end_image
    return end_image is not None


def _subpath_for(request: VideoGenerationRequest) -> str:
    """Which subpath the request takes: reference images → multi-image subject; first frame → image-to-video; neither → text-to-video."""
    if _valid_frames(request.reference_images):
        return _MULTI_IMAGE2VIDEO
    return _IMAGE2VIDEO if _has_start_image(request) else _TEXT2VIDEO


def _encode_job_id(subpath: str, task_id: str, *, generate_audio: bool) -> str:
    """Encode the generation-type subpath + audio flag into the persisted job_id (``subpath:task_id:audio``).

    Kling's query endpoints are split by generation type (``GET /v1/videos/{text2video|image2video}/{id}``), and on a
    restart resume the request no longer has ``start_image`` to infer the subpath from — the subpath must be persisted
    with task_id, otherwise resuming an image2video task would query the text2video endpoint and not find the task.

    The audio flag (0/1) is persisted with task_id for the same reason: resume reuses the audio decision made at submit
    directly instead of recomputing it at resume time (config defaults / the request may have drifted), avoiding audio /
    silent billing drift.
    """
    return f"{subpath}:{task_id}:{1 if generate_audio else 0}"


def _decode_job_id(job_id: str) -> tuple[str, str, bool | None]:
    """Restore ``(subpath, task_id, audio flag)`` from the persisted job_id.

    ``subpath:task_id:audio`` (3 parts, audio is 0/1) carries the audio flag; ``subpath:task_id`` (2 parts) does not and
    returns None — the caller treats it as silent; without a known prefix fall back to text2video with the whole string
    as task_id.
    """
    parts = job_id.split(":")
    if len(parts) == 3 and parts[0] in _RESUMABLE_SUBPATHS and parts[2] in ("0", "1"):
        return parts[0], parts[1], parts[2] == "1"
    prefix, sep, rest = job_id.partition(":")
    if sep and prefix in _RESUMABLE_SUBPATHS:
        return prefix, rest, None
    return _TEXT2VIDEO, job_id, None


class KlingVideoBackend(
    VideoEndpointCapabilities, EntryBoundCapabilities, KlingBackendBase, ProviderJobIdPersistenceMixin
):
    """Kling video backend (async polling, JWT / Bearer dual mode).

    Auth / base_url assembly / the submit-poll skeleton are shared by ``KlingBackendBase``; ``provider_job_id``
    persistence is handled by ``ProviderJobIdPersistenceMixin``. This class only fills in the video-side differences:
    subpath derivation, capability bit lookup, resume and download.
    """

    _media_label = "video"
    endpoint_key = "kling-video-pro-silent"
    endpoint = KLING_PRO_SILENT

    def __init__(
        self,
        *,
        auth_mode: str = "jwt",
        access_key: str | None = None,
        secret_key: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        http_timeout: float = 60.0,
        transport_layer: TransportLayer | None = None,
    ) -> None:
        super().__init__(
            auth_mode=auth_mode,
            access_key=access_key,
            secret_key=secret_key,
            api_key=api_key,
            model=model or DEFAULT_MODEL,
            base_url=base_url,
            http_timeout=http_timeout,
            transport_layer=transport_layer,
        )

    @classmethod
    def describe_video_endpoint(cls, model: str, entry: CatalogEntry | None = None) -> Endpoint:
        profile = cls.endpoint
        disabled = frozenset({"last_frame"}) if profile.last_frame_requires_pro else frozenset()
        restriction = PathRestriction(
            disabled_slots=disabled, audio=AudioProtocol.SILENT if profile.audio_requires_1080p else None
        )
        return Endpoint(
            "video",
            frozenset({"text_to_video", "first_frame", "last_frame", "reference_images"}),
            audio=AudioProtocol.SWITCH if profile.generate_audio else AudioProtocol.NO_SWITCH,
            reference_audio=AudioProtocol.SILENT,
            defaults={"max_reference_images": _R2V_MAX_REFERENCE_IMAGES, "has_audio_track": profile.generate_audio},
            exclusive_inputs=(
                frozenset({"first_frame", "reference_images"}),
                frozenset({"last_frame", "reference_images"}),
            ),
            context_free_disabled_slots=disabled,
            paths=(
                replace(restriction, resolutions=frozenset({"4k"})),
                replace(restriction, except_resolutions=frozenset({"1080p"}), except_tiers=frozenset({"pro"})),
            ),
        )

    @classmethod
    def effective_generate_audio_for_model(cls, model: str, entry: CatalogEntry | None = None) -> bool:
        """Without per-request tier context, return the audio pricing parameter that actually takes effect on the default execution tier.

        Models whose audio is bound to 1080P (v2-6) cannot know which quality tier the caller will pick, so conservatively
        return False; unconstrained audio models (v3 / v3-omni) produce voices whenever the request asks, so return True. At
        execution ``_effective_audio`` still decides by the request's actual quality tier and subpath — v3-omni on the
        multi-image subject subpath is actually silent, but this interface cannot know whether reference images are present
        and returns True; the direction is overestimating cost (a conservative estimate), never under-reporting.
        """
        caps = cls.endpoint
        return caps.generate_audio and not caps.audio_requires_1080p

    @property
    def video_capabilities(self) -> VideoCapabilities:
        return self.video_capabilities_for_model(self._model, self._catalog_entry)

    def video_capabilities_for_tier(self, service_tier: str, resolution: str | None = None) -> VideoCapabilities:
        return channel_projection(
            self.describe_video_endpoint(self._model, self._catalog_entry),
            RequestConditions("i2v", resolution, service_tier),
        )

    @staticmethod
    def _resolve_mode_from(resolution: str | None, service_tier: str | None) -> str:
        """Quality tier → mode: resolution=4k is its own ``4k`` tier (only reachable by v3/v3-omni), 1080p→``pro``, otherwise service_tier→std/pro.

        Consistent with the tier derivation of per_second_tiered pricing (4k takes precedence over std/pro), so the request
        tier and billing tier share one source. `_resolve_mode` and `video_capabilities_for_tier` share this same derivation
        rule, to avoid two independent implementations resolving different modes for the same request (this once made the
        tier-aware capability query wrongly judge last_frame=True for the 4k+pro combination).
        """
        if (resolution or "").lower() == "4k":
            return "4k"
        if (resolution or "").lower() == "1080p":
            return "pro"
        return "pro" if (service_tier or "").lower() == "pro" else "std"

    def _resolve_mode(self, request: VideoGenerationRequest) -> str:
        return self._resolve_mode_from(request.resolution, request.service_tier)

    @classmethod
    def metered_usage(
        cls,
        model: str,
        request: VideoGenerationRequest,
        result: VideoGenerationResult | None = None,
        *,
        entry: CatalogEntry | None = None,
    ) -> Usage:
        """这次请求的计量（见 :mod:`lib.backends.video_backends.metering`）。

        可灵请求体没有分辨率字段，输出档位由 ``mode`` 决定：分辨率维度取 mode 对应的档位（std 720p、pro 1080p、
        4k 4k）。是否有声按实际发出的 ``sound`` 判定（``entry`` 是模型对应的条目，与请求构造同一个）；结算取
        ``result`` 上同一口径的有声标志（续跑时由 job_id 复原，请求里已没有图片字段可推断子路径）。
        """
        return video_usage(
            request,
            result,
            seconds=request.duration_seconds,
            resolution=_MODE_RESOLUTIONS[
                KlingVideoBackend._resolve_mode_from(request.resolution, request.service_tier)
            ],
            audio=cls._effective_audio_for(model, request, subpath=_subpath_for(request), entry=entry),
        )

    def _effective_audio(self, request: VideoGenerationRequest, *, subpath: str) -> bool:
        return self._effective_audio_for(self._model, request, subpath=subpath, entry=self._catalog_entry)

    @classmethod
    def _effective_audio_for(
        cls, model: str, request: VideoGenerationRequest, *, subpath: str, entry: CatalogEntry | None = None
    ) -> bool:
        """实际是否产出视频内人声：请求要 + model 有 generate_audio 能力 + 走得到音频开关的子路径
        + 满足该 model 的分辨率约束；用户把音轨覆盖为恒有声时不套分辨率约束。

        无能力的 model 恒 False——不被错配有声价（下游 pricing 取 ``result.generate_audio``）。

        ``subpath`` 必传而非由 ``request.reference_images`` 推断：resume 请求重建时不带图字段
        （见 ``media_generator.resume_video_async``），按参考图推断会把旧格式 job_id 的多图主体
        任务判成有声。generate 侧由 ``_build_payload`` 给出，resume 侧由 job_id 解码得出。
        分辨率约束与音轨声明均取所选调用端点。

        音轨形态读执行闸门那份能力（``request.video_capabilities``，含用户放宽），直接构造的请求
        回落 ``video_capabilities_for_model`` 的声明——与展示层、入队预检同一份。multi-image2video 原生
        schema 不含 sound，这条子路径恒无声，与 ``_build_payload`` 不在多图主体请求体里带 sound 一致；
        这条路径被覆盖为要求有声时，``_build_payload`` 在提交前拒绝。
        """
        if subpath == _MULTI_IMAGE2VIDEO:
            return False
        audio_track = (request.video_capabilities or cls.video_capabilities_for_model(model, entry)).audio_track
        if audio_track is VideoAudioMode.ALWAYS_OFF:
            return False
        if audio_track is VideoAudioMode.ALWAYS_ON:
            # Kling models only declare controllable or always-silent audio tracks, so always-on must be a user override: loosening sends sound="on" as usual and upstream decides,
            # without applying the 1080P constraint below.
            return True
        if not request.generate_audio:
            return False
        if cls.endpoint.audio_requires_1080p:
            # The official constraint is on resolution (v2-6: "when generating video with audio, only 1080P is supported"), but
            # Kling request bodies have no resolution field: the output tier is decided by mode alone, and ``request.resolution``
            # does not enter the payload except to identify the 4k tier. So the criterion sits on the mode actually sent. Models
            # declaring this bit (v2-6) only have std / pro tiers, pro being 1080P; the 4k tier is v3-line only and an illegal
            # request for these models, so it is not let through as meeting 1080P — otherwise it would send sound="on" and bill at
            # the audio rate, getting back a task that is bound to fail or be silent.
            return KlingVideoBackend._resolve_mode_from(request.resolution, request.service_tier) == "pro"
        return True

    def _build_payload(self, request: VideoGenerationRequest) -> tuple[str, dict]:
        """Return (subpath, request body).

        Subpath priority: reference_images → multi-image2video (multi-image subject R2V);
        start_image → image2video (with optional end frame); neither → text2video.
        """
        payload: dict = {
            "model_name": self._model,
            "prompt": request.prompt,
            "mode": self._resolve_mode(request),
            "duration": str(request.duration_seconds),
            "aspect_ratio": request.aspect_ratio,
        }

        # Kling request bodies have no reference audio field; even when the user overrides capabilities to loosen it, it cannot be sent, so reject before paying instead of silently dropping it.
        if request.reference_audio_files:
            raise VideoCapabilityError("video_reference_audio_unsupported", provider=self.name, model=self._model)

        # Whether it can be sent is judged by the execution gate's capabilities: dimensions the user loosened are sent as usual and upstream decides; directly constructed requests fall back to the tier-aware declaration.
        caps = request.video_capabilities or self.video_capabilities_for_tier(
            request.service_tier, resolution=request.resolution
        )
        subpath = _subpath_for(request)
        if subpath == _MULTI_IMAGE2VIDEO:
            reference_images = _valid_frames(request.reference_images)
            # Multi-image subject request bodies have no first/end frame fields; requests with frames are rejected instead of sending only the reference images.
            if _has_start_image(request) or _has_end_image(request):
                raise VideoCapabilityError("video_reference_images_with_frames_unsupported", model=self._model)
            image_limit = reference_image_limit(caps)
            if not image_limit.accepts_input:
                raise VideoCapabilityError("video_reference_images_unsupported", model=self._model)
            bound = image_limit.clamp_bound()
            if bound is not None and len(reference_images) > bound:
                raise VideoCapabilityError(
                    "video_reference_images_exceeded",
                    names=excess_image_names(bound, len(reference_images), reference_images),
                    model=self._model,
                    count=len(reference_images),
                    limit=bound,
                )
            # Multi-image subject request bodies have no sound field; when the user overrides this path's audio track to on it cannot be sent, so reject before paying instead of silently producing a silent final video.
            route_audio = caps.audio_track_for_route("r2v")
            if route_audio is VideoAudioMode.ALWAYS_ON or (
                route_audio is VideoAudioMode.CONTROLLABLE and request.generate_audio
            ):
                raise VideoCapabilityError(
                    "video_reference_route_audio_unsupported", provider=self.name, model=self._model
                )
            images = read_video_images(request, self.model)
            payload["image_list"] = [{"image": images[Path(p)].base64()} for p in reference_images]
            return _MULTI_IMAGE2VIDEO, payload

        if subpath == _TEXT2VIDEO:
            # No first frame / no references = text-to-video intent; models that do not support t2v (e.g. kling-video-o1) are rejected.
            if not caps.text_to_video:
                raise VideoCapabilityError("video_capability_missing_t2v", provider=self.name, model=self._model)
            # An end frame can only go with a first frame as image2video's image_tail; a lone end frame is rejected rather than dropped as text-to-video.
            if _has_end_image(request):
                raise VideoCapabilityError("video_end_image_requires_start_image", model=self._model)
        else:
            images = read_video_images(request, self.model)
            payload["image"] = images[Path(cast(Path, request.start_image))].base64()
            if _has_end_image(request):
                if not caps.last_frame:
                    if self.endpoint.last_frame_requires_pro and self._resolve_mode(request) != "pro":
                        raise VideoCapabilityError(
                            "video_last_frame_requires_pro", provider=self.name, model=self._model
                        )
                    raise VideoCapabilityError("video_last_frame_unsupported", provider=self.name, model=self._model)
                payload["image_tail"] = images[Path(cast(Path, request.end_image))].base64()

        # The audio switch sound (official parameter, "on"/"off", default off on every tier) is only carried on the text2video /
        # image2video subpaths (the native multi-image2video schema does not have it); when the audio track is always silent
        # (including user narrowing) the field is not sent, to avoid passing unknown parameters to endpoints that do not
        # support it; when the user loosens to controllable or always-on it is sent as usual.
        if caps.audio_track is not VideoAudioMode.ALWAYS_OFF:
            payload["sound"] = "on" if self._effective_audio(request, subpath=subpath) else "off"
        return subpath, payload

    @staticmethod
    def _safe_log_view(subpath: str, payload: dict) -> dict:
        """Pre-redacted scalar view, fed directly to the logger (bypassing the format_kwargs_for_log sink).

        base64 frame images / prompt are never expanded: only record presence + prompt length.
        """
        prompt = payload.get("prompt")
        image_list = payload.get("image_list")
        return {
            "endpoint": subpath,
            "model_name": payload.get("model_name"),
            "mode": payload.get("mode"),
            "duration": payload.get("duration"),
            "aspect_ratio": payload.get("aspect_ratio"),
            "sound": payload.get("sound", ""),
            "has_image": "image" in payload,
            "has_image_tail": "image_tail" in payload,
            "reference_count": len(image_list) if isinstance(image_list, list) else 0,
            "prompt_len": len(prompt) if isinstance(prompt, str) else 0,
        }

    async def generate(self, request: VideoGenerationRequest) -> VideoGenerationResult:
        # Building the payload reads and encodes first frame / end frame / reference images; run it in a thread to avoid blocking the event loop
        subpath, payload = await asyncio.to_thread(self._build_payload, request)
        generate_audio = self._effective_audio(request, subpath=subpath)
        logger.info("Calling Kling video API payload=%s", self._safe_log_view(subpath, payload))
        # Task creation, polling and artifact download share the outbound destination gate: base_url is user-configured and likewise treated as an untrusted target.
        async with artifact_http_client(timeout=self._http_timeout, transport_layer=self._transport_layer) as client:
            task_id = await self._submit_task(client, f"videos/{subpath}", payload, request)
            logger.info("Kling video task created: task_id=%s model=%s", task_id, self._model)
            # Persist "subpath:task_id:audio flag" rather than a bare task_id: resume uses it to restore the query endpoint
            # and the audio decision made at submit (see _encode_job_id). Also write back the domain actually requested this time:
            # resume replays it, otherwise a mid-flight base_url change would query the old task on the new domain.
            await self._persist_provider_job_id(
                request,
                _encode_job_id(subpath, task_id, generate_audio=generate_audio),
                provider=PROVIDER_KLING,
                endpoint=self._base_url,
            )
            return await self._poll_and_build(client, subpath, task_id, request, generate_audio=generate_audio)

    async def resume_video(self, job_id: str, request: VideoGenerationRequest) -> VideoGenerationResult:
        """Resume an already submitted Kling task: only poll + get url + download, no resubmit (ADR 0007).

        The query subpath is restored from the persisted job_id (encoded at submit) — Kling's query endpoints are split by
        generation type, and the resume request no longer has ``start_image`` to infer from, so it cannot come from request
        (see _encode_job_id).

        The audio flag likewise prefers the persisted value (decided at submit): direct audio/silent billing, avoiding
        recomputation from config defaults / the request that may have drifted by resume time. 2-part job_ids without the
        flag are always judged silent: such job_ids are only produced by implementations without audio capability, their
        output is necessarily silent, and recomputing from the current capability table would bill them at the audio rate.
        """
        subpath, task_id, persisted_audio = _decode_job_id(job_id)
        generate_audio = persisted_audio if persisted_audio is not None else False
        async with artifact_http_client(timeout=self._http_timeout, transport_layer=self._transport_layer) as client:
            return await self._poll_and_build(
                client, subpath, task_id, request, generate_audio=generate_audio, resume_job_id=job_id
            )

    async def _poll_and_build(
        self,
        client: httpx.AsyncClient,
        subpath: str,
        task_id: str,
        request: VideoGenerationRequest,
        *,
        generate_audio: bool,
        resume_job_id: str | None = None,
    ) -> VideoGenerationResult:
        """Poll to the terminal state, fetch and assemble the result; a non-empty ``resume_job_id`` means a resume, its value the persisted job_id."""
        # Resume polling replays the submit-time domain (always None on the submit path): a task id can only be queried on the
        # endpoint that created it; after the user changes base_url mid-flight, polling the old task on the new domain would 404 and be misjudged as expired by the 404 gate below.
        base_url = request.submitted_base_url or self._base_url

        gated_poll = resume_expiry_gate(
            recording_poll(lambda: self._poll_query(client, f"videos/{subpath}/{task_id}", base_url=base_url), request),
            resume_job_id=resume_job_id,
            provider=PROVIDER_KLING,
        )

        final = await self._poll_until_terminal(gated_poll, max_wait=request.poll_timeout_seconds)

        download_url = extract_kling_video_url(final)
        await self._download_with_retry(download_url, request.output_path)
        logger.info("Kling video download complete: %s", request.output_path)

        return VideoGenerationResult(
            video_path=request.output_path,
            provider=PROVIDER_KLING,
            model=self._model,
            duration_seconds=request.duration_seconds,
            video_uri=download_url,
            task_id=task_id,
            # The actual audio flag after audio gating (downstream finish_call uses it to pick the audio/silent price).
            generate_audio=generate_audio,
        )

    @staticmethod
    async def _download_with_retry(download_url: str, output_path: Path) -> None:
        await download_resumable_video(download_url, output_path, label="Kling")


class KlingProSilentVideoBackend(KlingVideoBackend):
    """``kling-video-pro-silent`` 请求契约。"""

    endpoint_key = "kling-video-pro-silent"
    endpoint = KLING_PRO_SILENT


class KlingProAudioVideoBackend(KlingVideoBackend):
    """``kling-video-pro-audio`` 请求契约。"""

    endpoint_key = "kling-video-pro-audio"
    endpoint = KLING_PRO_AUDIO


class KlingAudioVideoBackend(KlingVideoBackend):
    """``kling-video-audio`` 请求契约。"""

    endpoint_key = "kling-video-audio"
    endpoint = KLING_AUDIO


class KlingSilentVideoBackend(KlingVideoBackend):
    """``kling-video-silent`` 请求契约。"""

    endpoint_key = "kling-video-silent"
    endpoint = KLING_SILENT


KLING_BACKENDS: Mapping[str, type[KlingVideoBackend]] = {
    backend.endpoint_key: backend
    for backend in (
        KlingProSilentVideoBackend,
        KlingProAudioVideoBackend,
        KlingAudioVideoBackend,
        KlingSilentVideoBackend,
    )
}
