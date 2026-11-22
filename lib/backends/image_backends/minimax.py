"""MiniMaxImageBackend — MiniMax (Hailuo) image-01 image generation backend (single-step, synchronous).

Uses the native /image_generation synchronous endpoint on the OpenAI-compatible base: one POST directly returns an
image URL (valid 24h) or base64, which is immediately saved as a local asset. T2I and I2I share the same request
body; I2I uses subject_reference single-face reference to drive consistent character portraits across scenes. Size
uses width/height (512–2048, multiples of 8), computed exactly from the project aspect_ratio + image_size by
"aspect ratio first, resolution second".

MiniMaxImageBackend — MiniMax（海螺）image-01 图像生成后端（单步同步）。

走 OpenAI 兼容 base 上的原生 /image_generation 同步端点：单次 POST 直接返回图片 URL
（24h 有效）或 base64，立即落地为本地资产。T2I 与 I2I 共用同一请求体，I2I 经
subject_reference 单脸参考驱动多场景角色一致性立绘。尺寸用 width/height（512–2048、8 倍数），
按「比例优先、清晰度其次」从项目 aspect_ratio + image_size 精确算出。
"""

from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path
from typing import ClassVar

from arcreel_market_core.aspect_size import IMAGE_TIER_SHORT_EDGE, aspect_size, resolution_to_short_edge
from lib.backends.artifact_download_guard import artifact_http_client
from lib.backends.backend_runtime import should_retry_submit, submit_post, with_artifact_retry
from lib.backends.image_backends.base import (
    BOTH_IMAGE_CAPABILITIES,
    ImageCapability,
    ImageCapabilityError,
    ImageGenerationRequest,
    ImageGenerationResult,
    ImageRequestFacts,
    download_image_to_path,
    image_to_base64_data_uri,
    per_image_usage,
)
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
# image-01 宽高均 ∈ [512, 2048] 且须被 8 整除；可表达的最极端比例为 2048/512 = 4:1。
_MIN_EDGE = 512
_MAX_EDGE = 2048
_ROUND_TO = 8
_MAX_RATIO = 4.0

# Default short edge when image_size is missing (2K tier); after the max_long_edge=2048 cap, portrait gives 1152*2048.
# 缺 image_size 时的默认短边（2K 档），经 max_long_edge=2048 收口后竖屏得 1152*2048。
_DEFAULT_SHORT = 1440

# image-01 single-face reference: subject_reference takes only the first reference image to drive character consistency.
# image-01 单脸参考：subject_reference 仅取首张参考图驱动角色一致性。
_SUBJECT_REF_LIMIT = 1


def _clamp_edge(value: int) -> int:
    """Clamp one edge in pixels to [512, 2048]. Both ends are multiples of 8, so the clamped value still satisfies divisibility by 8.

    把单边像素夹进 [512, 2048]。两端点均为 8 的倍数，夹取后仍满足 8 整除约束。"""
    return max(_MIN_EDGE, min(_MAX_EDGE, value))


class MiniMaxImageBackend:
    """MiniMax image backend (single-step synchronous image_generation endpoint). / MiniMax 图像后端（单步同步 image_generation 端点）。"""

    CHANNEL_CAPABILITIES: ClassVar[frozenset[ImageCapability]] = BOTH_IMAGE_CAPABILITIES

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
        # Text-to-image + image-to-image (subject_reference) on the same endpoint. / 文生图 + 图生图（subject_reference）同一端点。
        return set(self.CHANNEL_CAPABILITIES)

    async def reference_image_limit(self) -> int:
        return _SUBJECT_REF_LIMIT

    @staticmethod
    def estimate_usage(facts: ImageRequestFacts) -> Usage:
        """The estimate reports only the image count: image-01 has a flat per-image price; size does not affect cost.

        预估只报张数：image-01 按张统一价，尺寸不影响费用。"""
        refs = facts.reference_count
        return per_image_usage(output_images=1, input_images=None if refs is None else min(refs, _SUBJECT_REF_LIMIT))

    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        # The orchestration layer has no retry: the non-idempotent "create image + bill" submit and the idempotent result
        # download are isolated into their own retry scopes (_submit / _download_result), so a download failure never falls
        # back to rerunning the generation POST and billing twice.
        # 编排层不带重试：把非幂等的「建图 + 计费」submit 与幂等的结果下载隔离到各自的
        # 重试范围（_submit / _download_result），避免下载失败回退到重跑生成 POST 造成重复计费。
        width, height = self._resolve_dimensions(request)

        payload: dict = {
            "model": self._model,
            "prompt": request.prompt,
            "width": width,
            "height": height,
            "response_format": "url",
            "n": 1,
            # ArcReel script prompts are already LLM-refined descriptions; turn off smart rewriting to keep the original intent.
            # ArcReel 剧本 prompt 已是 LLM 精炼描述，关闭智能改写保留原意。
            "prompt_optimizer": False,
        }
        if request.seed is not None:
            payload["seed"] = request.seed
        if request.reference_images:
            # Reading reference images from disk + base64 encoding (possibly several MB) is offloaded to a thread to avoid
            # blocking the event loop; a single to_thread runs the whole sync helper to minimize thread scheduling overhead.
            # 参考图读盘 + base64 编码（可能数 MB）offload 到线程，避免阻塞事件循环；
            # 单次 to_thread 整体执行同步 helper，最小化线程调度开销。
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

        单步图像生成 POST（非幂等「建图 + 计费」），返回解析后的响应体。

        重试范围严格限定在本方法内、不含下载——下载失败不会触发整流程重试导致重复建图与
        重复计费。submit_post 把歧义传输错误转 AmbiguousSubmitError 终态失败避免重复计费；
        >=400 落 body 日志 + 抛 HTTPStatusError（保留 status_code 供咽喉层识别 413 降档），
        交 should_retry_submit 按状态码分流。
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

        按「比例优先、清晰度其次」算出 (宽, 高)。

        比例永远来自 aspect_ratio；image_size（档位词 / 自定义 宽*高 / None）只决定清晰度短边，
        自定义值剥离其自带比例（取 min）。短边先夹到 ≥ _MIN_EDGE 再算尺寸——否则过小的短边会让
        aspect_size 产出 <512 的边，随后 _clamp_edge 对宽高独立夹取会破坏比例（如 16:9 退化成
        512x512 的 1:1）。结果被 8 整除、长边受 2048 收口，每边仍经 _clamp_edge 夹进 [512, 2048] 兜底。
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
        """Build subject_reference (single-face reference).

        image-01 takes only one face reference; with several it truncates to the first and warns. If the first is missing
        or fails to read it fails loudly with image_reference_images_unreadable, so the user notices that an image was not
        used instead of it being silently dropped and billed as usual.

        构建 subject_reference（单脸参考）。

        image-01 仅取一张人脸参考；多张时截断为首张并告警。首张缺失 / 读取失败即 fail-loud，
        报 image_reference_images_unreadable，让用户感知有图未被使用而非静默丢弃后照常计费。
        """
        refs = request.reference_images
        if len(refs) > _SUBJECT_REF_LIMIT:
            logger.warning(
                "MiniMax subject_reference supports only %d reference image(s); got %d, keeping the first",
                _SUBJECT_REF_LIMIT,
                len(refs),
            )
        ref = refs[0]
        # An empty path has no file name to show, so it is identified by index #1, to keep Chinese placeholders out of non-Chinese error templates.
        # 空路径无文件名可显示，用序号 #1 标识，避免中文占位漏进非中文报错模板。
        path = Path(ref.path) if ref.path else None
        if path is None or not path.is_file():
            raise ImageCapabilityError(
                "image_reference_images_unreadable", model=self._model, names=path.name if path else "#1"
            )
        try:
            image_file = image_to_base64_data_uri(path)
        except OSError as exc:
            logger.warning("MiniMax failed to read reference image: %s (%s)", path, exc)
            raise ImageCapabilityError("image_reference_images_unreadable", model=self._model, names=path.name) from exc
        return [{"type": "character", "image_file": image_file}]

    async def _persist_image(self, data: dict, output_path: Path) -> str | None:
        """Save the image_generation response as a local file; returns the remote URL (None for the base64 path).

        First check base_resp for a business error (200 + non-zero status_code), then prefer the URL (download immediately,
        before the 24h expiry); if the URL is missing, fall back to decoding base64 and writing it; if both are empty, raise.

        把 image_generation 响应落地为本地文件，返回远端 URL（base64 路径返回 None）。

        先查 base_resp 业务错误（200 + 非零 status_code），再优先 URL（立即下载，24h 失效前落地），
        URL 缺失降级 base64 解码写盘；两者皆空即报错。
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
        # 完整响应体记日志便于诊断，但不嵌进异常消息——避免 body 里的 "503"/"timeout" 等子串
        # 被默认 should_retry 误判为可重试（仓库已确立按状态码而非字符串判重试）。
        logger.error("MiniMax image response is missing image_urls/image_base64: %s", data)
        raise RuntimeError("MiniMax image response is missing image_urls/image_base64")

    async def _download_result(self, url: str, output_path: Path) -> None:
        """Download the issued result image URL (idempotent GET) using the shared artifact download budget.

        Transient failures are retried at this layer, never falling back to rerunning the non-idempotent generation POST.
        The shared predicate also treats 403/404 as retryable: an artifact URL just issued at terminal state may not have
        propagated in object storage yet. Other 4xx are deterministic failures.
        Downloads are more lenient than generation (a failure does not waste generation quota), so the budget is much
        larger than for the generation phase.

        下载已签发的结果图 URL（幂等 GET），走共用的产物下载预算。

        瞬态失败在本层重试，绝不回退到重跑非幂等的生成 POST。共用谓词把 403/404 也算作
        可重试：终态刚签发的产物地址可能尚未在对象存储侧传播。其余 4xx 确定性失败。
        下载比生成更宽容——失败不浪费生成额度，故预算比生成阶段大得多。
        """
        await with_artifact_retry(lambda: download_image_to_path(url, output_path), label="MiniMax image")


async def _write_base64_image(b64: str, output_path: Path) -> None:
    """Decode a base64 image and write it to disk (decoding + writing offloaded to a thread to avoid CPU-heavy decoding in the event loop).

    Tolerates the few relays that return a data URI (``data:image/...;base64,<payload>``): strip the prefix, then decode.

    解码 base64 图片并写盘（解码 + 写盘 offload 到线程，避免事件循环内做 CPU 密集解码）。

    容忍少数中转返回 data URI（``data:image/...;base64,<payload>``）：剥前缀后再解码。
    """
    payload = b64
    if payload.startswith("data:") and "," in payload:
        payload = payload.split(",", 1)[1]

    def _decode_and_save() -> None:
        image_bytes = base64.b64decode(payload)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(image_bytes)

    await run_noninterruptible_sync(_decode_and_save)
