"""OpenAIVideoBackend — OpenAI Sora video generation backend."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import EllipsisType

from openai import AsyncOpenAI

from arcreel_catalog_core import CatalogEntry
from arcreel_market_core.aspect_size import VIDEO_TIER_SHORT_EDGE, parse_aspect_ratio, resolution_to_short_edge
from arcreel_market_core.video_backend_contract import (
    TERMINAL_PROVIDER_STATUSES,
    ProviderJobStatus,
    ResumeExpiredError,
    VideoCapabilities,
    VideoCapabilityError,
    VideoGenerationRequest,
    VideoGenerationResult,
    normalize_provider_status,
)
from lib.backends.backend_runtime import (
    ProviderJobIdPersistenceMixin,
    faststart_video_artifact,
    poll_with_retry,
    read_video_images,
    with_artifact_retry,
)
from lib.backends.input_limits import excess_image_names
from lib.backends.openai_shared import OPENAI_RETRYABLE_ERRORS, create_openai_client
from lib.backends.providers import PROVIDER_OPENAI
from lib.backends.transport_layer import TransportLayer
from lib.backends.video_backends.metering import video_usage
from lib.backends.video_backends.name_family import (
    EntryBoundCapabilities,
)
from lib.backends.video_capabilities import VideoEndpointCapabilities
from lib.billing.metering import Usage
from lib.capabilities.kernel import AudioProtocol, Endpoint
from lib.infra.async_thread import run_noninterruptible_sync
from lib.infra.logging_utils import format_kwargs_for_log
from lib.infra.retry import with_retry_async

logger = logging.getLogger(__name__)

# Sora's input_reference only takes a single file; the first frame and reference images share this one slot; both the capability declaration and the pre-submit check read it.
_INPUT_REFERENCE_SLOTS = 1


# Legal sora sizes are tiered by model capability + resolution tier (OpenAI official changelog / model pages):
# - sora-2 (base): 720p only — 9:16 720x1280 / 16:9 1280x720.
# - sora-2-pro: 720p as above + 1080p — 9:16 1080x1920 / 16:9 1920x1080.
# The SDK's VideoSize Literal lags behind (only lists 720/1024 tiers, misses 1080); the official model page wins;
# legal tiers exclude 1024x1792 / 1792x1024 (4:7, violates ratio-first; the exact 1080p tier already covers that use).
# Not arbitrary WxH, only snapping to legal tiers: pick the tier ratio-first; the resolution tier only decides the 720p vs 1080p subset (sharpness second).
_SORA_SIZES_720P: tuple[str, ...] = ("720x1280", "1280x720")
_SORA_SIZES_1080P: tuple[str, ...] = ("1080x1920", "1920x1080")
_SORA_LEGAL_SIZES: tuple[str, ...] = _SORA_SIZES_720P + _SORA_SIZES_1080P
_SORA_1080P_MIN_SHORT = 1080


def _video_status(video: object) -> ProviderJobStatus:
    """SDK Video object → canonical status.

    This endpoint serves both built-in Sora and custom providers' openai-video protocol: official Sora only sends
    ``queued`` / ``in_progress`` / ``completed`` / ``failed``, but OpenAI-compatible proxy gateways forwarding non-Sora
    models pass through the underlying vendor's status strings (e.g. ``succeeded``), so everything goes through the
    shared normalization.
    """
    return normalize_provider_status(getattr(video, "status", None))


def _video_error_message(video: object) -> str:
    """SDK Video object → provider failure reason text; unknown when unavailable.

    This sentence goes verbatim into ``task.error_message`` and is the whole reason the user reads in the task panel, so
    fields are taken explicitly instead of interpolating the whole object: ``Video.error`` is a model with ``code`` /
    ``message``, and interpolating it directly would write class and field names to the user; ``None`` (the common form
    where the gateway gives only status, no error) would write a failure without a reason. Bare dicts / bare strings
    passed through by proxy gateways are recognized too; unrecognized forms are all unknown.
    """
    err = getattr(video, "error", None)
    if err is None:
        return "unknown"
    if isinstance(err, str):
        return err.strip() or "unknown"
    if isinstance(err, dict):
        candidates = (err.get("message"), err.get("code"))
    else:
        candidates = (getattr(err, "message", None), getattr(err, "code", None))
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip()
        # Numeric error codes (bare HTTP codes are common from gateways) are reasons too; don't drop them just because they are not strings
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
    # If an unrecognized form gives no reason, say unknown: writing the object's own repr into the task panel says nothing
    return "unknown"


def _resolve_size(
    model: str, resolution: str | None, aspect_ratio: str, *, entry: CatalogEntry | EllipsisType | None
) -> str:
    """按条目上的分辨率与端点合法尺寸吸附，比例优先；未收录时只受端点约束。"""
    aw, ah = parse_aspect_ratio(aspect_ratio)
    target = aw / ah
    short = resolution_to_short_edge(resolution, tier_map=VIDEO_TIER_SHORT_EDGE)
    from lib.backends.video_capabilities import entry_video_facts
    from lib.catalog import query as catalog

    facts = entry_video_facts(
        catalog.find_entry(model, media_type="video") if isinstance(entry, EllipsisType) else entry
    )
    ceiling = max(
        (resolution_to_short_edge(r, tier_map=VIDEO_TIER_SHORT_EDGE) for r in facts.resolutions), default=1080
    )
    supported_shorts = [720, _SORA_1080P_MIN_SHORT] if ceiling >= 1080 else [720]
    achieved_short = min(supported_shorts, key=lambda s: (abs(s - short), -s))
    legal = _SORA_SIZES_1080P if achieved_short == _SORA_1080P_MIN_SHORT else _SORA_SIZES_720P
    if short > achieved_short:
        # Request above the model's reachable tier (base asking 1080p, or pro asking 4K): cap it and note that sharpness yields
        logger.warning(
            "OpenAI video: model=%s cannot meet resolution request %s (short edge %d), output capped at %dp (aspect ratio wins over sharpness)",
            model,
            resolution,
            short,
            achieved_short,
        )

    def _score(size: str) -> tuple[float, int]:
        w, h = (int(x) for x in size.split("x"))
        return abs(w / h - target), -(w * h)

    chosen = min(legal, key=_score)
    # 9:16 / 16:9 match exactly; other ratios (e.g. 1:1 / 21:9) have no sora tier, so the ratio necessarily deviates after
    # snapping; warn regardless of the upstream protocol, to avoid silently producing wrong-ratio video (the image path also warns when out of bounds).
    cw, ch = (int(x) for x in chosen.split("x"))
    if abs(cw / ch - target) > 0.01:
        logger.warning(
            "OpenAI video: aspect_ratio=%s has no exact sora option, snapping to %s (ratio differs from the project setting)",
            aspect_ratio,
            chosen,
        )
    # Postcondition invariant: only return sizes within the full set of legal sora tiers, so future tier logic changes cannot silently produce an illegal size.
    assert chosen in _SORA_LEGAL_SIZES, f"_resolve_size produced illegal sora size: {chosen}"
    return chosen


class OpenAIVideoBackend(VideoEndpointCapabilities, EntryBoundCapabilities, ProviderJobIdPersistenceMixin):
    """OpenAI Sora video generation backend."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        transport_layer: TransportLayer | None = None,
    ):
        self._client = create_openai_client(api_key=api_key, base_url=base_url, transport_layer=transport_layer)
        if not model:
            raise ValueError("OpenAIVideoBackend requires a model")
        self._model = model

    @property
    def name(self) -> str:
        return PROVIDER_OPENAI

    @property
    def model(self) -> str:
        return self._model

    @classmethod
    def describe_video_endpoint(cls, model: str, entry: CatalogEntry | None = None) -> Endpoint:
        return Endpoint(
            "video",
            frozenset({"text_to_video", "first_frame", "reference_images"}),
            audio=AudioProtocol.NO_SWITCH,
            limits={"max_reference_images": _INPUT_REFERENCE_SLOTS},
            exclusive_inputs=(frozenset({"first_frame", "reference_images"}),),
        )

    @property
    def video_capabilities(self) -> VideoCapabilities:
        return self.video_capabilities_for_model(self._model, self._catalog_entry)

    @property
    def catalog_entry(self) -> CatalogEntry | None:
        return self._request_entry(self._model)

    @property
    def _request_base_url(self) -> str:
        """The domain this instance's requests are actually sent to, from the SDK client's public attribute (the SDK adds a trailing slash, removed here)."""
        return str(self._client.base_url).rstrip("/")

    def _client_for(self, request: VideoGenerationRequest) -> AsyncOpenAI:
        """Client for polling and retrieval: when resuming and the submit domain differs from the current config, derive one bound to the submit domain.

        A task id can only be queried on the endpoint that created it; after the user changes base_url mid-flight, polling
        the old task on the new domain would 404 and be misjudged as expired by ``resume_video``. A client derived via
        ``with_options`` keeps the same credentials, timeout, retry config and connection pool. On the submit path
        ``submitted_base_url`` is always None and the instance client is used.
        """
        submitted = request.submitted_base_url
        if not submitted or submitted.rstrip("/") == self._request_base_url:
            return self._client
        return self._client.with_options(base_url=submitted)

    @staticmethod
    def metered_usage(
        model: str,
        request: VideoGenerationRequest,
        result: VideoGenerationResult | None = None,
        *,
        entry: CatalogEntry | EllipsisType | None = ...,
    ) -> Usage:
        """这次请求的计量（见 :mod:`lib.backends.video_backends.metering`）。

        分辨率取下发的 ``size`` 的短边档（如 ``1024x1792`` 记为 1024p），``size`` 与请求构造按模型对应的同一个
        条目（``entry``）求得。请求没有音轨开关，通道本身不声明音轨维度；模型无声覆盖由共享计量层处理。
        """
        width, _, height = _resolve_size(model, request.resolution, request.aspect_ratio, entry=entry).partition("x")
        return video_usage(
            request,
            result,
            seconds=request.duration_seconds,
            resolution=f"{min(int(width), int(height))}p",
            audio=None,
        )

    async def generate(self, request: VideoGenerationRequest) -> VideoGenerationResult:
        if (
            not request.generate_audio
            and (request.video_capabilities or self.video_capabilities)
            .audio_track_for_route("r2v" if request.reference_images else "i2v")
            .has_audio_track
        ):
            raise VideoCapabilityError("video_audio_switch_not_supported", provider=self.name, model=self._model)
        # Sora request bodies have no end frame or reference audio fields; even when the user overrides capabilities to loosen them they cannot be sent, so reject before paying instead of silently dropping them.
        if request.end_image:
            raise VideoCapabilityError("video_last_frame_unsupported", provider=self.name, model=self._model)
        if request.reference_audio_files:
            raise VideoCapabilityError("video_reference_audio_unsupported", provider=self.name, model=self._model)
        # When the first frame and reference images together exceed the slot, the excess would be dropped or rejected upstream; reject before paying.
        input_count = bool(request.start_image) + len(request.reference_images or [])
        if input_count > _INPUT_REFERENCE_SLOTS:
            raise VideoCapabilityError(
                "video_reference_images_exceeded",
                names=excess_image_names(
                    _INPUT_REFERENCE_SLOTS,
                    input_count,
                    ([request.start_image] if request.start_image else []) + (request.reference_images or []),
                ),
                provider=self.name,
                model=self._model,
                limit=_INPUT_REFERENCE_SLOTS,
                count=input_count,
            )
        kwargs: dict = {
            "prompt": request.prompt,
            "model": self._model,
            "seconds": str(request.duration_seconds),
        }
        kwargs["size"] = _resolve_size(
            self._model,
            request.resolution,
            request.aspect_ratio,
            entry=self.catalog_entry,
        )

        # Collect all reference images (start_image + reference_images): existence checks and image reads are blocking I/O; offload the whole thing to a thread
        refs = await asyncio.to_thread(_encode_input_references, request, self._model)
        if refs:
            (kwargs["input_reference"],) = refs

        logger.info("OpenAI video generation started: model=%s, seconds=%s", self._model, kwargs["seconds"])
        logger.info("calling %s video SDK kwargs=%s", self.name, format_kwargs_for_log(kwargs))

        video = await self._create_video(**kwargs)
        # Persist job_id right after a successful submit; a persistence failure raises → finally mark_failed.
        # On non-worker paths (grid / direct generation / tests) request.task_id is None, and persistence is skipped at the single point.
        # Also write back the domain actually requested this time: resume replays it, otherwise a mid-flight base_url change would query the old task on the new domain.
        await self._persist_provider_job_id(
            request, video.id, provider=PROVIDER_OPENAI, endpoint=self._request_base_url
        )
        final = await self._poll_until_complete(self._client, video.id, request.poll_timeout_seconds)

        # On the generate path, expired is a "provider error / input parameters expired" kind of failure;
        # raise RuntimeError so the worker does mark_failed (without the [resume_expired] prefix).
        if _video_status(final) is ProviderJobStatus.EXPIRED:
            raise RuntimeError(f"OpenAI Sora job expired during generate: {final.id}")

        return await self._download_and_build_result(self._client, final, request, kwargs)

    async def resume_video(self, job_id: str, request: VideoGenerationRequest) -> VideoGenerationResult:
        """Resume an already submitted OpenAI job: only poll + download, no videos.create; polling and retrieval replay the submit domain."""
        client = self._client_for(request)
        try:
            final = await self._poll_until_complete(client, job_id, request.poll_timeout_seconds)
        except Exception as exc:
            if _is_openai_not_found(exc):
                raise ResumeExpiredError(job_id=job_id, provider=PROVIDER_OPENAI) from exc
            raise

        # On the resume path, expired = the provider has forgotten it / input assets expired; classify as
        # [resume_expired] so the worker prefixes the error and no longer tries restart self-healing
        if _video_status(final) is ProviderJobStatus.EXPIRED:
            raise ResumeExpiredError(
                job_id=job_id,
                provider=PROVIDER_OPENAI,
                message=f"OpenAI Sora job expired: {final.id}",
            )

        return await self._download_and_build_result(client, final, request, {"seconds": str(request.duration_seconds)})

    async def _download_and_build_result(
        self, client: AsyncOpenAI, final, request: VideoGenerationRequest, kwargs: dict
    ) -> VideoGenerationResult:
        content = await self._download_content_with_retry(client, final.id)

        def _write():
            request.output_path.parent.mkdir(parents=True, exist_ok=True)
            request.output_path.write_bytes(content.content)

        await run_noninterruptible_sync(_write)
        await faststart_video_artifact(request.output_path)

        logger.info("OpenAI video download done: %s", request.output_path)

        return VideoGenerationResult(
            video_path=request.output_path,
            provider=PROVIDER_OPENAI,
            model=self._model,
            duration_seconds=int(
                final.seconds if final.seconds is not None else kwargs.get("seconds") or request.duration_seconds
            ),
            task_id=final.id,
        )

    @with_retry_async(retryable_errors=OPENAI_RETRYABLE_ERRORS)
    async def _create_video(self, **kwargs):
        """Only create the video task (with retries); polling is handled by _poll_until_complete itself."""
        return await self._client.videos.create(**kwargs)

    async def _poll_until_complete(self, client: AsyncOpenAI, video_id: str, poll_timeout_seconds: int):
        """Poll the task until its status normalizes to a terminal state.

        Does not reuse the SDK's client.videos.poll: it only recognizes in_progress/queued/completed/failed and would exit
        early against OpenAI-compatible gateways that return non-standard statuses (e.g. NOT_START), downloading tasks that are
        not ready.
        """
        # is_done is a pure predicate: succeeded / failed / expired all count as "terminal" so poll returns.
        # The caller (generate / resume_video) branches after getting the result:
        #   - succeeded → download
        #   - failed    → is_failed has already raised RuntimeError
        #   - expired   → the caller raises RuntimeError / ResumeExpiredError depending on generate vs resume context
        # Key invariant: is_failed does not recognize expired, so it does not override the caller's branching.
        return await poll_with_retry(
            poll_fn=lambda: client.videos.retrieve(video_id),
            is_done=lambda v: _video_status(v) in TERMINAL_PROVIDER_STATUSES,
            is_failed=lambda v: (
                f"Sora video generation failed: {_video_error_message(v)}"
                if _video_status(v) is ProviderJobStatus.FAILED
                else None
            ),
            max_wait=poll_timeout_seconds,
            retryable_errors=OPENAI_RETRYABLE_ERRORS,
            label="OpenAI",
            on_progress=lambda v, elapsed: logger.info(
                "OpenAI video generating... status: %s, waited %d seconds", v.status, int(elapsed)
            ),
        )

    async def _download_content_with_retry(self, client: AsyncOpenAI, video_id: str):
        """Retry the content download separately, so a download failure does not re-trigger video generation.

        SDK retrieval does not raise ``HTTPStatusError``, so fall back to judging by ``OPENAI_RETRYABLE_ERRORS``; the stop
        condition is still the shared artifact download budget.
        """
        return await with_artifact_retry(
            lambda: client.videos.download_content(video_id),
            label="OpenAI",
            retry_if=None,
            retryable_errors=OPENAI_RETRYABLE_ERRORS,
        )


def _encode_input_references(request: VideoGenerationRequest, model: str) -> list[tuple[str, bytes, str]]:
    images = read_video_images(request, model)
    paths = ([request.start_image] if request.start_image else []) + list(request.reference_images or [])
    return [images[Path(p)].multipart() for p in paths]


def _is_openai_not_found(exc: BaseException) -> bool:
    """Recognize OpenAI/Sora "job does not exist" responses (NotFoundError / HTTP 404).

    No ``"not found"`` / ``"expired"`` substring fallback: ``status='expired'`` is turned into ``ResumeExpiredError``
    directly by ``resume_video`` after polling returns a terminal state, and broad strings would misjudge business errors
    like ``"file not found in storage"`` as ghost tasks.
    """
    try:
        from openai import NotFoundError
    except ImportError:
        NotFoundError = None

    if NotFoundError is not None and isinstance(exc, NotFoundError):
        return True
    status_code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    return status_code == 404
