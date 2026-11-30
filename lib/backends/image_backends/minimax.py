"""MiniMax（海螺）图像生成后端，两条同步调用通道。

- ``MiniMaxImageBackend``（端点 ``minimax-image``，image-01）：走 OpenAI 兼容 base 上的原生
  /image_generation 同步端点：单次 POST 直接返回图片 URL（24h 有效）或 base64，立即落地为本地资产。
  T2I 与 I2I 共用同一请求体，I2I 经 subject_reference 单脸参考驱动多场景角色一致性立绘。尺寸用
  width/height（512–2048、8 倍数），按「比例优先、清晰度其次」从项目 aspect_ratio + image_size 精确算出。
- ``MiniMaxH3ImageBackend``（端点 ``minimax-h3-image``，MiniMax-H3-Image 系列）：文生图走 JSON 的
  /images/generations，带参考图走 multipart 的 /images/edits（``image[]`` 按传入顺序，1–16 张）。
  响应与 OpenAI Images 同形（``data[]`` 的 url / b64_json），用量按 token 拆分回报。
"""

from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path
from typing import ClassVar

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
    ImageOutputMissingError,
    ImageRequestFacts,
    download_image_to_path,
    per_image_usage,
)
from lib.backends.input_limits import excess_image_names
from lib.backends.minimax_shared import (
    extract_image_base64,
    extract_image_url,
    minimax_failure_reason,
    minimax_headers,
    minimax_text_base_url,
    resolve_minimax_api_key,
    safe_body_for_log,
)
from lib.backends.providers import PROVIDER_MINIMAX
from lib.backends.transport_layer import TransportLayer
from lib.billing.metering import Usage
from lib.infra.async_thread import run_noninterruptible_sync
from lib.infra.logging_utils import format_kwargs_for_log
from lib.infra.retry import with_retry_async

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "image-01"

_IMAGE_ENDPOINT = "/image_generation"

# image-01 width and height are both in [512, 2048] and must be divisible by 8; the most extreme expressible ratio is 2048/512 = 4:1.
_MIN_EDGE = 512
_MAX_EDGE = 2048
_ROUND_TO = 8
_MAX_RATIO = 4.0

# Default short edge when image_size is missing (2K tier); after the max_long_edge=2048 cap, portrait gives 1152*2048.
_DEFAULT_SHORT = 1440

# image-01 single-face reference: subject_reference takes only the first reference image to drive character consistency.
_SUBJECT_REF_LIMIT = 1


def _clamp_edge(value: int) -> int:
    """Clamp one edge in pixels to [512, 2048]. Both ends are multiples of 8, so the clamped value still satisfies divisibility by 8."""
    return max(_MIN_EDGE, min(_MAX_EDGE, value))


class MiniMaxImageBackend:
    """MiniMax image backend (single-step synchronous image_generation endpoint)."""

    CHANNEL_CAPABILITIES: ClassVar[frozenset[ImageCapability]] = BOTH_IMAGE_CAPABILITIES
    CHANNEL_REFERENCE_LIMIT: ClassVar[int | None] = _SUBJECT_REF_LIMIT
    CHANNEL_REFERENCE_LIMIT_HARD: ClassVar[bool] = True

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        http_timeout: float = 120.0,
        transport_layer: TransportLayer | None = None,
    ) -> None:
        self._api_key = resolve_minimax_api_key(api_key)
        self._base_url = minimax_text_base_url(base_url)
        self._model = model or DEFAULT_MODEL
        self._http_timeout = http_timeout
        self._transport_layer = transport_layer

    @property
    def name(self) -> str:
        return PROVIDER_MINIMAX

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
        """The estimate reports only the image count: image-01 has a flat per-image price; size does not affect cost."""
        refs = facts.reference_count
        return per_image_usage(output_images=1, input_images=refs)

    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        # The orchestration layer has no retry: the non-idempotent "create image + bill" submit and the idempotent result
        # download are isolated into their own retry scopes (_submit / _download_result), so a download failure never falls
        # back to rerunning the generation POST and billing twice.
        width, height = self._resolve_dimensions(request)

        payload: dict = {
            "model": self._model,
            "prompt": request.prompt,
            "width": width,
            "height": height,
            "response_format": "url",
            "n": 1,
            # ArcReel script prompts are already LLM-refined descriptions; turn off smart rewriting to keep the original intent.
            "prompt_optimizer": False,
        }
        if request.seed is not None:
            payload["seed"] = request.seed
        if request.reference_images:
            # Reading reference images from disk + base64 encoding (possibly several MB) is offloaded to a thread to avoid
            # blocking the event loop; a single to_thread runs the whole sync helper to minimize thread scheduling overhead.
            payload["subject_reference"] = await asyncio.to_thread(self._build_subject_reference, request)

        data = await self._submit(payload)
        image_uri = await self._persist_image(data, request.output_path)
        logger.info("MiniMax image generated: %s", request.output_path)

        return ImageGenerationResult(
            image_path=request.output_path,
            provider=PROVIDER_MINIMAX,
            model=self._model,
            image_uri=image_uri,
            usage=per_image_usage(
                output_images=1,
                input_images=len(payload.get("subject_reference", [])),
                dimensions={"resolution": f"{width}x{height}"},
            ),
        )

    @with_retry_async(retry_if=should_retry_submit)
    async def _submit(self, payload: dict) -> dict:
        """Single-step image generation POST (non-idempotent "create image + bill"); returns the parsed response body.

        The retry scope is strictly limited to this method and excludes the download, so a download failure does not
        trigger a whole-flow retry that would create and bill the image twice. submit_post turns ambiguous transport errors
        into an AmbiguousSubmitError terminal failure to avoid double billing; >=400 logs the body + raises HTTPStatusError
        (keeping status_code so the choke-point layer can recognize 413 and downgrade the tier), and should_retry_submit
        routes it by status code.
        """
        logger.info(
            "Calling %s image API model=%s body=%s",
            self.name,
            self._model,
            format_kwargs_for_log(safe_body_for_log(payload)),
        )
        async with artifact_http_client(timeout=self._http_timeout, transport_layer=self._transport_layer) as client:
            resp = await submit_post(
                lambda: client.post(
                    f"{self._base_url}{_IMAGE_ENDPOINT}",
                    json=payload,
                    headers=minimax_headers(self._api_key),
                ),
                provider=PROVIDER_MINIMAX,
            )
            return resp.json()

    def _resolve_dimensions(self, request: ImageGenerationRequest) -> tuple[int, int]:
        """Compute (width, height) by "aspect ratio first, resolution second".

        The ratio always comes from aspect_ratio; image_size (tier word / custom width*height / None) only decides the
        resolution short edge, and a custom value has its own ratio stripped (take min). The short edge is first clamped to
        ≥ _MIN_EDGE before computing the size; otherwise a too-small short edge would make aspect_size produce an edge
        <512, and _clamp_edge clamping width and height independently would then break the ratio (e.g. 16:9 degrading into
        a 512x512 1:1). The result is divisible by 8 with the long edge capped at 2048, and each edge still goes through
        _clamp_edge into [512, 2048] as a fallback.
        """
        short = max(
            _MIN_EDGE,
            resolution_to_short_edge(
                request.image_size or None, tier_map=IMAGE_TIER_SHORT_EDGE, default_short=_DEFAULT_SHORT
            ),
        )
        w, h = aspect_size(
            request.aspect_ratio, short, round_to=_ROUND_TO, max_long_edge=_MAX_EDGE, max_ratio=_MAX_RATIO
        )
        return _clamp_edge(w), _clamp_edge(h)

    def _build_subject_reference(self, request: ImageGenerationRequest) -> list[dict]:
        """构建单脸参考；拒绝超量或不可读输入，避免丢图后照常计费。"""
        refs = request.reference_images
        if len(refs) > _SUBJECT_REF_LIMIT:
            raise ImageCapabilityError(
                "image_reference_images_exceeded",
                names=excess_image_names(_SUBJECT_REF_LIMIT, len(refs), (ref.path for ref in refs)),
                model=self._model,
                limit=self.CHANNEL_REFERENCE_LIMIT,
                count=len(refs),
            )
        image_file = read_reference_images([refs[0].path], self.model)[0].data_uri()
        return [{"type": "character", "image_file": image_file}]

    async def _persist_image(self, data: dict, output_path: Path) -> str | None:
        """Save the image_generation response as a local file; returns the remote URL (None for the base64 path).

        First check base_resp for a business error (200 + non-zero status_code), then prefer the URL (download immediately,
        before the 24h expiry); if the URL is missing, fall back to decoding base64 and writing it; if both are empty, raise.
        """
        reason = minimax_failure_reason(data)
        if reason:
            raise RuntimeError(reason)

        url = extract_image_url(data)
        if url:
            await self._download_result(url, output_path)
            return url

        b64 = extract_image_base64(data)
        if b64:
            await _write_base64_image(b64, output_path)
            return None

        # Log the full response body for diagnosis, but do not embed it in the exception message, so substrings in the body
        # such as "503"/"timeout" are not misjudged retryable by the default should_retry (the repo decides retries by status
        # code, not by string).
        logger.error("MiniMax image response is missing image_urls/image_base64: %s", data)
        raise RuntimeError("MiniMax image response is missing image_urls/image_base64")

    async def _download_result(self, url: str, output_path: Path) -> None:
        """Download the issued result image URL (idempotent GET) using the shared artifact download budget.

        Transient failures are retried at this layer, never falling back to rerunning the non-idempotent generation POST.
        The shared predicate also treats 403/404 as retryable: an artifact URL just issued at terminal state may not have
        propagated in object storage yet. Other 4xx are deterministic failures.
        Downloads are more lenient than generation (a failure does not waste generation quota), so the budget is much
        larger than for the generation phase.
        """
        await with_artifact_retry(lambda: download_image_to_path(url, output_path), label="MiniMax image")


H3_ENDPOINT = "minimax-h3-image"
H3_DEFAULT_MODEL = "MiniMax-H3-Image"
H3_GENERATIONS_PATH = "/images/generations"
H3_EDITS_PATH = "/images/edits"

_H3_REFERENCE_LIMIT = 16
_H3_HTTP_TIMEOUT_SECONDS = 600.0
_H3_AREA_TIERS: tuple[str, ...] = ("1K", "2K", "4K")
_H3_DEFAULT_AREA = "2K"
_H3_SUPPORTED_AREAS = ", ".join(_H3_AREA_TIERS)
_H3_MAX_RATIO_TERM = 300
_H3_MAX_RATIO = 3
_H3_SUPPORTED_RATIOS = f"1:{_H3_MAX_RATIO} – {_H3_MAX_RATIO}:1"
_H3_MIN_PIXELS = 655_360
_H3_MAX_PIXELS = 20_000_000
_H3_SIZE_ROUND_TO = 8
_H3_OUTPUT_FORMATS: dict[str, str] = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}
_H3_REFERENCE_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
}


def _should_retry_h3_submit(exc: Exception) -> bool:
    """H3 生成提交的重试谓词：只重试请求确定没被受理的失败。

    提交不幂等：请求送达后，客户端超时或断开，服务端仍会生成并对成功的图片计费。传输错误沿用
    ``should_retry_submit``，只重试连接建立失败这类请求确定未送达的情形，歧义态由 ``submit_post``
    转成终态失败。HTTP 状态只重试 429（每分钟出图数或套餐额度超限，请求未被受理）；5xx、408 可能
    来自网关在服务端仍在生成时断开，一律不重试。
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429
    return should_retry_submit(exc)


def _h3_aspect_ratio(aspect_ratio: str, model: str) -> tuple[int, int]:
    """项目比例约简后的 (X, Y)；超出 H3 受理范围时在提交前报错。"""
    aw, ah = parse_aspect_ratio(aspect_ratio)
    if max(aw, ah) > _H3_MAX_RATIO_TERM or max(aw, ah) > _H3_MAX_RATIO * min(aw, ah):
        raise ImageCapabilityError(
            "image_aspect_ratio_not_supported",
            model=model,
            aspect_ratio=aspect_ratio,
            supported=_H3_SUPPORTED_RATIOS,
        )
    return aw, ah


def _h3_size_params(image_size: str | None, aspect_ratio: str, model: str) -> dict[str, str]:
    """按「比例优先、清晰度其次」给出 H3 的尺寸字段。

    档位词（1K / 2K / 4K，大小写不敏感）与缺省值发送 ``aspect_ratio`` + ``area``，由服务端按比例算宽高；
    自定义宽x高只取短边，按项目比例算出 ``size``，此时不带 ``aspect_ratio`` 与 ``area``（两者同发即 400）。
    其余档位（如 512px）与越界面积在提交前报错，不夹取、不改写成别的档位。
    """
    aw, ah = _h3_aspect_ratio(aspect_ratio, model)
    value = (image_size or "").strip()
    if not value or value.upper() in _H3_AREA_TIERS:
        return {"aspect_ratio": f"{aw}:{ah}", "area": value.upper() or _H3_DEFAULT_AREA}

    unsupported = ImageCapabilityError(
        "image_resolution_not_supported", model=model, resolution=value, supported=_H3_SUPPORTED_AREAS
    )
    if value.lower() in {tier.lower() for tier in IMAGE_TIER_SHORT_EDGE}:
        raise unsupported
    short = resolution_to_short_edge(value, tier_map={}, default_short=0)
    if short <= 0:
        raise unsupported
    width, height = aspect_size(aspect_ratio, short, round_to=_H3_SIZE_ROUND_TO)
    if not _H3_MIN_PIXELS <= width * height <= _H3_MAX_PIXELS:
        raise unsupported
    return {"size": f"{width}x{height}"}


def _h3_resolution_dimension(params: dict[str, str]) -> dict[str, object]:
    """请求里决定清晰度的字段作为选择维度：显式宽x高取 ``size``，否则取 ``area`` 档位。"""
    return {"resolution": params.get("size") or params["area"]}


def _h3_token_counts(payload: dict) -> tuple[int | None, int | None, int | None]:
    """从响应 ``usage`` 取 (文字输入, 参考图输入, 图片输出) token；拿不到输出 token 时三项都为 None。

    文字输入含提示词增强消耗的 token，参考图输入在文生图时为 0。输出 token 优先取
    ``output_tokens_details.image_tokens``，缺失时取 ``output_tokens``。
    """
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None, None, None
    in_details = usage.get("input_tokens_details")
    out_details = usage.get("output_tokens_details")
    in_details = in_details if isinstance(in_details, dict) else {}
    out_details = out_details if isinstance(out_details, dict) else {}

    def _int(value: object) -> int | None:
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    image_out = _int(out_details.get("image_tokens"))
    if image_out is None:
        image_out = _int(usage.get("output_tokens"))
    text_in = _int(in_details.get("text_tokens"))
    image_in = _int(in_details.get("image_tokens"))
    if image_out is None or (text_in is None and image_in is None):
        return None, None, None
    return text_in, image_in, image_out


def _h3_safe_log_view(fields: dict, reference_count: int) -> dict:
    """请求日志视图：标量字段原样，提示词只记长度，参考图只记张数。"""
    view = safe_body_for_log(fields)
    if reference_count:
        view["image"] = f"<{reference_count} files>"
    return view


class MiniMaxH3ImageBackend:
    """MiniMax H3 图像后端：文生图 /images/generations（JSON），参考图编辑 /images/edits（multipart）。

    提交与下载分属两段重试：生成 POST 只在请求确定未被受理时重试；结果 URL 的下载在产物下载预算内
    单独重试，失败不会重新提交生成。
    """

    CHANNEL_CAPABILITIES: ClassVar[frozenset[ImageCapability]] = BOTH_IMAGE_CAPABILITIES
    CHANNEL_REFERENCE_LIMIT: ClassVar[int | None] = _H3_REFERENCE_LIMIT
    CHANNEL_REFERENCE_LIMIT_HARD: ClassVar[bool] = True

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        http_timeout: float = _H3_HTTP_TIMEOUT_SECONDS,
        transport_layer: TransportLayer | None = None,
    ) -> None:
        self._api_key = resolve_minimax_api_key(api_key)
        self._base_url = minimax_text_base_url(base_url)
        self._model = model or H3_DEFAULT_MODEL
        self._http_timeout = http_timeout
        self._transport_layer = transport_layer

    @property
    def name(self) -> str:
        return PROVIDER_MINIMAX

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
        """预估用量保持未知：官方按实际 token 计费，没有公布由请求事实推出 token 数的规则。

        不报任何计量项，按 token 计价的价目表据此记为无法预估，不套用其他供应商的 token 公式，也不记 0；
        选择维度仍按请求构造的同一套尺寸规则给出，使自定义供应商下按张分分辨率计价的模型与结算同口径。
        """
        try:
            params = _h3_size_params(facts.image_size, facts.aspect_ratio, facts.model)
        except (ImageCapabilityError, ValueError):
            return Usage()
        return Usage(dimensions=_h3_resolution_dimension(params))

    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        params = _h3_size_params(request.image_size, request.aspect_ratio, self._model)
        fields: dict = {
            "model": self._model,
            "prompt": request.prompt,
            "n": 1,
            "response_format": "url",
            "output_format": _H3_OUTPUT_FORMATS.get(request.output_path.suffix.lower(), "png"),
            **params,
        }
        refs = request.reference_images
        if refs:
            if len(refs) > _H3_REFERENCE_LIMIT:
                raise ImageCapabilityError(
                    "image_reference_images_exceeded",
                    names=excess_image_names(_H3_REFERENCE_LIMIT, len(refs), (ref.path for ref in refs)),
                    model=self._model,
                    limit=_H3_REFERENCE_LIMIT,
                    count=len(refs),
                )
            files = await asyncio.to_thread(self._read_reference_files, request)
            data = await self._submit_edit(fields, files)
        else:
            data = await self._submit_generation({**fields, "disable_prompt_enhanced": True})

        image_uri = await self._persist_image(data, request.output_path)
        logger.info("MiniMax H3 image generation complete: %s", request.output_path)

        text_in, image_in, image_out = _h3_token_counts(data)
        dimensions = _h3_resolution_dimension(params)
        usage = (
            Usage(
                quantities={
                    meter: value
                    for meter, value in (
                        ("uncached_input_tokens", text_in),
                        ("uncached_image_input_tokens", image_in),
                        ("image_output_tokens", image_out),
                    )
                    if value is not None
                },
                dimensions=dimensions,
            )
            if image_out is not None
            else per_image_usage(output_images=1, input_images=None, dimensions=dimensions)
        )
        return ImageGenerationResult(
            image_path=request.output_path,
            provider=PROVIDER_MINIMAX,
            model=self._model,
            image_uri=image_uri,
            usage=usage,
            image_input_tokens=image_in,
            image_output_tokens=image_out,
            text_input_tokens=text_in,
        )

    def _read_reference_files(self, request: ImageGenerationRequest) -> list[tuple[str, tuple[str, bytes, str]]]:
        """按传入顺序读出参考图，组成 multipart 的 ``image[]`` 部分；缺失或读不出的参考图直接报错，不跳过。"""
        return [
            ("image[]", image.multipart())
            for image in read_reference_images((ref.path for ref in request.reference_images), self.model)
        ]

    @with_retry_async(retry_if=_should_retry_h3_submit)
    async def _submit_generation(self, payload: dict) -> dict:
        """文生图 POST（非幂等「出图 + 计费」），返回解析后的响应体。"""
        logger.info(
            "Calling %s image API (T2I) model=%s body=%s",
            self.name,
            self._model,
            format_kwargs_for_log(_h3_safe_log_view(payload, 0)),
        )
        async with artifact_http_client(timeout=self._http_timeout, transport_layer=self._transport_layer) as client:
            resp = await submit_post(
                lambda: client.post(
                    f"{self._base_url}{H3_GENERATIONS_PATH}",
                    json=payload,
                    headers=minimax_headers(self._api_key),
                ),
                provider=PROVIDER_MINIMAX,
            )
            return resp.json()

    @with_retry_async(retry_if=_should_retry_h3_submit)
    async def _submit_edit(self, fields: dict, files: list[tuple[str, tuple[str, bytes, str]]]) -> dict:
        """参考图编辑 POST（multipart，非幂等「出图 + 计费」），返回解析后的响应体。

        只带鉴权头：Content-Type 由 httpx 按 multipart 边界生成，不能沿用 JSON 的固定值。
        """
        logger.info(
            "Calling %s image API (I2I) model=%s body=%s",
            self.name,
            self._model,
            format_kwargs_for_log(_h3_safe_log_view(fields, len(files))),
        )
        form = {key: str(value) for key, value in fields.items()}
        async with artifact_http_client(timeout=self._http_timeout, transport_layer=self._transport_layer) as client:
            resp = await submit_post(
                lambda: client.post(
                    f"{self._base_url}{H3_EDITS_PATH}",
                    data=form,
                    files=files,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                ),
                provider=PROVIDER_MINIMAX,
            )
            return resp.json()

    async def _persist_image(self, data: dict, output_path: Path) -> str | None:
        """把首张结果落地为本地文件，返回远端 URL（b64_json 路径返回 None）。

        优先 URL（24h 内有效，立即下载），没有 URL 时解码 b64_json；两者皆无（含该图的 ``error`` 项）
        报 ``ImageOutputMissingError``。
        """
        items = data.get("data")
        first = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
        url = first.get("url")
        if isinstance(url, str) and url:
            await with_artifact_retry(lambda: download_image_to_path(url, output_path), label="MiniMax H3 image")
            return url
        b64 = first.get("b64_json")
        if isinstance(b64, str) and b64:
            await _write_base64_image(b64, output_path)
            return None
        error = first.get("error")
        error = error if isinstance(error, dict) else {}
        logger.error(
            "MiniMax H3 image response has no image: error_code=%s request_id=%s",
            error.get("code"),
            data.get("request_id"),
        )
        raise ImageOutputMissingError(model=self._model)


MINIMAX_IMAGE_BACKENDS: dict[str, type[MiniMaxH3ImageBackend]] = {H3_ENDPOINT: MiniMaxH3ImageBackend}


async def _write_base64_image(b64: str, output_path: Path) -> None:
    """Decode a base64 image and write it to disk (decoding + writing offloaded to a thread to avoid CPU-heavy decoding in the event loop).

    Tolerates the few relays that return a data URI (``data:image/...;base64,<payload>``): strip the prefix, then decode.
    """
    payload = b64
    if payload.startswith("data:") and "," in payload:
        payload = payload.split(",", 1)[1]

    def _decode_and_save() -> None:
        image_bytes = base64.b64decode(payload)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(image_bytes)

    await run_noninterruptible_sync(_decode_and_save)
