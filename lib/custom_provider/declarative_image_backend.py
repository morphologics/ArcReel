"""Call channel for declarative image definitions: assembles image request and artifact semantics on top of :class:`DeclarativeJobEngine`.

Shares submit, poll, status mapping, second fetch and artifact download with the video channel; the image side only adds its
own template variables, capability declaration and artifact fields: the artifact can be a URL or base64 inlined in the response body.

Images have no resume protocol: image tasks in flight at service restart are recorded as lost by restart recovery, so no
provider task id is stored here; when the artifact could not be fetched, the original task cannot be reattached either, only regenerated.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from arcreel_market_core.video_backend_contract import ProviderJobStatus
from lib.backends.artifact_download_guard import IMAGE_ARTIFACT_MAX_BYTES, artifact_http_client
from lib.backends.backend_runtime import ARTIFACT_DOWNLOAD_MAX_WAIT_SECONDS
from lib.backends.container_sniff import CONTAINER_HEAD_BYTES, sniff_container
from lib.backends.image_backends.base import ImageCapability, ImageGenerationRequest, ImageGenerationResult
from lib.custom_provider.declarative_backend import (
    DeclarativeJobEngine,
    DeclarativeRuntimeError,
    JobCall,
    JobState,
    extract_cost_usd,
    extract_job_status,
    extract_text,
    response_extract_guard,
)
from lib.custom_provider.path_overrides import NO_PATH_OVERRIDES, PathOverrides
from lib.infra.async_thread import run_noninterruptible_sync

_HTTP_TIMEOUT_SECONDS = 60

#: Wall-clock limit for one image task to reach a terminal state.
#:
#: Does not read the global ``video_poll_timeout_seconds``: that setting is about video; extending its meaning to images would
#: leave users not knowing how many things they are tuning. Images have no configurable item for this; use the same fixed value as ComfyUI image endpoints.
#:
IMAGE_POLL_TIMEOUT_SECONDS = 1800

#: Failure code when the provider produced the image but the artifact could not be fetched or written to disk; recovery is to regenerate.
IMAGE_SAVE_FAILED_CODE = "declarative_image_save_failed"

_IMAGE_CAPABILITY_BY_FIELD: Mapping[str, ImageCapability] = {
    "text_to_image": ImageCapability.TEXT_TO_IMAGE,
    "image_to_image": ImageCapability.IMAGE_TO_IMAGE,
}


def definition_reference_limit(definition: Mapping[str, Any]) -> int | None:
    """定义声明的参考图上限（通道事实）；未声明或不是正数时为 ``None``，即通道不限张数。

    定义里的 ``max_reference_images: 0`` 沿用协议约定，表示不声明上限。校验器保证声明了图生图就有正数上限。
    """
    value = (definition.get("capabilities") or {}).get("max_reference_images")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def image_capabilities_from_definition(definition: Mapping[str, Any]) -> frozenset[ImageCapability]:
    """Image capabilities explicitly declared by the image definition. Endpoint projection and backend read this same one, so the two never give different capabilities."""
    declared: Mapping[str, Any] = definition.get("capabilities") or {}
    return frozenset(
        capability for name, capability in _IMAGE_CAPABILITY_BY_FIELD.items() if declared.get(name) is True
    )


@dataclass(frozen=True)
class ImageJobState(JobState):
    """Read result of an image definition: adds the artifact URL and inline base64 artifact on top of :class:`JobState`."""

    image_url: str | None
    #: Raw text fetched by ``image_b64``, not decoded. When both are fetched, ``image_url`` wins.
    image_b64: str | None
    #: What the provider says the call cost, in US dollars (``extract.cost_usd``); ``None`` when not reported.
    cost_usd: float | None = None


_DATA_URI_PREFIX = re.compile(r"^data:image/[\w.+-]+;base64,", re.IGNORECASE)

_INLINE_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/webp"})


def decode_image_b64(text: str) -> bytes:
    """Decode the raw text fetched by ``image_b64`` into image bytes; accepts both bare base64 and ``data:image/...;base64,``.

    Raises:
        ValueError: not valid base64, decodes to empty, exceeds the image artifact size limit, or the file header is not PNG / JPEG / WebP.


    Raises:
    """
    payload = "".join(_DATA_URI_PREFIX.sub("", text.strip(), count=1).split())
    # Estimate size from the encoded length before decoding: oversize strings aren't worth spending memory to decode.
    if len(payload) // 4 * 3 > IMAGE_ARTIFACT_MAX_BYTES:
        raise ValueError(f"inline image exceeds {IMAGE_ARTIFACT_MAX_BYTES} bytes")
    try:
        image = base64.b64decode(payload + "=" * (-len(payload) % 4), validate=True)
    except binascii.Error as exc:
        raise ValueError("image_b64 is not valid base64") from exc
    if not image:
        raise ValueError("image_b64 decoded to an empty image")
    # Purely alphanumeric strings (e.g. ``SUCCESS``) happen to be valid base64: decodable does not mean it is an image.
    if sniff_container(image[:CONTAINER_HEAD_BYTES]) not in _INLINE_IMAGE_MIMES:
        raise ValueError("image_b64 decoded to bytes that are not a PNG, JPEG or WebP image")
    return image


def extract_image_state(
    body: object,
    extract: Mapping[str, Any],
    *,
    status_map: Mapping[str, str] | None = None,
    status: ProviderJobStatus | None = None,
) -> ImageJobState:
    """Read one response body per one ``extract`` section of an image definition. The single read implementation shared by runtime and response validation."""
    with response_extract_guard():
        job_status, provider_status = extract_job_status(body, extract, status_map=status_map, status=status)
        return ImageJobState(
            body=body,
            status=job_status,
            provider_status=provider_status,
            image_url=extract_text(extract.get("image_url"), body),
            image_b64=extract_text(extract.get("image_b64"), body),
            error=extract_text(extract.get("error"), body),
            result_id=extract_text(extract.get("result_id"), body),
            cost_usd=extract_cost_usd(extract.get("cost_usd"), body),
        )


class DeclarativeImageBackend:
    """Call channel for declarative image definitions, implementing the ``lib.backends.image_backends.base.ImageBackend`` protocol."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        definition: Mapping[str, Any],
        provider: str,
        path_overrides: PathOverrides = NO_PATH_OVERRIDES,
    ) -> None:
        self._engine = DeclarativeJobEngine(
            api_key=api_key,
            base_url=base_url,
            model=model,
            definition=definition,
            provider=provider,
            read_state=extract_image_state,
            log_label="declarative image request",
            path_overrides=path_overrides,
        )
        self._model = model
        self._definition = definition
        self._provider = provider

    @property
    def name(self) -> str:
        return self._provider

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[ImageCapability]:
        return set(image_capabilities_from_definition(self._definition))

    async def reference_image_limit(self) -> int | None:
        return self._reference_limit

    @property
    def _reference_limit(self) -> int | None:
        return definition_reference_limit(self._definition)

    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        # The orchestration layer already trimmed by reference_image_limit and notified; truncation here is only a fallback, excess images
        # have nowhere to go. With a limit of 0 no trimming, per the protocol.
        references = request.reference_images
        context = await asyncio.to_thread(
            self._engine.request_context,
            {
                "prompt": request.prompt,
                "aspect_ratio": request.aspect_ratio,
                "resolution": request.image_size,
                "seed": request.seed,
                # a fixed-size model's allowed sizes: build_context picks the closest
                "sizes": [list(size) for size in request.sizes] if request.sizes else None,
            },
            {"reference_images": [Path(ref.path) for ref in references]},
            require_declared_inputs=True,
        )
        call = JobCall(
            poll_timeout_seconds=IMAGE_POLL_TIMEOUT_SECONDS,
            on_provider_response=request.on_provider_response,
            label=None,
        )
        async with artifact_http_client(timeout=_HTTP_TIMEOUT_SECONDS, follow_redirects=True) as client:
            job_id = await self._engine.submit(client, context, call)
            try:
                return await self._collect(client, job_id, call, context, request)
            except DeclarativeRuntimeError as exc:
                # The engine records exhausted second fetch and download as codes allowing "retry download"; that recovery path relies on resume
                # to reattach the original task. Images store no task id and have no resume, so they can only be regenerated.
                if exc.code != "artifact_download_failed":
                    raise
                raise DeclarativeRuntimeError(IMAGE_SAVE_FAILED_CODE, detail=str(exc)) from exc

    async def _collect(
        self,
        client: httpx.AsyncClient,
        job_id: str,
        call: JobCall,
        context: Mapping[str, object],
        request: ImageGenerationRequest,
    ) -> ImageGenerationResult:
        outcome = await self._engine.poll(client, job_id, call, context=context, is_resume=False)
        final = outcome.result_state or outcome.poll_state
        cost_usd = final.cost_usd if final.cost_usd is not None else outcome.poll_state.cost_usd
        if not final.image_url:
            await _write_inline_image(final, request.output_path)
            return self._result(request, image_uri=None, cost_usd=cost_usd)
        await self._engine.download(
            client,
            final.image_url,
            request.output_path,
            context,
            max_bytes=IMAGE_ARTIFACT_MAX_BYTES,
            max_wait=ARTIFACT_DOWNLOAD_MAX_WAIT_SECONDS,
            trusted_origins=outcome.trusted_origins,
        )
        return self._result(request, image_uri=final.image_url, cost_usd=cost_usd)

    def _result(
        self, request: ImageGenerationRequest, *, image_uri: str | None, cost_usd: float | None = None
    ) -> ImageGenerationResult:
        return ImageGenerationResult(
            image_path=request.output_path,
            provider=self._provider,
            model=self._model,
            image_uri=image_uri,
            seed=request.seed,
            provider_cost_usd=cost_usd,
        )


async def _write_inline_image(state: ImageJobState, output_path: Path) -> None:
    """Write the base64 artifact to disk when no URL was fetched; neither present, or no image decodable, counts as fetch failure."""
    if not state.image_b64:
        raise DeclarativeRuntimeError(
            "declarative_response_extract_failed",
            detail=state.error or "provider reported success but no image matched the definition",
        )
    encoded = state.image_b64

    def decode_and_save() -> None:
        image = decode_image_b64(encoded)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(image)

    try:
        await run_noninterruptible_sync(decode_and_save)
    except ValueError as exc:
        raise DeclarativeRuntimeError("declarative_response_extract_failed", detail=str(exc)) from exc
    except OSError as exc:
        raise DeclarativeRuntimeError(IMAGE_SAVE_FAILED_CODE, detail=str(exc)) from exc
