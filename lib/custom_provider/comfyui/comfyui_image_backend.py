"""Image call channel of ComfyUI endpoints.

Shares the same client (:mod:`.comfyui_client`), the same request body construction layer (:mod:`.request_builder`) and the
same execution layer (:mod:`.comfyui_execution`) with the video channel (:mod:`.comfyui_backend`). This module only keeps
three things unique to images: reference image upload, the capability set and reference image limit derived from ``bindings``,
and packing the fetched artifact into ``ImageGenerationResult``.

Two substantive differences from the video channel:

* **No resume.** The ``ImageBackend`` protocol has no ``resume`` slot, so ``prompt_id`` has nowhere to be persisted
  (``ImageGenerationRequest`` carries no ``task_id``). If the process restarts mid-poll, the worker's orphan handling marks
  image tasks as ``restart_lost_image``: the submit already happened, and resubmitting would make the user's GPU run the same
  image again. Cancellation and timeout still stop the remote: that needs no persistence, ``prompt_id`` is at hand.
* **Multiple artifacts only go to the log.** A workflow with ``batch_size > 1`` produces several images at once, and this
  channel takes the first; ``ImageGenerationResult`` has no notice slot like ``result.warnings`` (the video channel does), so
  this notice only goes to the log. Binding inference at import time has a separate ``batch_size_above_one`` UI notice that
  the user sees before saving the endpoint.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any
from uuid import uuid4

import httpx

from arcreel_market_core.comfyui.bindings import targets_of
from arcreel_market_core.video_backend_contract import ProviderResponseStage
from lib.backends.artifact_download_guard import artifact_http_client
from lib.backends.backend_runtime import notify_provider_response_to, read_reference_images
from lib.backends.image_backends.base import (
    ImageCapability,
    ImageCapabilityError,
    ImageGenerationRequest,
    ImageGenerationResult,
)
from lib.backends.input_limits import excess_image_names
from lib.custom_provider.comfyui.capabilities import takes_reference_images
from lib.custom_provider.comfyui.comfyui_client import ComfyuiClient, client_id_for, upload_filename
from lib.custom_provider.comfyui.comfyui_execution import HTTP_TIMEOUT_SECONDS, ComfyuiExecution
from lib.custom_provider.comfyui.request_builder import MediaInputs, build_workflow

logger = logging.getLogger(__name__)

#: This endpoint produces images: the artifact extension whitelist and the failure message read this one value
#: (see ``comfyui.artifacts.ARTIFACT_SUFFIXES_BY_MEDIA_TYPE``).
MEDIA_TYPE = "image"

#: Wall-clock limit for one image execution to reach a terminal state.
#:
#: Does not read the global ``video_poll_timeout_seconds``: that setting is about video, and quietly extending its meaning to
#: images would leave users not knowing how many things they are tuning. Images have no configurable item for this: built-in
#: image providers are all a single synchronous call, while ComfyUI image generation both queues and runs on the user's own
#: GPU, so a fixed value wide enough for the latter's worst case is used.
#:
IMAGE_POLL_TIMEOUT_SECONDS = 1800


class ComfyuiImageBackend:
    """Run a ComfyUI endpoint definition into an image.

    Implements the ``lib.backends.image_backends.base.ImageBackend`` protocol. The four stages of one generation mirror the video
    channel: upload reference images and get back reference names the server knows → build the workflow to send on a deep copy
    of the base → ``POST /prompt`` to get ``prompt_id`` → poll ``/history`` to a terminal state, then fetch the artifact per the
    ``output`` binding, download and store it.
    """

    def __init__(
        self,
        *,
        provider_id: str,
        model: str,
        base_url: str,
        api_key: str,
        definition: Mapping[str, Any],
        job_label: str | None = None,
    ) -> None:
        """``job_label`` goes into upload file names and ``client_id``, so the user can tell who sent it in ComfyUI's queue UI.

        Image requests carry no ``task_id`` (``ImageGenerationRequest`` has no such dimension), so there is no worker vs non-worker
        path distinction here: use the label if the caller gave one, otherwise fall back to a random hex string: unrecognizable, but
        it won't collide with other callers and overwrite their uploads.
        """
        self._provider = provider_id
        self._model = model
        self._definition = definition
        self._job_label = job_label
        self._client = ComfyuiClient(base_url=base_url, api_key=api_key, definition=definition)
        self._execution = ComfyuiExecution(client=self._client, definition=definition, media_type=MEDIA_TYPE)

    @property
    def name(self) -> str:
        return self._provider

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[ImageCapability]:
        """What this workflow's binding table says it can do.

        The endpoint projection (``endpoints.comfyui_endpoint_spec``) and this share one implementation,
        :func:`binding_image_capabilities`: the projection's copy decides which bucket the model row goes into, this one is the
        fallback gate before ``media_generator`` sends the request, and they must say the same thing; otherwise an endpoint that
        gets into the i2i bucket would be blocked by itself at the gate.
        """
        return set(binding_image_capabilities(self._definition))

    async def reference_image_limit(self) -> int | None:
        return binding_reference_limit(self._definition)

    @property
    def _reference_slots(self) -> int:
        return len(targets_of((self._definition.get("bindings") or {}).get("reference_images")))

    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        count = len(request.reference_images)
        if count > self._reference_slots:
            raise ImageCapabilityError(
                "image_reference_images_exceeded",
                names=excess_image_names(self._reference_slots, count, (ref.path for ref in request.reference_images)),
                model=self._model,
                limit=self._reference_slots,
                count=count,
            )
        if self._definition["bindings"].get("aspect_ratio"):
            await asyncio.to_thread(
                build_workflow,
                self._definition,
                prompt=request.prompt,
                aspect_ratio=request.aspect_ratio,
                resolution=request.image_size,
                media=MediaInputs(reference_images=tuple(str(path) for path in request.reference_images)),
                seed=request.seed,
            )
        job_label = self._job_label or uuid4().hex
        async with artifact_http_client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True) as http:
            media = await self._upload_media(http, request, job_label=job_label)
            built = await asyncio.to_thread(
                build_workflow,
                self._definition,
                prompt=request.prompt,
                aspect_ratio=request.aspect_ratio,
                resolution=request.image_size,
                media=media,
                seed=request.seed,
            )

            async def record(stage: ProviderResponseStage, body: object) -> None:
                await notify_provider_response_to(request.on_provider_response, stage, body)

            prompt_id = await self._client.submit_prompt(
                http,
                built.workflow,
                client_id=client_id_for(job_label),
                record=record,
            )
            picked = await self._execution.fetch_artifact(
                http,
                prompt_id,
                output_path=request.output_path,
                poll_timeout_seconds=IMAGE_POLL_TIMEOUT_SECONDS,
                record=record,
            )
            return ImageGenerationResult(
                image_path=request.output_path,
                provider=self._provider,
                model=self._model,
                image_uri=self._execution.view_url(picked.artifact),
                # Actual seed: with ``policy: "random"`` it is randomized at submit time, and the value in the request can't tell it. Report it
                # rather than leave it empty: the image call entry doesn't merge it into version metadata (``_merge_result_provenance`` only
                # hangs on the video path), and this is the only place at this layer that can tell which seed this version used.
                seed=built.seed,
            )

    async def _upload_media(
        self, http: httpx.AsyncClient, request: ImageGenerationRequest, *, job_label: str
    ) -> MediaInputs:
        """把已通过槽位容量校验的参考图全部上传。"""
        references: list[str] = []
        images = await asyncio.to_thread(
            read_reference_images, [ref.path for ref in request.reference_images], self.model
        )
        for index, image in enumerate(images):
            path = image.path
            references.append(
                await self._client.upload_media(
                    http, path, image=image, filename=upload_filename(job_label, "reference_images", path, index)
                )
            )
        return MediaInputs(reference_images=tuple(references))


def binding_reference_limit(definition: Mapping[str, Any]) -> int | None:
    """这份 workflow 的参考图上限：参考图格子数就是它能收几张；没有格子时为 ``None``。

    编排层和调用通道都按槽位数拒绝超量输入。没有格子时
    这份 workflow 不实现图生图（:func:`binding_image_capabilities`），上限的生效值为不支持，与数量无关。
    """
    slots = len(targets_of((definition.get("bindings") or {}).get("reference_images")))
    return slots or None


def binding_image_capabilities(definition: Mapping[str, Any]) -> frozenset[ImageCapability]:
    """Pack an image endpoint definition's binding table into the backend layer's capability type.

    Reference image slots mean image-to-image only, none means text-to-image only; the two are mutually exclusive
    (``docs/adr/0082``). The criterion itself is in the ``comfyui`` subpackage (it only knows the binding table and workflow);
    packing lives in this module because the subpackage is bound by the forbidden contract of "not depending on the declarative
    runtime" and can't reach ``ImageCapability``. Same shape as ``binding_video_capabilities`` on the video side.
    """
    if takes_reference_images(definition):
        return frozenset({ImageCapability.IMAGE_TO_IMAGE})
    return frozenset({ImageCapability.TEXT_TO_IMAGE})
