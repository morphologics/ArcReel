"""GeminiImageBackend — image generation logic extracted from GeminiClient. / GeminiImageBackend — 从 GeminiClient 提取的图片生成逻辑。"""

from __future__ import annotations

import asyncio
import json as json_module
import logging
from pathlib import Path
from typing import ClassVar

from PIL import Image

from lib.backends.gemini_shared import (
    VERTEX_SCOPES,
    RateLimiter,
    gemini_http_options,
    get_shared_rate_limiter,
    resolve_gemini_api_key,
    with_retry_async,
)
from lib.backends.image_backends.base import (
    BOTH_IMAGE_CAPABILITIES,
    ImageCapability,
    ImageGenerationRequest,
    ImageGenerationResult,
    ImageOutputMissingError,
    ImageRequestFacts,
    per_image_usage,
)
from lib.backends.providers import PROVIDER_GEMINI
from lib.backends.transport_layer import TransportLayer
from lib.billing.metering import Usage
from lib.config.system_config import resolve_vertex_credentials_path
from lib.config.url_utils import normalize_base_url
from lib.infra.async_thread import run_noninterruptible_sync
from lib.infra.logging_utils import format_kwargs_for_log

logger = logging.getLogger(__name__)

# Default image model / 默认图片模型
DEFAULT_IMAGE_MODEL = "gemini-3.1-flash-image"

# Gemini 3 image models mix at most 14 reference images per request.
# Reference: https://ai.google.dev/gemini-api/docs/image-generation
# Gemini 3 图像模型单请求最多混合 14 张参考图。
# 参考：https://ai.google.dev/gemini-api/docs/image-generation
_MAX_REFERENCE_IMAGES = 14
# Custom providers (relays) may still use the old names with -preview; accept those too. / 自定义供应商（中转站）仍可能沿用带 -preview 的旧名，一并认。
_MODELS_WITH_14_REFERENCES = frozenset(
    {"gemini-3-pro-image", "gemini-3.1-flash-image", "gemini-3-pro-image-preview", "gemini-3.1-flash-image-preview"}
)


class GeminiImageBackend:
    """Gemini image generation backend, supporting AI Studio and Vertex AI. / Gemini 图片生成后端，支持 AI Studio 和 Vertex AI。"""

    CHANNEL_CAPABILITIES: ClassVar[frozenset[ImageCapability]] = BOTH_IMAGE_CAPABILITIES

    def __init__(
        self,
        *,
        backend_type: str = "aistudio",
        api_key: str | None = None,
        rate_limiter: RateLimiter | None = None,
        image_model: str | None = None,
        base_url: str | None = None,
        credentials_path: str | None = None,
        transport_layer: TransportLayer | None = None,
    ):
        from google import genai as _genai
        from google.genai import types as _types

        self._types = _types
        self._rate_limiter = rate_limiter or get_shared_rate_limiter()
        self._backend_type = backend_type.strip().lower()
        self._image_model = image_model or DEFAULT_IMAGE_MODEL

        if self._backend_type == "vertex":
            from google.oauth2 import service_account

            credentials_file: Path | None = None
            credentials_file = Path(credentials_path) if credentials_path else resolve_vertex_credentials_path()

            if credentials_file is None:
                raise ValueError("Vertex AI credentials file not found")

            with open(credentials_file, encoding="utf-8") as f:
                creds_data = json_module.load(f)
            project_id = creds_data.get("project_id")

            credentials = service_account.Credentials.from_service_account_file(
                str(credentials_file), scopes=VERTEX_SCOPES
            )

            self._client = _genai.Client(
                vertexai=True,
                project=project_id,
                location="global",
                credentials=credentials,
            )
        else:
            api_key = resolve_gemini_api_key(api_key)
            effective_base_url = normalize_base_url(base_url)
            self._client = _genai.Client(
                api_key=api_key, http_options=gemini_http_options(effective_base_url, transport_layer)
            )

    @property
    def name(self) -> str:
        return f"gemini-{self._backend_type}"

    @property
    def model(self) -> str:
        return self._image_model

    @property
    def capabilities(self) -> set[ImageCapability]:
        return set(self.CHANNEL_CAPABILITIES)

    async def reference_image_limit(self) -> int:
        return self._reference_limit

    @property
    def _reference_limit(self) -> int:
        return _MAX_REFERENCE_IMAGES if self._image_model in _MODELS_WITH_14_REFERENCES else 0

    @staticmethod
    def _usage(image_size: str | None) -> Usage:
        """Report the output image count; resolution comes from the request's ``image_size`` (not reported if not sent).

        Reference images are billed as input tokens, so their count isn't reported to avoid overlapping with input tokens; input tokens and thinking tokens aren't in the price table yet and aren't reported either.

        上报输出张数，分辨率取请求里的 ``image_size``（没发就不报）。

        参考图按输入 token 计费，不报张数，以免与输入 token 重叠；输入 token 与思考 token 目前不在价目表里，也不报。
        """
        return per_image_usage(
            output_images=1,
            input_images=None,
            dimensions={"resolution": image_size} if image_size is not None else None,
        )

    @staticmethod
    def estimate_usage(facts: ImageRequestFacts) -> Usage:
        return GeminiImageBackend._usage(facts.image_size)

    @with_retry_async(max_attempts=5, backoff_seconds=(2, 4, 8, 16, 32))
    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        """Generate images asynchronously. / 异步生成图片。"""
        # 1. Rate limiting / 1. 限流
        if self._rate_limiter:
            await self._rate_limiter.acquire_async(self._image_model)

        # 2. Build contents: reference images first in array order, prompt at the end;
        #    reference image identities are referred to as "image N" by the Reference_Images declaration line in the prompt, with no text labels between images.
        # 2. 构建 contents：参考图按数组序位排在前，prompt 置于末尾；
        #    参考图的身份由 prompt 内的 Reference_Images 声明行按「图N」指认，图片之间不夹任何文本标签。
        refs = request.reference_images
        limit = self._reference_limit
        if limit and len(refs) > limit:
            logger.warning("Gemini reference image count %d exceeds the limit %d, truncating", len(refs), limit)
            refs = refs[:limit]
        # Opening and decoding reference images is blocking I/O; offload each to a thread and await them concurrently to avoid blocking the event loop
        # 打开并解码参考图是阻塞 I/O，逐张卸载到线程后并发等待，避免堵住事件循环
        contents: list = await asyncio.gather(*[asyncio.to_thread(self._load_image_detached, ref.path) for ref in refs])
        contents.append(request.prompt)

        image_config_kwargs: dict = {"aspect_ratio": request.aspect_ratio}
        if request.image_size is not None:
            image_config_kwargs["image_size"] = request.image_size

        config = self._types.GenerateContentConfig(
            response_modalities=["IMAGE"],
            image_config=self._types.ImageConfig(**image_config_kwargs),
        )

        # 4. Call the async API / 4. 调用异步 API
        logger.info(
            "Calling %s image SDK payload=%s",
            self.name,
            format_kwargs_for_log(
                {"model": self._image_model, "contents": contents, "image_config": image_config_kwargs}
            ),
        )
        response = await self._client.aio.models.generate_content(
            model=self._image_model, contents=contents, config=config
        )

        # 5. Parse the response and save
        # The provider has returned: decoding and writing must not be interrupted by cancellation (docs/standards/backend.md "the post-provider-return accounting section is non-interruptible")
        # 5. 解析响应并保存
        # 供应商已返回：解码与写盘不可被取消打断（docs/standards/backend.md「供应商返回之后的落账段不可中断」）
        await run_noninterruptible_sync(self._process_image_response, response, request.output_path, self._image_model)

        return ImageGenerationResult(
            image_path=request.output_path,
            provider=PROVIDER_GEMINI,
            model=self._image_model,
            usage=self._usage(request.image_size),
        )

    @staticmethod
    def _load_image_detached(image_path: str | Path) -> Image.Image:
        """Load an image from a path and detach it from the underlying file handle. / 从路径加载图片并与底层文件句柄解绑。"""
        with Image.open(image_path) as img:
            return img.copy()

    @staticmethod
    def _process_image_response(response, output_path: Path, model: str) -> Image.Image:
        """Parse the image generation response and save to a file. / 解析图片生成响应并保存到文件。"""
        # When content is blocked (safety review, prohibited content, etc.) the response has no parts and ``response.parts`` is None
        for part in response.parts or []:
            if part.inline_data is not None:
                image = part.as_image()
                output_path.parent.mkdir(parents=True, exist_ok=True)
                image.save(output_path)
                return image
        feedback = getattr(response, "prompt_feedback", None)
        candidate = (getattr(response, "candidates", None) or [None])[0]
        logger.warning(
            "Gemini returned no image model=%s block_reason=%s finish_reason=%s finish_message=%s text=%.200s",
            model,
            getattr(feedback, "block_reason", None),
            getattr(candidate, "finish_reason", None),
            getattr(candidate, "finish_message", None),
            (getattr(response, "text", None) if response.parts else None) or "",
        )
        raise ImageOutputMissingError(model=model)
