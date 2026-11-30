"""OpenAIChatImageBackend — image backend that generates images via Chat Completions (``modalities`` includes ``image``).

Hits the same API as the text ``openai-chat``: the prompt and reference images are sent as one multi-part user
message, with reference images as ``image_url`` content parts (data URI). Where the image comes back differs across
relays: OpenRouter uses ``choices[0].message.images[].image_url.url``, while some relays inline the image as
Markdown in ``content``; both are accepted. The image itself may be a data URI or a downloadable URL.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from pathlib import Path
from typing import Any, ClassVar

from openai.types.chat import ChatCompletion, ChatCompletionContentPartImageParam, ChatCompletionContentPartParam

from arcreel_market_core.aspect_size import IMAGE_TIER_SHORT_EDGE
from lib.backends.backend_runtime import read_reference_images, with_artifact_retry
from lib.backends.image_backends.base import (
    BOTH_IMAGE_CAPABILITIES,
    ImageCapability,
    ImageGenerationRequest,
    ImageGenerationResult,
    ImageRequestFacts,
    download_image_to_path,
    per_image_usage,
)
from lib.backends.openai_shared import OPENAI_RETRYABLE_ERRORS, create_openai_client
from lib.backends.providers import PROVIDER_OPENAI
from lib.backends.transport_layer import TransportLayer
from lib.billing.metering import Usage
from lib.infra.async_thread import run_noninterruptible_sync
from lib.infra.retry import with_retry_async

logger = logging.getLogger(__name__)

#: image_config.image_size only sends tier words (1K / 2K / 4K …); a custom WxH has no matching value and is not sent.
_IMAGE_SIZE_TIERS = {k.lower(): k for k in IMAGE_TIER_SHORT_EDGE}
#: Markdown image inlined in content: ``![alt](url)``, where url may be a data URI or an http(s) address.
_MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\(\s*([^)\s]+)\s*\)")


def _image_config(request: ImageGenerationRequest | ImageRequestFacts) -> dict[str, str]:
    config = {"aspect_ratio": request.aspect_ratio}
    tier = _IMAGE_SIZE_TIERS.get((request.image_size or "").strip().lower())
    if tier:
        config["image_size"] = tier
    return config


def _extract_image_url(message: Any) -> str | None:
    """Take the address of the first image from the assistant message: look at ``images`` first, then Markdown images in ``content``."""
    for item in getattr(message, "images", None) or []:
        image_url = item.get("image_url") if isinstance(item, dict) else getattr(item, "image_url", None)
        url = image_url.get("url") if isinstance(image_url, dict) else getattr(image_url, "url", None)
        if url:
            return url
    content = getattr(message, "content", None)
    if isinstance(content, str):
        match = _MARKDOWN_IMAGE.search(content)
        if match:
            return match.group(1)
    return None


async def _save_image(url: str, output_path: Path) -> None:
    if not url.startswith("data:"):
        # Fetch failures are retried only at the download layer, never falling back to rerunning the already billed image request
        await with_artifact_retry(lambda: download_image_to_path(url, output_path), label="Chat Completions image")
        return

    def _decode_and_save() -> None:
        _, _, payload = url.partition(",")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(base64.b64decode(payload))

    await run_noninterruptible_sync(_decode_and_save)


class OpenAIChatImageBackend:
    """Generates images via Chat Completions; supports text-to-image and image-to-image."""

    CHANNEL_CAPABILITIES: ClassVar[frozenset[ImageCapability]] = BOTH_IMAGE_CAPABILITIES
    CHANNEL_REFERENCE_LIMIT: ClassVar[int | None] = None

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str,
        base_url: str | None = None,
        transport_layer: TransportLayer | None = None,
        provider_name: str = PROVIDER_OPENAI,
    ):
        self._client = create_openai_client(api_key=api_key, base_url=base_url, transport_layer=transport_layer)
        self._model = model
        self._provider_name = provider_name

    @property
    def name(self) -> str:
        return self._provider_name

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
        config = _image_config(facts)
        return per_image_usage(
            output_images=1,
            input_images=facts.reference_count,
            dimensions={"resolution": config["image_size"]} if "image_size" in config else None,
        )

    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        content: list[ChatCompletionContentPartParam] = [{"type": "text", "text": request.prompt}]
        content.extend(await asyncio.to_thread(self._reference_parts, request))
        response = await self._complete(content, request)
        message = response.choices[0].message if response.choices else None
        url = _extract_image_url(message) if message is not None else None
        if not url:
            raise RuntimeError(
                f"Chat Completions image response contains no image (model={self._model}); possibly a content safety filter or the model does not support image output"
            )
        await _save_image(url, request.output_path)
        logger.info("Chat Completions image output complete: %s", request.output_path)

        # Report total input and total output with the existing fields (the read side adds the two kinds together, see usage_repo).
        usage = response.usage
        return ImageGenerationResult(
            image_path=request.output_path,
            provider=self._provider_name,
            model=self._model,
            usage=self.estimate_usage(
                ImageRequestFacts(
                    model=self._model,
                    aspect_ratio=request.aspect_ratio,
                    image_size=request.image_size,
                    reference_count=sum(part["type"] == "image_url" for part in content),
                )
            ),
            text_input_tokens=usage.prompt_tokens if usage is not None else None,
            image_output_tokens=usage.completion_tokens if usage is not None else None,
        )

    @with_retry_async(retryable_errors=OPENAI_RETRYABLE_ERRORS)
    async def _complete(
        self, content: list[ChatCompletionContentPartParam], request: ImageGenerationRequest
    ) -> ChatCompletion:
        return await self._client.chat.completions.create(
            model=self._model,
            messages=[{"role": "user", "content": content}],
            modalities=["image", "text"],  # type: ignore[list-item]  # SDK 类型只列 text / audio
            extra_body={"image_config": _image_config(request)},
        )

    def _reference_parts(self, request: ImageGenerationRequest) -> list[ChatCompletionContentPartImageParam]:
        return [
            {"type": "image_url", "image_url": {"url": image.data_uri()}}
            for image in read_reference_images((ref.path for ref in request.reference_images), self.model)
        ]
