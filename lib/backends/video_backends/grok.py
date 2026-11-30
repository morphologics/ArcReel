"""GrokVideoBackend — xAI Grok video generation backend."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

from arcreel_catalog_core import CatalogEntry
from arcreel_market_core.video_backend_contract import (
    VideoCapabilities,
    VideoCapabilityError,
    VideoGenerationRequest,
    VideoGenerationResult,
)
from lib.backends.backend_runtime import download_video, read_video_images
from lib.backends.grok_shared import create_grok_client
from lib.backends.providers import PROVIDER_GROK
from lib.backends.video_backends.metering import video_usage
from lib.backends.video_backends.name_family import EntryBoundCapabilities
from lib.backends.video_capabilities import VideoEndpointCapabilities
from lib.billing.metering import Usage
from lib.capabilities.kernel import AudioProtocol, Endpoint, PathRestriction
from lib.db.repositories.usage_repo import MAX_BILLED_DURATION_SECONDS
from lib.infra.logging_utils import format_kwargs_for_log

logger = logging.getLogger(__name__)


# Resolution cap for reference-to-video across the series (with reference images, or with an end frame): "Reference-to-video is capped at 720p", and a first frame combined with
# last_frame is reference-to-video (https://docs.x.ai/developers/model-capabilities/video/generation).
# In the SDK's resolution enum the only value above that cap is 1080p.
_REFERENCE_ROUTE_MAX_RESOLUTION = "720p"
_REFERENCE_ROUTE_BLOCKED_RESOLUTION = "1080p"


class GrokVideoBackend(VideoEndpointCapabilities, EntryBoundCapabilities):
    """xAI Grok video generation backend."""

    endpoint_key = "grok-video-classic"
    mixed_frames_and_references = False

    DEFAULT_MODEL = "grok-imagine-video"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
    ):
        self._client = create_grok_client(api_key=api_key)
        self._model = model or self.DEFAULT_MODEL

    @property
    def name(self) -> str:
        return PROVIDER_GROK

    @property
    def model(self) -> str:
        return self._model

    @classmethod
    def describe_video_endpoint(cls, model: str, entry: CatalogEntry | None = None) -> Endpoint:
        return Endpoint(
            "video",
            frozenset({"text_to_video", "first_frame", "last_frame", "reference_images"}),
            audio=AudioProtocol.SWITCH,
            exclusive_inputs=()
            if cls.mixed_frames_and_references
            else (frozenset({"first_frame", "reference_images"}),),
            paths=tuple(
                PathRestriction(
                    resolutions=frozenset({_REFERENCE_ROUTE_BLOCKED_RESOLUTION}),
                    required_inputs=frozenset({slot}),
                    disabled_slots=frozenset({slot}),
                )
                for slot in ("last_frame", "reference_images")
            ),
        )

    @property
    def video_capabilities(self) -> VideoCapabilities:
        return self.video_capabilities_for_model(self._model, self._catalog_entry)

    @staticmethod
    def metered_usage(
        model: str,
        request: VideoGenerationRequest,
        result: VideoGenerationResult | None = None,
        *,
        entry: CatalogEntry | None = None,
    ) -> Usage:
        """这次请求的计量（见 :mod:`lib.backends.video_backends.metering`）；结算的输出秒数取 xAI 回报的时长。

        各型号按同一组请求字段计量，不按型号或条目区分。
        """
        del model, entry
        return video_usage(
            request,
            result,
            seconds=request.duration_seconds,
            resolution=request.resolution,
            audio=request.generate_audio,
        )

    async def resume_video(self, job_id: str, request: VideoGenerationRequest) -> VideoGenerationResult:
        # Grok is a synchronous API with no job_id to resume; the orphan handler marks [resume_unsupported] on NotImplementedError
        raise NotImplementedError("GrokVideoBackend does not support resume_video (synchronous API)")

    async def generate(self, request: VideoGenerationRequest) -> VideoGenerationResult:
        """Generate video; black-box generation is not retried, only the download after the URL is obtained can retry independently."""
        # The request body has no reference audio field; even when the user overrides capabilities to loosen it, it cannot be sent, so reject before paying instead of silently dropping it.
        if request.reference_audio_files:
            raise VideoCapabilityError("video_reference_audio_unsupported", provider=self.name, model=self._model)
        self._check_reference_route_resolution(request)
        self._check_classic_first_frame_with_references(request)
        # The SDK combines submit and provider-side waiting in one opaque call. Once it starts, an exception
        # cannot prove the provider rejected the request before accepting a paid job, so close MediaGenerator's
        # reference-payload compression retry window before entering it.
        if request.on_provider_resubmit_unsafe is not None:
            request.on_provider_resubmit_unsafe()
        response = await self._create_video(request)

        video_url = response.url
        # SDK response fields are untyped; narrow to int so it can go into the ledger's Integer column as the actual billed
        # duration; go through float first to accept float strings like "15.0". Missing / unparsable (including inf/nan) /
        # non-positive / beyond a sane upper bound values fall back to the request duration, so the result is always positive and storable.
        raw_duration = getattr(response, "duration", None)
        actual_duration = request.duration_seconds
        try:
            if raw_duration is not None:
                parsed = float(raw_duration)
                # Bounds are checked on the raw value before rounding: 86400.9 already exceeds 24h and must not be accepted by rounding back within the limit
                if 0 < parsed <= MAX_BILLED_DURATION_SECONDS:
                    # half-up rounding, same as dashscope extract_billing_duration, to avoid truncation under-billing seconds;
                    # (0, 0.5) rounding to 0 also falls back, keeping the result always positive
                    rounded = int(parsed + 0.5)
                    if rounded > 0:
                        actual_duration = rounded
        except (TypeError, ValueError, OverflowError):
            # A parse failure is an expected fallback (SDK fields are untyped); keeping the request duration is enough, no need to raise
            logger.debug("Cannot parse the duration Grok reported: %r, falling back to the requested %s seconds", raw_duration, actual_duration)

        await download_video(video_url, request.output_path, label="Grok")
        logger.info("Grok video downloaded: %s", request.output_path)

        return VideoGenerationResult(
            video_path=request.output_path,
            provider=PROVIDER_GROK,
            model=self._model,
            duration_seconds=actual_duration,
            video_uri=video_url,
            generate_audio=request.generate_audio,
        )

    def _check_reference_route_resolution(self, request: VideoGenerationRequest) -> None:
        """Reject before the paid call when the reference-to-video path exceeds the 720p cap, rather than leaving it to a provider error or silent downgrade."""
        resolution = (request.resolution or "").strip().lower()
        if resolution != _REFERENCE_ROUTE_BLOCKED_RESOLUTION:
            return
        if request.reference_images or request.end_image:
            raise VideoCapabilityError(
                "video_reference_resolution_unsupported",
                model=self._model,
                resolution=resolution,
                max_resolution=_REFERENCE_ROUTE_MAX_RESOLUTION,
            )

    def _check_classic_first_frame_with_references(self, request: VideoGenerationRequest) -> None:
        """classic 模型拒收首帧与参考图并存（参考生视频页「Classic grok-imagine-video ... rejects combining
        ``image`` with reference inputs」），在付费调用前拒绝，而不是两者一并下发后由供应商判失败。

        是否允许混用由所选调用端点声明，与型号名及条目无关。"""
        if not self.mixed_frames_and_references and request.start_image and request.reference_images:
            raise VideoCapabilityError("video_reference_images_with_frames_unsupported", model=self._model)

    async def _create_video(self, request: VideoGenerationRequest):
        """Generate video through an SDK call whose acceptance boundary cannot be determined."""
        generate_kwargs = {
            "prompt": request.prompt,
            "model": self._model,
            "duration": request.duration_seconds,
            "aspect_ratio": request.aspect_ratio,
            "generate_audio": request.generate_audio,
            # Polling happens inside the SDK; still bound it by the global timeout in the request snapshot, otherwise that setting alone would not apply to Grok.
            "timeout": timedelta(seconds=request.poll_timeout_seconds),
            "interval": timedelta(seconds=5),
        }
        if request.resolution is not None:
            generate_kwargs["resolution"] = request.resolution

        # Existence checks and reading images into data URIs are blocking I/O; offload the whole thing to a thread
        generate_kwargs.update(await asyncio.to_thread(self._encode_image_inputs, request))

        logger.info("Grok video generation started: model=%s, duration=%ds", self._model, request.duration_seconds)
        logger.info("Calling %s video SDK kwargs=%s", self.name, format_kwargs_for_log(generate_kwargs))
        return await self._client.video.generate(**generate_kwargs)

    def _encode_image_inputs(self, request: VideoGenerationRequest) -> dict[str, Any]:
        """First frame / end frame / reference images → the SDK's data URI parameters (synchronous: reads local images, caller runs it in a thread)."""
        images = read_video_images(request, self._model)
        kwargs: dict[str, Any] = {}
        if request.start_image:
            kwargs["image_url"] = images[Path(request.start_image)].data_uri()
        if request.end_image:
            kwargs["last_frame_url"] = images[Path(request.end_image)].data_uri()
        if request.reference_images:
            kwargs["reference_image_urls"] = [images[Path(p)].data_uri() for p in request.reference_images]
        return kwargs


class GrokClassicVideoBackend(GrokVideoBackend):
    """经典协议拒绝首帧与参考图混用。"""

    endpoint_key = "grok-video-classic"
    mixed_frames_and_references = False


class GrokMixedVideoBackend(GrokVideoBackend):
    """允许首帧与参考图混用的请求契约。"""

    endpoint_key = "grok-video-mixed"
    mixed_frames_and_references = True


GROK_BACKENDS = {backend.endpoint_key: backend for backend in (GrokClassicVideoBackend, GrokMixedVideoBackend)}
