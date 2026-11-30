"""Core interface definitions of the image generation service layer."""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from arcreel_market_core.video_backend_contract import IMAGE_MIME_TYPES, ProviderResponseStage
from lib.backends.artifact_download_guard import IMAGE_ARTIFACT_MAX_BYTES, artifact_http_client
from lib.backends.backend_runtime import stream_to_file
from lib.backends.data_uri import image_to_data_uri as _image_to_data_uri
from lib.backends.image_errors import ImageCapabilityError as ImageCapabilityError
from lib.billing.metering import Usage
from lib.infra.async_thread import run_noninterruptible_sync

if TYPE_CHECKING:
    from arcreel_catalog_core import CatalogEntry


def image_to_base64_data_uri(image_path: Path) -> str:
    """Convert a local image to a base64 data URI."""
    return _image_to_data_uri(image_path, IMAGE_MIME_TYPES)


# passed to httpx as the I/O timeout config, not an async cancellation deadline
async def download_image_to_path(url: str, output_path: Path, *, timeout: int = 60) -> None:  # noqa: ASYNC109 -- 转交 httpx 的 I/O 超时配置，非 async 取消 deadline
    """Asynchronously stream an image from a URL into a local file; destination and size are constrained by the artifact download entry."""
    async with artifact_http_client() as client:
        await stream_to_file(client, url, output_path, max_bytes=IMAGE_ARTIFACT_MAX_BYTES, timeout=timeout)


async def save_image_from_response_item(item, output_path: Path) -> None:
    """Extract the image from an OpenAI-compatible SDK's ``response.data[i]`` and write it to a local path.

    Prefer ``b64_json``; if empty degrade to downloading ``url``; raise ``ValueError`` if both are empty.

    The provider response is in hand, so decoding and writing fall under docs/standards/backend.md "the post-provider-return
    accounting section is non-interruptible": if cancellation lands while writing, the thread finishes writing and the
    cancellation is dropped, and the caller's subsequent transcoding and artifact commit proceed as usual. Reusing this
    helper satisfies that rule. The network fetch of the URL path is still interruptible, the final rename isn't; see the
    note in the standard.
    """
    b64 = getattr(item, "b64_json", None)
    if b64:

        def _decode_and_save() -> None:
            # Decoding + writing are offloaded to a thread together, to avoid CPU-heavy base64 decoding in the event loop
            image_bytes = base64.b64decode(b64)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(image_bytes)

        await run_noninterruptible_sync(_decode_and_save)
        return
    url = getattr(item, "url", None)
    if url:
        await download_image_to_path(url, output_path)
        return
    raise ValueError("Image generation response has neither b64_json nor url")


class ImageCapability(StrEnum):
    """图片后端支持的能力枚举。"""

    TEXT_TO_IMAGE = "text_to_image"
    IMAGE_TO_IMAGE = "image_to_image"


#: Backend facts of a backend implementing both text-to-image and image-to-image. Built-in backends declare what they implement in the class attribute
#: ``CHANNEL_CAPABILITIES`` (readable without constructing an instance, see ``registry.channel_capabilities``); whether the model accepts it is stated by the
#: model entry, and the effective capabilities are the part satisfied by both (see ``lib.backends.image_capabilities``).
BOTH_IMAGE_CAPABILITIES: frozenset[ImageCapability] = frozenset(
    {ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE}
)


@dataclass
class ReferenceImage:
    """Reference image. Reference images are referred to in the prompt as "image N" by array position; the transport chain only carries paths."""

    path: str


@dataclass
class ImageGenerationRequest:
    """Generic image generation request. Each Backend ignores fields it doesn't support."""

    prompt: str
    output_path: Path
    reference_images: list[ReferenceImage] = field(default_factory=list)
    aspect_ratio: str = "9:16"
    image_size: str | None = None
    quality: str | None = None
    project_name: str | None = None
    seed: int | None = None
    #: The only sizes the model accepts ((width, height), …), for fixed-size models; the backend sends the one
    #: closest to the size derived from ``aspect_ratio`` and ``image_size``. ``None`` = any size.
    sizes: tuple[tuple[int, int], ...] | None = None
    #: Diagnostic callback for provider responses, same shape as in ``VideoGenerationRequest``. Only callers needing per-stage recording
    #: (endpoint tests) provide it; the production image path doesn't collect recordings and keeps it ``None``.
    on_provider_response: Callable[[ProviderResponseStage, object], Awaitable[None]] | None = None


@dataclass(frozen=True)
class ImageRequestFacts:
    """提交前可知的请求事实，供调用通道推出预估用量（见各内置调用通道的 ``estimate_usage``）。

    ``reference_count`` 是参考图张数；整批预估只知道走图生图、不知道几张时为 ``None``。``entry`` 是模型对应的条目
    （对应不上时为 ``None``），调用通道从它读估算要用的模型事实，例如输出 token 的估算基数；由预估入口
    :func:`lib.backends.image_usage.estimate_builtin_image_usage` 与
    :meth:`lib.custom_provider.metering.CustomPriceSource.image_usage` 按与执行时同一个来源填入。
    """

    model: str
    aspect_ratio: str
    image_size: str | None = None
    reference_count: int | None = 0
    entry: CatalogEntry | None = None
    quality: str | None = None


#: A built-in backend's estimation function: derives the request fields to be sent and the usage from request facts, with the same transforms ``generate`` uses to build the request.
ImageUsageEstimator = Callable[[ImageRequestFacts], Usage]


@dataclass
class ImageGenerationResult:
    """Generic image generation result.

    ``usage`` is this request's meters and selection dimensions reported by the backend per the usage contract
    (docs/adr/0100): selection dimensions come from the request fields actually sent to the provider, and only meters that
    actually occurred are reported. All built-in backends report it; the custom provider wrapper fills it in by the generic rules when the wrapped backend doesn't (see :mod:`lib.custom_provider.metering`).
    """

    image_path: Path
    provider: str
    model: str
    image_uri: str | None = None
    seed: int | None = None
    usage_tokens: int | None = None
    # Token usage breakdown for the OpenAI GPT Image series (None by default for other backends)
    image_input_tokens: int | None = None
    image_output_tokens: int | None = None
    text_input_tokens: int | None = None
    text_output_tokens: int | None = None
    usage: Usage | None = None
    #: What the provider says this call cost, in US dollars, when it reports it (declarative ``extract.cost_usd``).
    #: Kept as a fact next to the result; billing still comes from the studio's price list.
    provider_cost_usd: float | None = None


def per_image_usage(
    *,
    output_images: int | None,
    input_images: int | None,
    dimensions: dict[str, object] | None = None,
) -> Usage:
    """Usage reported by per-image-priced backends: output image count, reference image count and selection dimensions.

    A reference image count of 0 is reported too: an estimate can't be made if any usage item is missing. ``None`` means the count is unknown (only in estimates) and isn't reported.
    """
    quantities: dict[str, float] = {}
    if output_images is not None:
        quantities["output_images"] = output_images
    if input_images is not None:
        quantities["input_images"] = input_images
    return Usage(quantities=quantities, dimensions=dict(dimensions or {}))


class ImageBackend(Protocol):
    """Image generation backend protocol."""

    @property
    def name(self) -> str: ...
    @property
    def model(self) -> str: ...
    @property
    def capabilities(self) -> set[ImageCapability]:
        """Whether this backend implements text-to-image or image-to-image (backend facts, excluding model facts)."""
        ...

    async def reference_image_limit(self) -> int | None:
        """这条调用通道单请求可携带的参考图上限（通道事实）；``None`` = 通道本身不限张数。

        内置调用通道在类属性 ``CHANNEL_REFERENCE_LIMIT`` 上静态声明，这里返回同一个值；模型本身的上限记在条目上，
        不在调用通道里按型号名区分。生效值由两侧取较小值得出（``lib.backends.image_capabilities``），编排层据此在
        渲染「图N」编号前校验完整参考图序列（见 ``lib.prompts.reference_image_numbering.require_reference_image_limit``）。
        异步：上限可能要向供应商的模型目录查询才知道（如 OpenRouter 按模型声明的 ``input_references``）。
        """
        ...

    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult: ...


class ImageOutputMissingError(RuntimeError):
    """The provider returned a successful response without an image (common with content safety filter hits or upstream anomalies).

    Like :class:`ImageCapabilityError` it only carries a stable code and params; copy is rendered by the read side per language.
    """

    code = "image_output_missing"

    def __init__(self, *, model: str) -> None:
        self.params = {"model": model}
        super().__init__(f"{self.code}: model={model}")


class ImageOutputFormatError(RuntimeError):
    """The image format returned by the provider can't be used as a bitmap artifact (e.g. vector SVG); carries a stable code and params."""

    code = "image_output_format_unsupported"

    def __init__(self, *, model: str, media_type: str) -> None:
        self.params = {"model": model, "media_type": media_type}
        super().__init__(f"{self.code}: model={model} media_type={media_type}")
