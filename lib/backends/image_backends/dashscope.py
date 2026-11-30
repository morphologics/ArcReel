"""DashScopeImageBackend — Alibaba Bailian Qwen-Image / Wanxiang image generation backend (synchronous).

Uses the native multimodal-generation/generation synchronous endpoint; T2I and I2I share the same request body, differing
only in whether content includes an image element. Covers the qwen-image-2.0 fusion series, the qwen-image-edit editing
series and the wan2.7-image series. The schema follows the first-hand official docs listed in docs/api-docs/providers/dashscope.md.
"""

from __future__ import annotations

import asyncio
import logging
from typing import ClassVar

from arcreel_market_core.aspect_size import IMAGE_TIER_SHORT_EDGE, aspect_size, resolution_to_short_edge
from lib.backends.artifact_download_guard import artifact_http_client
from lib.backends.backend_runtime import read_reference_images, should_retry_submit, submit_post
from lib.backends.dashscope_shared import (
    dashscope_headers,
    dashscope_native_base_url,
    extract_image_url,
    resolve_dashscope_api_key,
    safe_body_for_log,
)
from lib.backends.image_backends.base import (
    BOTH_IMAGE_CAPABILITIES,
    ImageCapability,
    ImageCapabilityError,
    ImageGenerationRequest,
    ImageGenerationResult,
    ImageRequestFacts,
    download_image_to_path,
    per_image_usage,
)
from lib.backends.providers import PROVIDER_DASHSCOPE
from lib.backends.transport_layer import TransportLayer
from lib.billing.metering import Usage
from lib.infra.logging_utils import format_kwargs_for_log
from lib.infra.retry import with_retry_async

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "qwen-image-2.1-pro"

_IMAGE_ENDPOINT = "/services/aigc/multimodal-generation/generation"

# Default short edge per family when resolution is missing. The ratio always comes from aspect_ratio; arcreel_market_core.aspect_size computes the exact ratio
# within each family's pixel constraints (see docs/adr/0011), rather than static pixel tables with ratio deviations:
#   - qwen fusion series native default 2048²; wan defaults to the 2K tier; the editing series is naturally capped by max_long_edge.
_DEFAULT_WAN_BUDGET = "2K"
_DEFAULT_SHORT_FUSION = 2048
_DEFAULT_SHORT_WAN = 1440
_DEFAULT_SHORT_EDIT = 2048

# Standard tier total pixel budget (non-pro / non-text-to-image limit) = 2048×2048; beyond that requires wan2.7-image-pro text-to-image (4K=4096×4096)
_STANDARD_PIXEL_BUDGET = 2048 * 2048
_FOURK_PIXEL_BUDGET = 4096 * 4096
_EDIT_MAX_LONG_EDGE = 2048
_DASHSCOPE_MAX_RATIO = 8.0
# Since the editing series has width and height both ∈ [512, 2048], the max expressible ratio is 2048/512 = 4:1 (narrower than the generation series)
_EDIT_MAX_RATIO = 4.0


class DashScopeImageBackend:
    """Alibaba Bailian image backend (synchronous multimodal endpoint)."""

    CHANNEL_CAPABILITIES: ClassVar[frozenset[ImageCapability]] = BOTH_IMAGE_CAPABILITIES
    CHANNEL_REFERENCE_LIMIT: ClassVar[int | None] = None

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        http_timeout: float = 120.0,
        transport_layer: TransportLayer | None = None,
    ) -> None:
        self._api_key = resolve_dashscope_api_key(api_key)
        self._base_url = dashscope_native_base_url(base_url)
        self._model = model or DEFAULT_MODEL
        self._http_timeout = http_timeout
        self._transport_layer = transport_layer

    @staticmethod
    def _exceeds_standard_budget(size: str) -> bool:
        """Whether size exceeds the standard tier total pixel budget (2048×2048).

        Per the docs: output beyond 2048×2048 is only supported by wan2.7-image-pro text-to-image (4K tier = 4096×4096). Tiers
        "1K"/"2K" are within budget, "4K" exceeds it; pixel values are judged by "total pixels > budget", so number forms like
        "4096*4096" / "3000*3000" can't bypass the gate by only recognizing the literal "4K" (this computes total pixels from
        the ratio, so legitimate narrow sizes like "4096*512" aren't wrongly rejected).
        """
        normalized = size.strip().upper()
        if normalized in ("1K", "2K"):
            return False
        if normalized == "4K":
            return True
        for sep in ("*", "X", "×"):
            if sep in normalized:
                parts = normalized.split(sep, 1)
                try:
                    return int(parts[0]) * int(parts[1]) > _STANDARD_PIXEL_BUDGET
                except ValueError:
                    return False
        return False

    @property
    def name(self) -> str:
        return PROVIDER_DASHSCOPE

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[ImageCapability]:
        return set(self.CHANNEL_CAPABILITIES)

    async def reference_image_limit(self) -> int | None:
        return self.CHANNEL_REFERENCE_LIMIT

    @staticmethod
    def estimate_usage(facts: ImageRequestFacts) -> Usage:
        """The estimate only reports the image count: Bailian images have a uniform per-image price, and size doesn't affect cost."""
        return per_image_usage(output_images=1, input_images=facts.reference_count)

    @with_retry_async(retry_if=should_retry_submit)
    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        has_refs = bool(request.reference_images)
        size = self._resolve_size(request, has_refs)
        content = await asyncio.to_thread(self._build_content, request, has_refs)

        parameters: dict = {
            "n": 1,
            "watermark": False,
            # ArcReel script prompts are already LLM-refined descriptions; disable smart rewriting to keep the original intent
            "prompt_extend": False,
            "size": size,
        }
        if request.seed is not None:
            parameters["seed"] = request.seed

        payload = {
            "model": self._model,
            "input": {"messages": [{"role": "user", "content": content}]},
            "parameters": parameters,
        }

        logger.info(
            "Calling %s image API model=%s body=%s",
            self.name,
            self._model,
            format_kwargs_for_log(safe_body_for_log(payload)),
        )
        async with artifact_http_client(timeout=self._http_timeout, transport_layer=self._transport_layer) as client:
            # Synchronous image generation is a non-idempotent "create image + bill" POST: submit_post turns ambiguous transport errors (request may have arrived
            # but the response was lost in transit) into a terminal AmbiguousSubmitError, avoiding double billing from automatic retries; >=400 logs the body
            # + raises HTTPStatusError (keeping status_code so the choke point can recognize 413 for downgrade), for should_retry_submit
            # to route by status code -- 4xx fail-fast, 5xx/429 retried.
            resp = await submit_post(
                lambda: client.post(
                    f"{self._base_url}{_IMAGE_ENDPOINT}",
                    json=payload,
                    headers=dashscope_headers(self._api_key),
                ),
                provider=PROVIDER_DASHSCOPE,
            )
            data = resp.json()

        url = extract_image_url(data)
        await download_image_to_path(url, request.output_path)
        logger.info("DashScope image generation complete: %s", request.output_path)

        return ImageGenerationResult(
            image_path=request.output_path,
            provider=PROVIDER_DASHSCOPE,
            model=self._model,
            image_uri=url,
            usage=per_image_usage(
                output_images=1,
                input_images=sum(1 for part in content if "image" in part),
                dimensions={"resolution": size},
            ),
        )

    def _resolve_size(self, request: ImageGenerationRequest, has_refs: bool) -> str:
        """Compute width*height with "ratio first, resolution second".

        The ratio always comes from aspect_ratio; image_size (tier word / custom width*height / None) only decides the
        resolution's short edge, and a custom value has its own ratio stripped (taking min). Each family is capped precisely by
        its own pixel constraints:
          - wan family: method-2 pixel values (any accepted, aligned to 16), total pixels ≤ standard 2048² / 4K 4096²;
            never pass a tier word down (wan text-to-image would be forced to output a square, losing the ratio).
          - qwen-image-2.0 fusion series: total pixels ∈ [512², 2048²], width and height freely set.
          - qwen-image-edit-plus / -max editing series: width and height both ∈ [512, 2048].
        The classic series (qwen-image / -plus / -max) only has 5 fixed tiers and doesn't accept arbitrary pixels; it has no
        registered preset, isn't recommended, and isn't covered by this mechanism (see docs/adr/0011).
        """
        explicit = (request.image_size or "").strip()
        aspect = request.aspect_ratio

        short = resolution_to_short_edge(
            explicit or None, tier_map=IMAGE_TIER_SHORT_EDGE, default_short=_DEFAULT_SHORT_FUSION
        )
        w, h = aspect_size(
            aspect, short, round_to=16, max_total_pixels=_STANDARD_PIXEL_BUDGET, max_ratio=_DASHSCOPE_MAX_RATIO
        )
        return f"{w}*{h}"

    def _build_content(self, request: ImageGenerationRequest, has_refs: bool) -> list[dict]:
        content: list[dict] = []
        if has_refs:
            data_uris = [
                image.data_uri()
                for image in read_reference_images((ref.path for ref in request.reference_images), self.model)
            ]
            content.extend({"image": uri} for uri in data_uris)
        content.append({"text": request.prompt})
        return content


class DashScopeWanImageBackend(DashScopeImageBackend):
    """Wan 任意像素请求，带参考图时只用标准像素预算。"""

    def _resolve_size(self, request: ImageGenerationRequest, has_refs: bool) -> str:
        explicit = (request.image_size or "").strip()
        aspect = request.aspect_ratio
        budget_word = explicit or _DEFAULT_WAN_BUDGET
        exceeds = self._exceeds_standard_budget(budget_word)
        if exceeds and has_refs:
            raise ImageCapabilityError("image_dashscope_4k_t2i_only", model=self._model)
        max_total = _FOURK_PIXEL_BUDGET if exceeds else _STANDARD_PIXEL_BUDGET
        short = resolution_to_short_edge(
            explicit or None, tier_map=IMAGE_TIER_SHORT_EDGE, default_short=_DEFAULT_SHORT_WAN
        )
        w, h = aspect_size(aspect, short, round_to=16, max_total_pixels=max_total, max_ratio=_DASHSCOPE_MAX_RATIO)
        return f"{w}*{h}"


class DashScopeQwenEditImageBackend(DashScopeImageBackend):
    """Qwen 编辑请求：宽高均不超过 2048。"""

    def _resolve_size(self, request: ImageGenerationRequest, has_refs: bool) -> str:
        explicit = (request.image_size or "").strip()
        aspect = request.aspect_ratio
        short = resolution_to_short_edge(
            explicit or None, tier_map=IMAGE_TIER_SHORT_EDGE, default_short=_DEFAULT_SHORT_EDIT
        )
        w, h = aspect_size(aspect, short, round_to=16, max_long_edge=_EDIT_MAX_LONG_EDGE, max_ratio=_EDIT_MAX_RATIO)
        return f"{w}*{h}"


DASHSCOPE_IMAGE_BACKENDS = {
    "dashscope-qwen-image": DashScopeImageBackend,
    "dashscope-wan-image": DashScopeWanImageBackend,
    "dashscope-qwen-image-edit": DashScopeQwenEditImageBackend,
}
