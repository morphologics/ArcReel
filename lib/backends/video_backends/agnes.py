"""AgnesVideoBackend — Agnes video generation backend (async polling + resume).

v2.0 uses ``POST /v1/videos`` then polls ``GET /v1/videos/{task_id}``; the request describes the output by WxH /
frame count, and media inputs are raw base64. 2.5 uses the same submit endpoint, but the request switches to
``mode`` + a seconds string + a resolution tier, media inputs are Data URIs, and it polls via
``GET /agnesapi?video_id=...&model_name=...``.

Both contracts decide the terminal state by ``status`` and download the final video from the top-level ``url`` or
the query response URL; 2.5 takes the actual billed duration from the response's ``seconds``. Keyframe / multi-image
mapping follows the single-channel constraint: no image is text-to-video, a first frame or first+last frames use
``keyframe``, reference images use ``reference``, and reference images are not mixed with frames.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlsplit

import httpx

from arcreel_catalog_core import CatalogEntry
from arcreel_market_core.aspect_size import VIDEO_TIER_SHORT_EDGE, aspect_size, resolution_to_short_edge
from arcreel_market_core.video_backend_contract import (
    VideoCapabilities,
    VideoCapabilityError,
    VideoGenerationRequest,
    VideoGenerationResult,
)
from lib.backends.agnes_shared import agnes_base_url, agnes_headers, agnes_host, resolve_agnes_api_key
from lib.backends.artifact_download_guard import artifact_http_client
from lib.backends.backend_runtime import (
    ProviderJobIdPersistenceMixin,
    download_resumable_video,
    poll_with_retry,
    read_video_images,
    recording_poll,
    resume_expiry_gate,
    should_retry_poll,
    should_retry_submit,
    submit_post,
)
from lib.backends.http_status_errors import raise_for_status_redacted
from lib.backends.input_limits import excess_image_names
from lib.backends.providers import PROVIDER_AGNES
from lib.backends.video_backends.metering import video_usage
from lib.backends.video_backends.name_family import EntryBoundCapabilities
from lib.backends.video_capabilities import (
    VideoEndpointCapabilities,
    entry_video_facts,
)
from lib.billing.metering import Usage
from lib.capabilities.kernel import AudioProtocol, Endpoint
from lib.db.repositories.usage_repo import MAX_BILLED_DURATION_SECONDS
from lib.infra.logging_utils import format_kwargs_for_log
from lib.infra.retry import (
    DEFAULT_BACKOFF_SECONDS,
    DEFAULT_MAX_ATTEMPTS,
    with_retry_async,
)

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "agnes-video-2.5-flash"

_VIDEOS_ENDPOINT = "/videos"
_VIDEO_QUERY_ENDPOINT = "/agnesapi"

# fps is fixed at 24; num_frames must be of the form 8n+1. Duration in seconds × fps is rounded and aligned to the
# nearest 8n+1 without truncation: requests above the upstream frame limit are rejected upstream rather than silently
# producing a shorter video. 1–3s land below 81 frames (25/49/73), which are valid values per the docs.
_FPS = 24
_FRAME_STEP = 8

_V25_ASPECT_RATIOS = frozenset({"21:9", "16:9", "4:3", "1:1", "3:4", "9:16"})
_V25_RESOLUTIONS = {"720P": "720P", "1080P": "1080P", "2K": "2K"}
# v2.0 reference image (multi-image subject) limit; for 2.5 flash / full-version limits see _V25_REFERENCE_LIMITS.
_MAX_REFERENCE_IMAGES = 4

# Size constraints: width and height divisible by 8, long edge capped at 1920 (a conservative value covering the
# upstream 480p/720p/1080p standardized tiers). Without resolution, fall back to a 720p short edge. The pixel limit
# has not been checked against the Agnes console, so it is not hardcoded as an established fact.
_VIDEO_ROUND_TO = 8
_MAX_LONG_EDGE = 1920

# submit timeout ~300s: covers long blocking under upstream contention, so a retryable busy state is not wrapped by ReadTimeout into a terminal ambiguous failure.
_SUBMIT_TIMEOUT_SECONDS = 300.0
_POLL_HTTP_TIMEOUT_SECONDS = 60.0

_KEYFRAMES_MODE = "keyframes"
_V25_TEXT_MODE = "text"
_V25_KEYFRAME_MODE = "keyframe"
_V25_REFERENCE_MODE = "reference"

# Set of failed terminal states: besides the documented failed, include error / cancelled / canceled, so an upstream
# finishing with a non-standard failure state is not treated as "still in progress" and polled until timeout.
_FAILED_STATUSES = ("failed", "error", "cancelled", "canceled")

# Allowlist of safe scalars for logging; base64 inside image / extra_body never goes into logs.
_SAFE_LOG_KEYS = (
    "model",
    "height",
    "width",
    "num_frames",
    "frame_rate",
    "seconds",
    "size",
    "aspect_ratio",
    "mode",
    "seed",
)

# Authoritative fields in the completed-state response that may carry the final video URL, probed by priority (top level and metadata rank equally, top level first).
_PRIMARY_URL_FIELDS = ("url", "video_url")

# remix source video ID field. Semantically not a URL (not used as a download address when not URL-shaped); listed
# here only for compatibility with gateways that fill the final video URL directly into this field; lower priority
# than _PRIMARY_URL_FIELDS: any hit on the authoritative fields at top level or in metadata takes precedence over this
# field, so it does not get used as the download address ahead of the real final video URL.
_COMPAT_URL_FIELD = "remixed_from_video_id"


def _looks_like_url(value: str) -> bool:
    """Coarse URL shape check: http/https scheme + non-empty netloc. Used to tell fields that are semantically not URLs, such as remixed_from_video_id,
    apart from real download addresses, so a remix source ID is not downloaded as a URL by mistake.
    """
    if not value:
        return False
    parsed = urlsplit(value)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _first_url_field(body: dict) -> str | None:
    """Probe the response body for a URL-shaped final video address, in the order _PRIMARY_URL_FIELDS first, _COMPAT_URL_FIELD
    as fallback; at each level the top level and ``metadata`` (the gateway's video query puts the download address in
    metadata.url) rank equally, top level first; returns None when nothing matches.

    The _COMPAT_URL_FIELD fallback level must come entirely after _PRIMARY_URL_FIELDS: otherwise the top-level
    compatibility field would match ahead of the authoritative URL field in metadata, wrongly using the compatibility
    field value as the download address.
    """
    metadata = body.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}

    for key in _PRIMARY_URL_FIELDS:
        for source in (body, metadata):
            value = source.get(key)
            if isinstance(value, str) and _looks_like_url(value):
                return value

    for source in (body, metadata):
        value = source.get(_COMPAT_URL_FIELD)
        if isinstance(value, str) and _looks_like_url(value):
            return value

    return None


def _duration_to_num_frames(duration_seconds: int) -> int:
    """Seconds → num_frames: seconds × fps rounded, then aligned to the nearest ``8n+1``."""
    target = max(1, duration_seconds) * _FPS
    n = round((target - 1) / _FRAME_STEP)
    return max(1, _FRAME_STEP * n + 1)


def _resolve_size(resolution: str | None, aspect_ratio: str) -> tuple[int, int]:
    """Aspect ratio first, resolution second: the short edge comes from resolution (tier / custom / None falls back to 720p),
    the ratio exactly from aspect_ratio, width and height divisible by 8, long edge capped at 1920. Returns (width, height).
    """
    short = resolution_to_short_edge(resolution, tier_map=VIDEO_TIER_SHORT_EDGE)
    return aspect_size(aspect_ratio, short, round_to=_VIDEO_ROUND_TO, max_long_edge=_MAX_LONG_EDGE)


@dataclass(frozen=True)
class AgnesVideoEndpoint:
    """提交体、轮询与音轨共用的请求契约。"""

    v25: bool


def _safe_body_for_log(body: dict) -> dict:
    """Safe log view: allowlisted scalars + prompt length only + image count only (base64 not logged)."""
    view: dict = {key: body[key] for key in _SAFE_LOG_KEYS if key in body}
    prompt = body.get("prompt")
    if isinstance(prompt, str):
        view["prompt_len"] = len(prompt)
    if body.get("image"):
        view["image"] = "<start_frame>"
    if body.get("first_frame"):
        view["first_frame"] = "<first_frame>"
    if body.get("last_frame"):
        view["last_frame"] = "<last_frame>"
    images = body.get("images")
    if isinstance(images, list):
        view["images"] = f"<{len(images)} ref>"
    extra = body.get("extra_body")
    if isinstance(extra, dict) and isinstance(extra.get("image"), list):
        mode = extra.get("mode")
        view["extra_body"] = f"<{len(extra['image'])} img{f', mode={mode}' if mode else ''}>"
    return view


def _extract_task_id(body: dict, *, prefer_video_id: bool) -> str:
    """Get the task id for polling from the submit response; 2.5 polls video_id, the v2.0 path polls task_id."""
    keys = ("video_id", "task_id", "id") if prefer_video_id else ("task_id", "video_id", "id")
    for key in keys:
        value = body.get(key)
        if isinstance(value, str) and value:
            return value
    # Expose only field names, not the whole response (it may contain sensitive fields such as prompt / signed URLs, same rule as _safe_body_for_log).
    raise RuntimeError(f"Agnes video submit response is missing task_id (fields: {sorted(body)})")


def _extract_duration_seconds(final: dict, queried: dict | None, fallback: int) -> int:
    """Get the actual video duration from the polling terminal state (top-level ``seconds``); if missing, read ``seconds`` from the video_id
    follow-up query response (which exists only when the completed state carries just video_id); only when both are
    missing or unparseable does it fall back to the requested duration.

    ``usage.duration_seconds`` is not read: that field is task processing time, unrelated to the video duration, and
    reading it would misrecord billing and metadata.
    """
    parsed = _coerce_duration(final.get("seconds"))
    if parsed is not None:
        return parsed
    if queried is not None:
        parsed = _coerce_duration(queried.get("seconds"))
        if parsed is not None:
            return parsed
    return fallback


def _coerce_duration(value: object) -> int | None:
    """Normalize duration values such as ``"10.0"`` / ``10`` into billed seconds: half-up rounding (4.5→5, never under-counting);
    non-positive values / above the 24h cap (to prevent DB Integer column overflow) / unparseable all return None, and the caller falls back to the requested duration.
    """
    if value is None:
        return None
    try:
        decimal_value = Decimal(str(value))
        if not 0 < decimal_value <= MAX_BILLED_DURATION_SECONDS:
            return None
        return int(decimal_value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _failure_reason(state: dict) -> str | None:
    """Failed terminal state (failed / error / cancelled / canceled) → error description; anything else → None.

    Not only ``failed``: if the upstream finishes with another failure state, recognizing only completed/failed would
    treat it as "still in progress" and poll until max_wait before raising a misleading TimeoutError, needlessly
    occupying a worker slot; explicitly enumerating failure states makes it fail fast.
    """
    if state.get("status") not in _FAILED_STATUSES:
        return None
    err = state.get("error")
    message = (err.get("message") or err.get("code") or "unknown") if isinstance(err, dict) else (err or "unknown")
    return f"Agnes video generation failed: {message}"


class AgnesVideoBackend(VideoEndpointCapabilities, EntryBoundCapabilities, ProviderJobIdPersistenceMixin):
    """Agnes video backend (async submit/poll, raw base64 images, supports resume)."""

    endpoint: ClassVar[AgnesVideoEndpoint] = AgnesVideoEndpoint(v25=False)
    default_model: ClassVar[str] = "agnes-video-v2.0"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        http_timeout: float = _POLL_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        self._api_key = resolve_agnes_api_key(api_key)
        self._base_url = agnes_base_url(base_url)
        self._host = agnes_host(base_url)
        self._model = model or self.default_model
        self._http_timeout = http_timeout

    @property
    def name(self) -> str:
        return PROVIDER_AGNES

    @property
    def model(self) -> str:
        return self._model

    @classmethod
    def describe_video_endpoint(cls, model: str, entry: CatalogEntry | None = None) -> Endpoint:
        return Endpoint(
            "video",
            frozenset({"text_to_video", "first_frame", "last_frame", "reference_images"}),
            audio=AudioProtocol.NO_SWITCH if cls.endpoint.v25 else AudioProtocol.SILENT,
            limits={} if cls.endpoint.v25 else {"max_reference_images": _MAX_REFERENCE_IMAGES},
            exclusive_inputs=(
                frozenset({"first_frame", "reference_images"}),
                frozenset({"last_frame", "reference_images"}),
            ),
        )

    @property
    def video_capabilities(self) -> VideoCapabilities:
        return self.video_capabilities_for_model(self._model)

    async def generate(self, request: VideoGenerationRequest) -> VideoGenerationResult:
        # The request body has no reference audio field; even when the user override relaxes the capability it cannot be sent, so reject before paying instead of silently dropping it.
        if request.reference_audio_files:
            raise VideoCapabilityError("video_reference_audio_unsupported", provider=self.name, model=self._model)
        # Reading from disk + encoding (up to 2 first/last frames and up to 8 reference images, possibly several MB) is
        # offloaded to a thread to avoid blocking the shared worker event loop (consistent with the image backends and the
        # grok/gemini video backends).
        payload = await asyncio.to_thread(self._build_payload, request)
        logger.info(
            "Calling %s video API model=%s body=%s",
            self.name,
            self._model,
            format_kwargs_for_log(_safe_body_for_log(payload)),
        )
        async with artifact_http_client(timeout=self._http_timeout) as client:
            task_id = await self._create_task(client, payload, request)
            logger.info("Agnes video task created: task_id=%s model=%s", task_id, self._model)
            await self._persist_provider_job_id(request, task_id, provider=PROVIDER_AGNES)
            return await self._poll_and_build(client, task_id, request, is_resume=False)

    async def resume_video(self, job_id: str, request: VideoGenerationRequest) -> VideoGenerationResult:
        """Resume an already submitted Agnes task: only poll + download, no resubmit (ADR 0007)."""
        async with artifact_http_client(timeout=self._http_timeout) as client:
            return await self._poll_and_build(client, job_id, request, is_resume=True)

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

        两版契约的分辨率都由请求档位决定，未指定时按 720p 下发（2.5 的 ``size``、v2.0 的短边）；结算的输出秒数
        取 Agnes 回报的成片时长。2.5 契约的成片有声，v2.0 无声，计量与请求构造共同读取端点声明。
        """
        return video_usage(
            request,
            result,
            seconds=request.duration_seconds,
            resolution=request.resolution or "720p",
            audio=cls.endpoint.v25,
        )

    def _build_payload(self, request: VideoGenerationRequest) -> dict:
        """按端点声明构造 v2.0 或 2.5 请求。"""
        if self.endpoint.v25:
            return self._build_v25_payload(request)
        return self._build_v20_payload(request)

    def _build_v20_payload(self, request: VideoGenerationRequest) -> dict:
        """Build the v2.0 submit body, keeping the existing WxH / frame count / raw base64 contract unchanged."""
        width, height = _resolve_size(request.resolution, request.aspect_ratio)
        payload: dict = {
            "model": self._model,
            "prompt": request.prompt,
            "height": height,
            "width": width,
            "num_frames": _duration_to_num_frames(request.duration_seconds),
            "frame_rate": _FPS,
        }
        if request.seed is not None:
            payload["seed"] = request.seed

        reference_images = self._valid_paths(request.reference_images)
        start_image = self._single_path(request.start_image)
        end_image = self._single_path(request.end_image)

        if reference_images and (start_image is not None or end_image is not None):
            raise VideoCapabilityError("video_reference_images_with_frames_unsupported", model=self._model)
        if end_image is not None and start_image is None:
            raise VideoCapabilityError("video_end_image_requires_start_image", model=self._model)

        if reference_images:
            if len(reference_images) > _MAX_REFERENCE_IMAGES:
                raise VideoCapabilityError(
                    "video_reference_images_exceeded",
                    names=excess_image_names(_MAX_REFERENCE_IMAGES, len(reference_images), reference_images),
                    model=self._model,
                    count=len(reference_images),
                    limit=_MAX_REFERENCE_IMAGES,
                )
            images = read_video_images(request, self.model)
            payload["extra_body"] = {"image": [images[Path(p)].base64() for p in reference_images]}
        elif start_image is not None and end_image is not None:
            images = read_video_images(request, self.model)
            payload["extra_body"] = {
                "image": [images[Path(start_image)].base64(), images[Path(end_image)].base64()],
                "mode": _KEYFRAMES_MODE,
            }
        elif start_image is not None:
            payload["image"] = read_video_images(request, self.model)[start_image].base64()

        return payload

    def _build_v25_payload(self, request: VideoGenerationRequest) -> dict:
        """Build the 2.5 submit body: mode + seconds string + resolution tier + Data URI media."""
        self._reject_v25_aspect_ratio(request.aspect_ratio)
        size = self._normalize_v25_resolution(request.resolution)

        payload: dict = {
            "model": self._model,
            "prompt": request.prompt,
            "seconds": str(request.duration_seconds),
            "size": size,
            "aspect_ratio": request.aspect_ratio,
        }
        if request.seed is not None:
            payload["seed"] = request.seed

        reference_images = self._valid_paths(request.reference_images)
        start_image = self._single_path(request.start_image)
        end_image = self._single_path(request.end_image)

        if reference_images and (start_image is not None or end_image is not None):
            raise VideoCapabilityError("video_reference_images_with_frames_unsupported", model=self._model)
        if end_image is not None and start_image is None:
            raise VideoCapabilityError("video_end_image_requires_start_image", model=self._model)

        images = read_video_images(request, self.model)
        if reference_images:
            payload["mode"] = _V25_REFERENCE_MODE
            payload["images"] = [images[Path(p)].data_uri() for p in reference_images]
        elif start_image is not None:
            payload["mode"] = _V25_KEYFRAME_MODE
            payload["first_frame"] = images[Path(start_image)].data_uri()
            if end_image is not None:
                payload["last_frame"] = images[Path(end_image)].data_uri()
        else:
            payload["mode"] = _V25_TEXT_MODE

        return payload

    def _normalize_v25_resolution(self, resolution: str | None) -> str:
        facts = entry_video_facts(self._request_entry(self._model))
        allowed = (
            {r.upper(): r.upper() for r in facts.resolutions if r.upper() in _V25_RESOLUTIONS}
            if facts.resolutions
            else _V25_RESOLUTIONS
        )
        normalized = (resolution or "720p").upper()
        if normalized not in allowed:
            raise VideoCapabilityError(
                "video_resolution_not_supported",
                model=self._model,
                resolution=resolution,
                supported=", ".join(allowed),
            )
        return allowed[normalized]

    def _reject_v25_aspect_ratio(self, aspect_ratio: str) -> None:
        if aspect_ratio not in _V25_ASPECT_RATIOS:
            raise VideoCapabilityError(
                "video_aspect_ratio_not_supported",
                model=self._model,
                aspect_ratio=aspect_ratio,
                supported=", ".join(sorted(_V25_ASPECT_RATIOS)),
            )

    @staticmethod
    def _single_path(value: str | Path | None) -> Path | None:
        """将提供的路径交给共享读取器校验。"""
        return Path(value) if value is not None else None

    @staticmethod
    def _valid_paths(values: list[Path] | None) -> list[Path]:
        return [Path(value or "") for value in values or []]

    @with_retry_async(
        max_attempts=DEFAULT_MAX_ATTEMPTS,
        backoff_seconds=DEFAULT_BACKOFF_SECONDS,
        retry_if=should_retry_submit,
    )
    async def _create_task(
        self, client: httpx.AsyncClient, payload: dict, request: VideoGenerationRequest | None = None
    ) -> str:
        # Non-idempotent "create task + bill" POST: submit_post turns ambiguous transport errors into an AmbiguousSubmitError
        # terminal failure, so retries do not create the task twice and bill twice; >=400 raises HTTPStatusError for
        # should_retry_submit to route by status code (5xx/408/429 retried, including upstream busy 503; deterministic 4xx
        # fail fast). submit uses a long timeout to cover long upstream blocking.
        resp = await submit_post(
            lambda: client.post(
                f"{self._base_url}{_VIDEOS_ENDPOINT}",
                json=payload,
                headers=agnes_headers(self._api_key),
                timeout=_SUBMIT_TIMEOUT_SECONDS,
            ),
            provider=PROVIDER_AGNES,
            request=request,
        )
        return _extract_task_id(resp.json(), prefer_video_id=self.endpoint.v25)

    async def _poll_once(self, client: httpx.AsyncClient, task_id: str) -> dict:
        resp = await client.get(
            f"{self._base_url}{_VIDEOS_ENDPOINT}/{task_id}",
            headers=agnes_headers(self._api_key),
        )
        raise_for_status_redacted(resp)
        return resp.json()

    async def _query_video_once(self, client: httpx.AsyncClient, video_id: str) -> dict:
        """A single query by ``video_id``; retries are handled by the caller choosing either the inner decorator or the outer polling loop."""
        params = {"video_id": video_id}
        if self.endpoint.v25:
            params["model_name"] = self._model
        resp = await client.get(
            f"{self._host}{_VIDEO_QUERY_ENDPOINT}",
            params=params,
            headers=agnes_headers(self._api_key),
        )
        raise_for_status_redacted(resp)
        return resp.json()

    @with_retry_async(
        max_attempts=DEFAULT_MAX_ATTEMPTS,
        backoff_seconds=DEFAULT_BACKOFF_SECONDS,
        retry_if=should_retry_poll,
    )
    async def _query_video(
        self,
        client: httpx.AsyncClient,
        video_id: str,
        request: VideoGenerationRequest,
        *,
        record: bool = True,
    ) -> dict:
        """Query the video task by ``video_id``; 2.5 also carries ``model_name``.

        This endpoint is 2.5's main polling interface; v2.0 only uses it for a follow-up query when the terminal state has no
        direct URL but carries video_id. An idempotent GET, reusing the polling's retry decisions and logging boundaries.
        """

        async def fetch() -> dict:
            return await self._query_video_once(client, video_id)

        if not record:
            return await fetch()
        return await recording_poll(fetch, request, stage="result")()

    async def _resolve_video_url(
        self, client: httpx.AsyncClient, final: dict, request: VideoGenerationRequest
    ) -> tuple[str, dict | None]:
        """Two-level source of the video URL: use a direct field in the completed state if it matches; otherwise query by video_id for the URL.

        When the follow-up query is used, its response body is also returned (None if not queried), so the caller can
        additionally parse the video duration from it: the terminal response may lack ``seconds``, which only the follow-up
        query response carries.

        When neither level is available, the error message lists only field names without echoing the response body (it may
        contain sensitive fields such as signed URLs, same rule as _safe_body_for_log).
        """
        video_url = _first_url_field(final)
        if video_url is not None:
            return video_url, None

        video_id = final.get("video_id")
        if isinstance(video_id, str) and video_id:
            queried = await self._query_video(client, video_id, request)
            video_url = _first_url_field(queried)
            if video_url is not None:
                return video_url, queried
            raise RuntimeError(f"Agnes task completed but the video_id lookup response has no video URL (fields: {sorted(queried)})")

        raise RuntimeError(f"Agnes task completed but both the video URL and video_id are missing (fields: {sorted(final)})")

    async def _poll_and_build(
        self,
        client: httpx.AsyncClient,
        task_id: str,
        request: VideoGenerationRequest,
        *,
        is_resume: bool,
    ) -> VideoGenerationResult:
        async def poll_fn() -> dict:
            if self.endpoint.v25:
                return await self._query_video_once(client, task_id)
            return await self._poll_once(client, task_id)

        gated_poll = resume_expiry_gate(
            recording_poll(poll_fn, request),
            resume_job_id=task_id if is_resume else None,
            provider=PROVIDER_AGNES,
        )

        final = await poll_with_retry(
            poll_fn=gated_poll,
            is_done=lambda state: state.get("status") in ("completed", "failed"),
            is_failed=_failure_reason,
            max_wait=request.poll_timeout_seconds,
            retry_if=should_retry_poll,
            label="Agnes",
            on_progress=lambda v, elapsed: logger.info(
                "Agnes video generating... status=%s progress=%s elapsed=%ds",
                v.get("status"),
                v.get("progress"),
                int(elapsed),
            ),
        )

        video_url, queried = await self._resolve_video_url(client, final, request)

        await self._download_with_retry(video_url, request.output_path)
        logger.info("Agnes video download complete: %s", request.output_path)

        return VideoGenerationResult(
            video_path=request.output_path,
            provider=PROVIDER_AGNES,
            model=self._model,
            duration_seconds=_extract_duration_seconds(final, queried, request.duration_seconds),
            video_uri=video_url,
            task_id=task_id,
            seed=request.seed,
            generate_audio=self.endpoint.v25,
        )

    @staticmethod
    async def _download_with_retry(video_url: str, output_path: Path) -> None:
        """Download the video URL (idempotent GET) using the shared artifact download budget, never falling back to rerunning the generation POST."""
        await download_resumable_video(video_url, output_path, label="Agnes")


class Agnes25VideoBackend(AgnesVideoBackend):
    """Agnes 2.5：秒数、Data URI 输入与成片查询接口。"""

    endpoint = AgnesVideoEndpoint(v25=True)
    default_model = DEFAULT_MODEL


AGNES_VIDEO_BACKENDS = {"agnes-video-2": AgnesVideoBackend, "agnes-video-2-5": Agnes25VideoBackend}
