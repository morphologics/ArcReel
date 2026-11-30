"""OpenRouterImageBackend — OpenRouter unified image generation backend.

OpenRouter's image API is not the same as OpenAI's official one: it has no /images/edits; T2I and I2I both go
through the JSON endpoint ``POST {base_url}/images``, with reference images as data URIs in ``input_references``
and the response in ``data[].b64_json``. So this backend does not reuse the OpenAI SDK; request building follows
MiniMax's raw httpx pattern, and saving decodes within an uninterruptible section and converts everything to PNG.

Model capabilities come from the ``supported_parameters`` the model declares in ``GET {base_url}/images/models``
(cached on the backend instance: found results 1h, failed queries 60s). The reference image limit
(``input_references``) is handed via :meth:`reference_image_limit` to the orchestration layer to trim before
numbering; undeclared parameters (``n`` / ``seed``) are not sent. Size parameters adapt to the declaration
(OpenRouter treats ``size`` and ``resolution`` appearing together as a conflict and returns 400, so the two
parameter sets are mutually exclusive and only one can be chosen by declaration):

- Declares ``resolution`` (gemini / seedream / qwen / grok / krea families, also when ``size`` is declared too) →
  ``aspect_ratio`` + ``resolution`` (no size). The tier short edge maps to "the smallest tier ≥ the requested
  value" in the declared enum; omitted if it cannot be mapped.
- Does not declare ``resolution`` but declares ``size`` or ``aspect_ratio`` (gpt-image / recraft / mai families) →
  ``size`` (only enum values when a size enum is declared, otherwise an OpenAI-style WxH is synthesized) +
  ``aspect_ratio``, plus ``quality`` when declared.
- Model not listed or catalog query failed → only ``size`` is sent (same as OpenAI-compatible gateways), so
  generation is not interrupted by a query failure.
- Listed but declares none of size / aspect_ratio / resolution (e.g. wrapper models) → omit all size parameters and
  trust the model default.

usage only reports output and reference image counts per image; ``usage.cost`` in the response is not parsed.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

import httpx

from arcreel_market_core.aspect_size import (
    IMAGE_TIER_SHORT_EDGE,
    aspect_size,
    parse_aspect_ratio,
    resolution_to_short_edge,
)
from lib.backends.artifact_download_guard import artifact_http_client
from lib.backends.backend_runtime import read_reference_images, should_retry_submit, submit_post, with_artifact_retry
from lib.backends.image_backends.base import (
    BOTH_IMAGE_CAPABILITIES,
    ImageCapability,
    ImageCapabilityError,
    ImageGenerationRequest,
    ImageGenerationResult,
    ImageOutputFormatError,
    ImageOutputMissingError,
    download_image_to_path,
    per_image_usage,
)
from lib.backends.input_limits import excess_image_names
from lib.backends.openai_shared import OPENAI_IMAGE_QUALITY_MAP as _QUALITY_MAP
from lib.backends.providers import PROVIDER_OPENROUTER
from lib.backends.transport_layer import TransportLayer
from lib.infra.async_thread import run_noninterruptible_sync
from lib.infra.image_utils import convert_image_bytes_to_png
from lib.infra.logging_utils import format_kwargs_for_log
from lib.infra.retry import with_retry_async

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "openai/gpt-image-2.6-flare"
_MAX_REFERENCE_IMAGES = 16

#: Request paths (relative to base_url) of generation and the model catalog query. Path overrides (docs/adr/0101) recognize requests by these two default paths.
IMAGES_PATH = "/images"
MODELS_PATH = "/images/models"

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_RASTER_OUTPUT_FORMATS = frozenset({"png", "jpeg", "jpg", "webp"})

_HTTP_TIMEOUT = httpx.Timeout(300.0, connect=15.0)
#: The model catalog query is a lightweight metadata request with a tighter timeout; failure only affects parameter refinement, not generation
_MODELS_TIMEOUT = httpx.Timeout(15.0, connect=5.0)

# Tier → quality is case-insensitive (same rule as OpenAIImageBackend): custom tier words may be written
# "2k"/"4K "; without normalizing, size would parse but quality would be silently lost. Custom WxH (no tier) → None.
_QUALITY_MAP_CI = {k.lower(): v for k, v in _QUALITY_MAP.items()}

# Model catalog query results are cached on the backend instance: the instance is built from the provider config
# (base_url, key, path overrides), and on config change the caller invalidates the whole backend cache, so catalog
# results are discarded with it and never reused by another config. Found results (including "this model is not in
# the catalog") are cached 1h; query failures are also briefly cached as "not listed", so that when the catalog is
# unavailable each generation does not re-query and log another stack trace.
_MODEL_PARAMS_TTL_SECONDS = 3600.0
_MODEL_PARAMS_FAILURE_TTL_SECONDS = 60.0


def _quality_for(image_size: str | None) -> str | None:
    return _QUALITY_MAP_CI.get(image_size.strip().lower()) if image_size else None


def _enum_values(supported: dict, name: str) -> list[str]:
    """Get the value list of a declared enum ({"type": "enum", "values": [...]}); missing declaration / wrong shape → []."""
    spec = supported.get(name)
    values = spec.get("values") if isinstance(spec, dict) else None
    return [v for v in values if isinstance(v, str)] if isinstance(values, list) else []


def _range_bound(supported: dict, name: str, bound: str) -> int | None:
    """Get one end of a declared range ({"type": "range", "min": m, "max": n}, ``bound`` is min / max); missing → None."""
    spec = supported.get(name)
    if not isinstance(spec, dict):
        return None
    value = spec.get(bound)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _declared_reference_max(supported: dict | None) -> int | None:
    """Reference image limit declared by the catalog: ``0`` (no reference images) when the model is listed but does not declare ``input_references``;
    ``None`` (unknown) when the catalog is unavailable, the model is not listed, or the declaration has no limit.
    """
    if supported is None:
        return None
    if "input_references" not in supported:
        return 0
    value = _range_bound(supported, "input_references", "max")
    return None if value is None else min(max(value, 0), _MAX_REFERENCE_IMAGES)


def _effective_reference_limit(supported: dict | None) -> int:
    """实际按多少张裁剪：模型声明的上限封顶端点的 16 张；未显式声明上限时取 16。"""
    declared = _declared_reference_max(supported)
    return _MAX_REFERENCE_IMAGES if declared is None else declared


def _resolution_px(value: str) -> int | None:
    """Convert a resolution enum value to short-edge pixels ("512" → 512, "1K" / "1.5K" / "2K" → 1024 / 1536 / 2048)."""
    text = value.strip().upper()
    scale = 1
    if text.endswith("K"):
        text, scale = text[:-1], 1024
    try:
        px = round(float(text) * scale)
    except ValueError:
        return None
    return px if px > 0 else None


def _pick_resolution(values: list[str], short_edge: int | None) -> str | None:
    """Tier short edge → "the smallest tier ≥ the requested value" in the declared enum (never downgrade); if all tiers are below the request, take the largest."""
    if short_edge is None:
        return None
    candidates = sorted(px for v in values if (px := _resolution_px(v)) is not None)
    if not candidates:
        return None
    for px in candidates:
        if px >= short_edge:
            for v in values:
                if _resolution_px(v) == px:
                    return v
    for v in values:
        if _resolution_px(v) == candidates[-1]:
            return v
    return None


def _pick_aspect_ratio(values: list[str], aspect_ratio: str) -> str | None:
    """Project ratio → declared enum: an exact match (case-insensitive) wins, otherwise the numerically closest one."""
    candidates = [v for v in values if v.lower() != "auto"]
    lowered = {v.lower(): v for v in candidates}
    if aspect_ratio.lower() in lowered:
        return lowered[aspect_ratio.lower()]
    target_w, target_h = parse_aspect_ratio(aspect_ratio)
    target = target_w / target_h
    best: tuple[float, str] | None = None
    for v in candidates:
        try:
            w, h = parse_aspect_ratio(v)
        except ValueError:
            continue
        score = abs(w / h - target)
        if best is None or score < best[0]:
            best = (score, v)
    return best[1] if best else None


def _parse_size(value: str) -> tuple[int, int] | None:
    """Parse a size enum value into (width, height); non-WxH values such as "auto" → None."""
    w, sep, h = value.strip().lower().partition("x")
    if not sep or not w.isdigit() or not h.isdigit() or int(w) <= 0 or int(h) <= 0:
        return None
    return int(w), int(h)


def _pick_size(values: list[str], aspect_ratio: str, short_edge: int) -> str | None:
    """Pick one entry from the declared WxH enum: closest ratio first; within the same ratio, the smallest with short edge "≥ the requested value"; if all are below
    the request, take the largest. No parseable WxH in the enum → None.
    """
    parsed = [(v, dims) for v in values if (dims := _parse_size(v)) is not None]
    if not parsed:
        return None
    target_w, target_h = parse_aspect_ratio(aspect_ratio)
    target = target_w / target_h
    best_score = min(abs(w / h - target) for _, (w, h) in parsed)
    same_ratio = sorted(
        ((min(w, h), v) for v, (w, h) in parsed if abs(abs(w / h - target) - best_score) < 1e-9),
    )
    for edge, v in same_ratio:
        if edge >= short_edge:
            return v
    return same_ratio[-1][1]


def _resolve_model_params(supported: dict | None, image_size: str | None, aspect_ratio: str) -> dict[str, str]:
    """Send size parameters adaptively per the declaration; only one of the two mutually exclusive channels can be chosen (sending size+resolution together always gives 400)."""
    quality = _quality_for(image_size)
    if supported is None:
        # Model not listed / catalog unavailable: only send the OpenAI-style size, without any parameter lacking a declaration (such as quality)
        short = resolution_to_short_edge(image_size, tier_map=IMAGE_TIER_SHORT_EDGE)
        w, h = aspect_size(aspect_ratio, short, round_to=16)
        return {"size": f"{w}x{h}"}

    size_values = _enum_values(supported, "size")
    resolution_values = _enum_values(supported, "resolution")
    ratio_values = _enum_values(supported, "aspect_ratio")
    quality_values = _enum_values(supported, "quality")

    params: dict[str, str] = {}
    ratio = _pick_aspect_ratio(ratio_values, aspect_ratio) if ratio_values else None
    # size is computed from "the ratio actually sent": use the enum entry when ratio picked one, fall back to the requested
    # ratio only when none was picked; otherwise size would be computed for 2:3 while aspect_ratio says 9:16, the two
    # parameters contradict each other and model behavior is unpredictable.
    effective_ratio = ratio or aspect_ratio
    short = resolution_to_short_edge(image_size, tier_map=IMAGE_TIER_SHORT_EDGE)
    if resolution_values:
        # Declaring resolution takes this branch even if size is declared too: the two are mutually exclusive, size is not
        # sent. When ratio / resolution cannot be determined (tier cannot be mapped, extreme ratio outside the enum) each is
        # omitted, which is better than sending conflicting parameters and getting a 400.
        resolution = _pick_resolution(resolution_values, short)
        if resolution:
            params["resolution"] = resolution
        if ratio:
            params["aspect_ratio"] = ratio
    elif size_values or ratio:
        # Declares size or only aspect_ratio: WxH carries resolution, ratio locks the ratio. When a size enum is declared only
        # its values are sent: pick the closest WxH if any, send auto if only auto exists; only when size is undeclared is an
        # exact OpenAI-style WxH synthesized.
        size = _pick_size(size_values, effective_ratio, short)
        if size is None and size_values:
            size = next((v for v in size_values if v.strip().lower() == "auto"), None)
        if size is None and not size_values:
            w, h = aspect_size(effective_ratio, short, round_to=16)
            size = f"{w}x{h}"
        if size is not None:
            params["size"] = size
        if ratio:
            params["aspect_ratio"] = ratio
    if quality and quality_values and quality.lower() in {v.lower() for v in quality_values}:
        params["quality"] = quality
    return params


class OpenRouterImageBackend:
    """OpenRouter unified image backend: T2I and I2I both hit ``POST {base_url}/images``."""

    CHANNEL_CAPABILITIES: ClassVar[frozenset[ImageCapability]] = BOTH_IMAGE_CAPABILITIES
    CHANNEL_REFERENCE_LIMIT: ClassVar[int | None] = _MAX_REFERENCE_IMAGES
    CHANNEL_REFERENCE_LIMIT_HARD: ClassVar[bool] = True

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        transport_layer: TransportLayer | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._api_key = api_key or ""
        self._model = model or DEFAULT_MODEL
        # OpenRouter's base_url already contains /api/v1; do not apply ensure_openai_base_url's /v1 suffix
        self._base_url = (str(base_url).strip().rstrip("/") if base_url else "") or DEFAULT_BASE_URL
        # Path overrides (docs/adr/0101) rewrite by request path at the transport layer; both generation and catalog query requests go through it
        self._transport_layer = transport_layer
        # (clock expiry time, supported_parameters); None = not queried yet. Concurrent first queries are serialized by a
        # lock, so a late failure result does not overwrite an earlier success.
        self._clock = clock
        self._model_params: tuple[float, dict | None] | None = None
        self._model_params_lock = asyncio.Lock()

    @property
    def name(self) -> str:
        return PROVIDER_OPENROUTER

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[ImageCapability]:
        return set(self.CHANNEL_CAPABILITIES)

    async def reference_image_limit(self) -> int:
        """这个模型单请求可携带的参考图上限：目录声明的 ``input_references`` 上限，封顶 16。

        目录不可得、未收录或参考图槽位未声明上限时取端点的 16。已收录且未提供参考图槽位时为 0。
        """
        return _effective_reference_limit(await self._fetch_supported_params())

    async def remote_reference_image_limit(self) -> int | None:
        """远端目录显式声明的参考图上限（封顶 16）；远端未声明或目录不可得时返回 ``None`` 沿用本地冻结上限。"""
        return _declared_reference_max(await self._fetch_supported_params())

    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        supported = await self._fetch_supported_params()
        refs = self._fit_references(request.reference_images, supported)

        input_references = await asyncio.to_thread(self._encode_references, refs)
        payload: dict = {"model": self._model, "prompt": request.prompt}
        # Parameters (n / seed) not declared by a model listed in the catalog are not sent: undeclared parameters get rejected; when not listed they are sent as usual
        if supported is None or "n" in supported:
            payload["n"] = 1
        payload.update(_resolve_model_params(supported, request.image_size, request.aspect_ratio))
        if request.seed is not None and (supported is None or "seed" in supported):
            payload["seed"] = request.seed
        # The artifact path is always .png: when the model declares png as an option, request png directly to skip
        # transcoding after saving; when the declared formats include no raster format (e.g. SVG only), the artifact can never
        # become PNG, so reject before submitting this billed request
        output_formats = [v.lower() for v in _enum_values(supported, "output_format")] if supported else []
        if "png" in output_formats:
            payload["output_format"] = "png"
        elif output_formats and not _RASTER_OUTPUT_FORMATS.intersection(output_formats):
            raise ImageOutputFormatError(model=self._model, media_type="/".join(output_formats))
        if input_references:
            payload["input_references"] = input_references

        body = await self._submit(payload)
        await self._persist_image(body, request.output_path)
        logger.info("OpenRouter image generated: %s", request.output_path)
        return ImageGenerationResult(
            image_path=request.output_path,
            provider=PROVIDER_OPENROUTER,
            model=self._model,
            # Usage contract (docs/adr/0100): report output and the actually sent reference image counts per image
            usage=per_image_usage(output_images=1, input_images=len(input_references)),
        )

    def _fit_references(self, refs: list, supported: dict | None) -> list:
        """按目录声明核对参考图：模型不收参考图、必须带参考图或张数超出上限时报错，不截断。

        编排层按 :meth:`reference_image_limit` 校验后渲染「图N」编号。目录变化或直接调用通道时，
        提交前仍须按当前模型上限校验完整输入。
        """
        if supported is not None:
            if refs and _declared_reference_max(supported) == 0:
                # The catalog lists the model but declares no reference images or a limit of 0: no provider accepts reference images
                raise ImageCapabilityError(
                    "image_endpoint_mismatch_no_i2i",
                    model=self._model,
                    detail=f"model {self._model} declares no input_references",
                )
            declared_min = _range_bound(supported, "input_references", "min") or 0
            if not refs and declared_min > 0:
                raise ImageCapabilityError("image_endpoint_mismatch_no_t2i", model=self._model)
        limit = _effective_reference_limit(supported)
        if len(refs) > limit:
            raise ImageCapabilityError(
                "image_reference_images_exceeded",
                names=excess_image_names(limit, len(refs), (ref.path for ref in refs)),
                model=self._model,
                limit=limit,
                count=len(refs),
            )
        return refs

    async def _fetch_supported_params(self) -> dict | None:
        """Query the model's supported_parameters (cached on the instance); None when the catalog is unavailable or does not include the model.

        Network errors and non-2xx only affect parameter refinement: generation proceeds with the size fallback and is not
        interrupted by the query failure.
        """
        cached = self._model_params
        if cached and self._clock() < cached[0]:
            return cached[1]
        async with self._model_params_lock:
            cached = self._model_params
            if cached and self._clock() < cached[0]:
                return cached[1]
            supported, ttl = await self._query_supported_params()
            self._model_params = (self._clock() + ttl, supported)
            return supported

    async def _query_supported_params(self) -> tuple[dict | None, float]:
        """Query the model catalog once, returning (supported_parameters, cache duration of the result)."""
        try:
            async with artifact_http_client(timeout=_MODELS_TIMEOUT, transport_layer=self._transport_layer) as client:
                resp = await client.get(
                    f"{self._base_url}{MODELS_PATH}",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                )
                resp.raise_for_status()
                items = (resp.json() or {}).get("data") or []
        except Exception:
            logger.warning(
                "OpenRouter model catalog lookup failed, treating the model as unlisted for %ds: model=%s",
                int(_MODEL_PARAMS_FAILURE_TTL_SECONDS),
                self._model,
                exc_info=True,
            )
            return None, _MODEL_PARAMS_FAILURE_TTL_SECONDS
        for item in items:
            if isinstance(item, dict) and item.get("id") == self._model:
                raw = item.get("supported_parameters")
                return (raw if isinstance(raw, dict) else None), _MODEL_PARAMS_TTL_SECONDS
        return None, _MODEL_PARAMS_TTL_SECONDS

    def _encode_references(self, refs) -> list[dict]:
        """Encode reference images as data URIs; fail loudly if any one cannot be read.

        The prompt refers to reference images as "image N" by array position; skipping a missing image would shift the
        following ones forward and point at the wrong positions, while generation is billed as usual. So all unreadable
        reference images are collected and reported together as image_reference_images_unreadable.
        """
        return [
            {"type": "image_url", "image_url": {"url": image.data_uri()}}
            for image in read_reference_images((ref.path for ref in refs), self.model)
        ]

    @with_retry_async(retry_if=should_retry_submit)
    async def _submit(self, payload: dict) -> Any:
        """Single-step image generation POST (non-idempotent "create image + bill"); returns the parsed response body.

        The retry scope is strictly limited to this method and excludes saving, so a save failure does not trigger a
        whole-flow retry that would create and bill the image twice. submit_post turns ambiguous transport errors into an
        AmbiguousSubmitError terminal failure to avoid double billing; >=400 raises HTTPStatusError for
        should_retry_submit to route by status code.
        """
        log_view = {**payload, "prompt": payload.get("prompt", "")[:80]}
        logger.info("Calling %s image API kwargs=%s", self.name, format_kwargs_for_log(log_view))
        async with artifact_http_client(timeout=_HTTP_TIMEOUT, transport_layer=self._transport_layer) as client:
            resp = await submit_post(
                lambda: client.post(
                    f"{self._base_url}{IMAGES_PATH}",
                    json=payload,
                    headers={"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"},
                ),
                provider=PROVIDER_OPENROUTER,
            )
            return resp.json()

    async def _persist_image(self, body: Any, output_path: Path) -> None:
        items = body.get("data") if isinstance(body, dict) else None
        first = items[0] if isinstance(items, list) and items else None
        if not isinstance(first, dict) or not (first.get("b64_json") or first.get("url")):
            raise ImageOutputMissingError(model=self._model)
        media_type = first.get("media_type") if isinstance(first.get("media_type"), str) else None
        b64 = first.get("b64_json")
        # The provider has returned and this call is billed: saving and PNG conversion run to completion in an
        # uninterruptible section; cancellation must not lose the paid artifact
        # (docs/standards/backend.md "the accounting section after the provider returns is uninterruptible").
        if b64:

            def _decode_and_save() -> None:
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(base64.b64decode(b64))
                self._ensure_png(output_path, media_type)

            await run_noninterruptible_sync(_decode_and_save)
            return
        # Fetch failures are retried only at the download layer, never falling back to rerunning the already billed image request
        await with_artifact_retry(lambda: download_image_to_path(first["url"], output_path), label="OpenRouter image")
        await run_noninterruptible_sync(self._ensure_png, output_path, media_type)

    def _ensure_png(self, output_path: Path, media_type: str | None) -> None:
        """The artifact path is always .png: raster formats such as JPEG / WebP are converted to PNG when saving; if conversion is impossible (e.g. SVG), raise rather than leave an artifact with a mislabeled format."""
        content = output_path.read_bytes()
        if content.startswith(_PNG_SIGNATURE):
            return
        try:
            png = convert_image_bytes_to_png(content)
        except ValueError:
            # If it cannot become a raster image, do not keep the content: format and .png extension would mismatch and downstream would misread it as PNG
            # unconvertible provider output just written to the staging path
            output_path.unlink(missing_ok=True)  # hard-delete: temp -- 刚写入暂存路径、无法转换的供应商输出
            raise ImageOutputFormatError(model=self._model, media_type=media_type or "unknown") from None
        logger.info("OpenRouter returned %s, converted to PNG: %s", media_type or "a non-PNG image", output_path)
        output_path.write_bytes(png)
