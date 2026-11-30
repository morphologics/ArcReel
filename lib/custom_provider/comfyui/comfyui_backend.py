"""Video call channel of ComfyUI endpoints.

Not in ``lib.backends.video_backends``: this backend's input is a ComfyUI endpoint definition (workflow + node bindings),
and reading it needs this package's construction layer, while the layering contract (``pyproject.toml``
``[tool.importlinter]``) does not allow the backend layer to depend back on ``lib.custom_provider``; the direction matches
the declarative runtime: upper layers consume lower layers, and lower layers don't know endpoint definitions exist.

Four stages of one generation: upload assets and get back reference names the server knows → build the workflow to send on a
deep copy of the base → ``POST /prompt`` to get ``prompt_id`` → poll ``/history`` to a terminal state, then fetch the
artifact per the ``output`` binding, download and store it. Asset upload comes before construction because the reference
names must be filled into the workflow; persisting ``provider_job_id`` comes before polling, because if the process
restarts mid-poll, a task that wasn't stored can never be found again.

The fourth stage itself is media-agnostic and lives in :mod:`.comfyui_execution`, shared with the image channel; this
module only handles what is unique to video: capability declaration derived from the binding table, upload of first/end
frames and reference images, resume, and packing the fetched artifact into ``VideoGenerationResult``.

Resume picks up at the fourth stage: ``provider_job_id`` is the ``prompt_id``, and the first three stages already happened in
the previous process. Cancellation and timeout go the other way: once the local side no longer wants this execution, the
remote is stopped too, otherwise it would keep occupying the user's GPU.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from arcreel_market_core.video_backend_contract import (
    ResumeExpiredError,
    VideoCapabilities,
    VideoCapabilityError,
    VideoGenerationRequest,
    VideoGenerationResult,
)
from lib.backends.artifact_download_guard import artifact_http_client
from lib.backends.backend_runtime import (
    ProviderJobIdPersistenceMixin,
    ReferenceImageData,
    notify_provider_response,
    read_video_images,
)
from lib.backends.input_limits import excess_image_names
from lib.custom_provider.comfyui.capabilities import derive_video_capabilities
from lib.custom_provider.comfyui.comfyui_client import ComfyuiClient, client_id_for, upload_filename
from lib.custom_provider.comfyui.comfyui_execution import HTTP_TIMEOUT_SECONDS, ComfyuiExecution, PickedArtifact
from lib.custom_provider.comfyui.request_builder import BuiltWorkflow, MediaInputs, build_workflow

logger = logging.getLogger(__name__)

#: This endpoint produces video: the artifact extension whitelist and the failure message read this one value
#: (see ``comfyui.artifacts.ARTIFACT_SUFFIXES_BY_MEDIA_TYPE``).
MEDIA_TYPE = "video"


class ComfyuiVideoBackend(ProviderJobIdPersistenceMixin):
    """Run a ComfyUI endpoint definition into a shot video."""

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
        """``job_label`` is the task identifier on non-worker paths, used in upload file names and ``client_id``.

        Not passed on the worker path: there ``request.task_id`` exists, and that is this job's identity on the ArcReel side. When
        neither exists it falls back to a random hex string: unrecognizable in ComfyUI's queue UI, but at least it won't collide with other callers.
        """
        self._provider = provider_id
        self._model = model
        self._definition = definition
        self._job_label = job_label
        self._base_url = base_url
        self._api_key = api_key
        self._client = ComfyuiClient(base_url=base_url, api_key=api_key, definition=definition)
        self._execution = ComfyuiExecution(client=self._client, definition=definition, media_type=MEDIA_TYPE)

    @property
    def name(self) -> str:
        return self._provider

    @property
    def model(self) -> str:
        return self._model

    @property
    def video_capabilities(self) -> VideoCapabilities:
        """What this workflow's binding table says it can do.

        This is not a fallback declaration read only when bypassing the factory: the wrapper's tier query
        (``CustomVideoBackend.video_capabilities_for_tier``) deliberately does not short-circuit to the merged result injected by
        the factory, but uses the wrapped backend's declaration here as the base and layers user overrides on top. The
        pre-generation capability gate goes exactly that way: claim one bit less here and the gate blocks it before the request reaches :meth:`generate`.
        """
        return binding_video_capabilities(self._definition)

    async def generate(self, request: VideoGenerationRequest) -> VideoGenerationResult:
        bindings = self._definition.get("bindings") or {}
        if request.start_image is not None and not _targets(bindings.get("start_image")):
            raise VideoCapabilityError("video_first_frame_unsupported", provider=self.name, model=self.model)
        if request.end_image is not None and not _targets(bindings.get("end_image")):
            raise VideoCapabilityError("video_last_frame_unsupported", provider=self.name, model=self.model)
        count = len(request.reference_images or [])
        slots = derive_video_capabilities(self._definition).max_reference_images
        if count > slots:
            raise VideoCapabilityError(
                "video_reference_images_exceeded",
                names=excess_image_names(slots, count, request.reference_images or []),
                model=self._model,
                limit=slots,
                count=count,
            )
        if (
            request.reference_audio_files
            or self._definition["bindings"].get("reference_audio")
            or self._definition["bindings"].get("aspect_ratio")
        ):
            await asyncio.to_thread(
                build_workflow,
                self._definition,
                prompt=request.prompt,
                aspect_ratio=request.aspect_ratio,
                resolution=request.resolution,
                duration_seconds=request.duration_seconds,
                media=MediaInputs(
                    start_image=str(request.start_image) if request.start_image else None,
                    end_image=str(request.end_image) if request.end_image else None,
                    reference_images=tuple(str(path) for path in request.reference_images or []),
                    reference_audio_files=tuple(str(path) for path in request.reference_audio_files or []),
                ),
                seed=request.seed,
            )
        job_label = request.task_id or self._job_label or uuid4().hex
        async with artifact_http_client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True) as http:
            media = await self._upload_media(http, request, job_label=job_label)
            built = await asyncio.to_thread(
                build_workflow,
                self._definition,
                prompt=request.prompt,
                aspect_ratio=request.aspect_ratio,
                # Duration is passed on as is: when ``frames`` is unbound or the frame rate can't be read, the construction layer skips the
                # frame count conversion itself; adding a default here would only turn "this workflow's duration is not driven by ArcReel" into a specific number of seconds.
                duration_seconds=request.duration_seconds,
                resolution=request.resolution,
                media=media,
                seed=request.seed,
            )
            prompt_id = await self._client.submit_prompt(
                http,
                built.workflow,
                client_id=client_id_for(job_label),
                record=lambda stage, body: notify_provider_response(request, stage, body),
            )
            await self._persist_provider_job_id(
                request, prompt_id, provider=self._provider, endpoint=self._client.base_url
            )
            picked = await self._execution.fetch_artifact(
                http,
                prompt_id,
                output_path=request.output_path,
                poll_timeout_seconds=request.poll_timeout_seconds,
                record=lambda stage, body: notify_provider_response(request, stage, body),
            )
            return self._result(request, prompt_id, picked, built=built)

    async def resume_video(self, job_id: str, request: VideoGenerationRequest) -> VideoGenerationResult:
        """Continue an already submitted execution: go straight to polling, neither re-uploading assets nor resubmitting the workflow.

        ``prompt_id`` is the ``provider_job_id``, and ComfyUI execution happens entirely on the server; resubmitting would run the
        same graph again on the user's GPU. The ``output`` binding is read from the **current** endpoint definition: if the user
        changed the bindings before resuming, fetching artifacts by the new binding is the only sensible rule, and not finding one is ``comfyui_output_missing``.

        The actual seed and workflow fingerprint don't come back with resume: both exist only in the construction at submit time, and this path doesn't construct.

        The domain is the one from submit time (``submitted_base_url``, replayed from the task row by resume_executor), the same rule
        as the declarative runtime: the provider's base_url may change after submit, while this job lives on the original ComfyUI
        machine. Asking the current domain would ask a different machine, which answers "no such prompt_id": an execution still
        producing output would be judged lost while the user's GPU is still spinning for it. The domain is a connection dimension, not a protocol dimension.
        """
        submitted = request.submitted_base_url
        if submitted and submitted != self._base_url:
            return await self._bound_to(submitted).resume_video(job_id, request)
        async with artifact_http_client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True) as http:
            picked = await self._execution.fetch_artifact(
                http,
                job_id,
                output_path=request.output_path,
                poll_timeout_seconds=request.poll_timeout_seconds,
                record=lambda stage, body: notify_provider_response(request, stage, body),
                # "Execution not found" during resume counts as resume_expired: the worker then marks it failed and settles that pending
                # call row, rather than treating it as a generation failure that can be retried on the spot.
                lost_error=lambda prompt_id: ResumeExpiredError(job_id=prompt_id, provider=self._provider),
            )
            return self._result(request, job_id, picked, built=None)

    def _bound_to(self, base_url: str) -> ComfyuiVideoBackend:
        """Another instance with the same definition and a different domain: polling, fetching and stopping must all land on the same machine."""
        return ComfyuiVideoBackend(
            provider_id=self._provider,
            model=self._model,
            base_url=base_url,
            api_key=self._api_key,
            definition=self._definition,
            job_label=self._job_label,
        )

    def _result(
        self,
        request: VideoGenerationRequest,
        prompt_id: str,
        picked: PickedArtifact,
        *,
        built: BuiltWorkflow | None,
    ) -> VideoGenerationResult:
        """Pack the fetched artifact into a result; ``built`` being ``None`` means this job is a resume (never constructed)."""
        warnings: tuple[Mapping[str, Any], ...] = ()
        if picked.count > 1:
            warnings = (
                {"key": "comfyui_multiple_outputs", "params": {"count": picked.count, "filename": picked.filename}},
            )
        return VideoGenerationResult(
            video_path=request.output_path,
            provider=self._provider,
            model=self._model,
            duration_seconds=request.duration_seconds,
            video_uri=self._execution.view_url(picked.artifact),
            task_id=prompt_id,
            # The actual seed and workflow fingerprint exist only in the construction at submit time: together they tell "which graph and
            # which seed produced this version", and the resume path constructed neither, so both are absent together rather than each given a fake value.
            seed=built.seed if built is not None else None,
            generate_audio=(request.video_capabilities or self.video_capabilities)
            .audio_track_for_route("r2v" if request.reference_images else "i2v")
            .output_audio(request.generate_audio),
            provenance={"workflow_sha256": built.workflow_sha256} if built is not None else None,
            warnings=warnings,
        )

    async def _upload_media(
        self, http: httpx.AsyncClient, request: VideoGenerationRequest, *, job_label: str
    ) -> MediaInputs:
        """上传绑定的首尾帧，以及已通过槽位容量校验的全部参考图。"""
        images = await asyncio.to_thread(read_video_images, request, self.model)
        start = await self._upload_one(http, request.start_image, "start_image", images, job_label=job_label)
        end = await self._upload_one(http, request.end_image, "end_image", images, job_label=job_label)
        references: list[str] = []
        for index, path in enumerate(request.reference_images or []):
            references.append(
                await self._client.upload_media(
                    http,
                    path,
                    image=images[Path(path)],
                    filename=upload_filename(job_label, "reference_images", path, index),
                )
            )
        audio = []
        for index, path in enumerate(request.reference_audio_files or []):
            audio.append(
                await self._client.upload_media(
                    http, path, filename=upload_filename(job_label, "reference_audio", path, index)
                )
            )
        return MediaInputs(
            start_image=start, end_image=end, reference_images=tuple(references), reference_audio_files=tuple(audio)
        )

    async def _upload_one(
        self,
        http: httpx.AsyncClient,
        path: Path | None,
        key: str,
        images: Mapping[Path, ReferenceImageData],
        *,
        job_label: str,
    ) -> str | None:
        if path is None:
            return None
        return await self._client.upload_media(
            http, path, image=images[Path(path)], filename=upload_filename(job_label, key, path)
        )


def _targets(raw: object) -> list[Mapping[str, Any]]:
    return [target for target in raw if isinstance(target, Mapping)] if isinstance(raw, list) else []


def binding_video_capabilities(definition: Mapping[str, Any]) -> VideoCapabilities:
    from lib.backends.video_capabilities import channel_projection
    from lib.custom_provider.comfyui.capabilities import comfyui_description

    return channel_projection(comfyui_description(definition, "video"))
