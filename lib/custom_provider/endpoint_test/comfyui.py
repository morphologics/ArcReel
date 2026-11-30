"""Two modes of ComfyUI endpoints in endpoint testing: preview request and test connection.

The preview request renders exactly the request body the runtime would POST to ``/prompt`` -- the same
:func:`build_workflow`, the same ``auth`` rendering, the same ``client_id`` shape; there are only three differences,
none of which change semantics: credentials enter ``auth`` rendering as masked values, materials are replaced by
size summaries (preview does not upload, and the reference names the server knows only exist in the upload
response), and ``prompt_id`` stays a placeholder. The three substitutions on the declarative side correspond to these
one to one.

Besides the request body, a conversion explanation is attached: size, frame count, seed and "which nodes this graph
adjustment deleted" are all computed, and a JSON of dozens of nodes alone cannot answer "how many pixels did the
720p I picked actually become".

"Check response" is not here -- ComfyUI artifact extraction reads three fixed keys of the node bound to ``output``,
with no user-configurable value path to check (``docs/adr/0081``); the mode matrix in :mod:`.modes` already blocks it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from random import Random
from secrets import token_hex
from typing import Any
from urllib.parse import urlencode

from arcreel_market_core.auth_section import declares_credentials, render_auth
from arcreel_market_core.video_backend_contract import VideoCapabilityError
from lib.backends.image_errors import ImageCapabilityError
from lib.custom_provider.comfyui.comfyui_backend import ComfyuiVideoBackend
from lib.custom_provider.comfyui.comfyui_client import client_id_for, normalize_comfyui_base_url
from lib.custom_provider.comfyui.comfyui_image_backend import ComfyuiImageBackend
from lib.custom_provider.comfyui.request_builder import BuiltWorkflow, MediaInputs, build_workflow
from lib.custom_provider.path_overrides import NO_PATH_OVERRIDES, PathOverrides

from .inputs import EndpointTestAssets, EndpointTestCredentials, EndpointTestParameters
from .preview import (
    UNRESOLVED_API_KEY,
    UNRESOLVED_BASE_URL,
    PreviewedRequest,
    RequestPreview,
    masked_api_key,
    restore_mask_in_url,
)
from .trial_run import TrialRunTarget, provider_from_base_url

#: Values that only exist after submission: preview always keeps the placeholder, same shape as ``{{ task_id }}`` on the declarative side.
UNRESOLVED_PROMPT_ID = "{{ prompt_id }}"

_TRIAL_RUN_LABEL_PREFIX = "endpoint-test-"


@dataclass(frozen=True)
class ComfyuiConversions:
    """Conversion explanation attached to the preview request: how several values in this workflow are computed from one generation request.

    ``width`` / ``height`` / ``frames`` / ``seed`` being ``None`` means that dimension does not drive this workflow
    (unbound, or the size dimension is bound on only one side and therefore fixed), and the literal values in the
    workflow are kept as is -- exactly the cell the user most needs to see: the resolution they picked on the project
    page has no effect on this endpoint at all.
    """

    #: Fingerprint of the workflow actually sent, the same value recorded in the final video version metadata, so one can check which graph a version came from.
    workflow_sha256: str
    aspect_ratio: str
    resolution: str | None
    duration_seconds: float | None
    width: int | None
    height: int | None
    frames: int | None
    seed: int | None
    negative_prompt: str
    dropped_nodes: tuple[str, ...]

    @classmethod
    def of(cls, built: BuiltWorkflow, parameters: EndpointTestParameters) -> ComfyuiConversions:
        return cls(
            workflow_sha256=built.workflow_sha256,
            aspect_ratio=parameters.aspect_ratio,
            resolution=parameters.resolution,
            duration_seconds=parameters.duration_seconds,
            width=built.width,
            height=built.height,
            frames=built.frames,
            seed=built.seed,
            negative_prompt=built.negative_prompt,
            dropped_nodes=built.dropped_nodes,
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "workflow_sha256": self.workflow_sha256,
            "aspect_ratio": self.aspect_ratio,
            "resolution": self.resolution,
            "duration_seconds": self.duration_seconds,
            "width": self.width,
            "height": self.height,
            "frames": self.frames,
            "seed": self.seed,
            "negative_prompt": self.negative_prompt,
            "dropped_nodes": list(self.dropped_nodes),
        }


def preview_comfyui_request(
    definition: Mapping[str, Any],
    parameters: EndpointTestParameters,
    *,
    credentials: EndpointTestCredentials | None = None,
    assets: EndpointTestAssets | None = None,
    placeholder_missing_assets: bool = True,
    path_overrides: PathOverrides = NO_PATH_OVERRIDES,
    rng: Random | None = None,
) -> RequestPreview:
    """Render the request body of ``POST /prompt`` with its conversion explanation. The definition must already have passed the shared validator.

    The polling section is given too (``GET /history/{prompt_id}``): it carries the same credentials as submission, and
    ComfyUI is mostly behind a reverse proxy, so what the user wants to check is "will this set of headers be sent
    unchanged on every route". The artifact download section is not given -- the query parameters of ``/view`` are only
    known after the artifact entry comes back, and inventing a filename is not a preview.

    ComfyUI endpoints do not allow path overrides (``docs/adr/0101``), ``path_overrides`` is always empty.

    ``rng`` is the injection point of the random seed, the same seam as :func:`build_workflow`; entries with
    ``policy: random`` produce a new seed on every preview, which is exactly what will happen on a real submission.
    """
    api_key = masked_api_key(credentials.api_key) if credentials else UNRESOLVED_API_KEY
    base_url = normalize_comfyui_base_url(credentials.base_url) if credentials and credentials.base_url else ""
    headers, query = render_auth(definition.get("auth") or {}, api_key=api_key)
    built = build_workflow(
        definition,
        prompt=parameters.prompt,
        aspect_ratio=parameters.aspect_ratio,
        resolution=parameters.resolution,
        # Duration is passed through unchanged, same handling as the backend: when ``frames`` is unbound or the frame rate cannot be read, the builder skips the conversion itself.
        duration_seconds=parameters.duration_seconds,
        media=_preview_media(
            definition, assets, model=parameters.model, placeholder_missing=placeholder_missing_assets
        ),
        rng=rng,
    )
    return RequestPreview(
        submit=PreviewedRequest(
            method="POST",
            url=_preview_url(base_url, "/prompt", query),
            headers=dict(headers),
            # ``client_id`` uses the same construction as a real send: the preview must show the shape of the real send, and this
            # string is exactly the mark by which the user recognises ArcReel in the ComfyUI queue UI.
            body={"prompt": built.workflow, "client_id": client_id_for(UNRESOLVED_PROMPT_ID)},
        ),
        poll=PreviewedRequest(
            method="GET",
            url=_preview_url(base_url, f"/history/{UNRESOLVED_PROMPT_ID}", query),
            headers=dict(headers),
            body=None,
        ),
        result=None,
        conversions=ComfyuiConversions.of(built, parameters).to_payload(),
    )


def comfyui_credential_needs(definition: Mapping[str, Any]) -> tuple[bool, bool]:
    """Whether this definition needs ``base_url`` / ``api_key``.

    ``base_url`` is always needed: all ComfyUI routes are under the service root, and the definition contains no
    absolute address. ``api_key`` is only needed when the ``auth`` section will actually send credentials -- ComfyUI has
    no native auth, credentials only exist for deployments behind a reverse proxy. "Non-empty" is judged by whether the
    two tables have entries (:func:`declares_credentials`), not by the ``auth`` object itself: ``{"headers": {}}`` is a
    valid definition that renders no header at all, and demanding an api_key for it would lock an unprotected ComfyUI
    out of preview and test connection.
    """
    return True, declares_credentials(definition.get("auth") or {})


def comfyui_target(
    definition: Mapping[str, Any],
    credentials: EndpointTestCredentials,
    parameters: EndpointTestParameters,
    *,
    provider: str | None = None,
) -> TrialRunTarget:
    """Target for an inline ComfyUI definition: build the backend by the media type the definition declares, running the production path.

    Both kinds of endpoint take the same path: the image endpoint backend is fully isomorphic to the video one except
    for request / result types (submit, poll, fetch and stop all live in the shared execution layer), so here only the
    class is swapped by ``media_type``, without a separate test path for images.

    The capability gate is not run (see :attr:`TrialRunTarget.gate_capabilities`): ComfyUI endpoints have a fixed cost
    of 0, and capabilities are only derived from node bindings, while the inline definition entry point has no derived
    result.

    The result body does not contain the rendered submit request: the random seed and material reference names of the
    workflow actually sent are only fixed at the moment of submission, and putting a preview into the result would make
    the user think that is what was submitted. For the request shape, see the preview request card.
    """
    label = provider or provider_from_base_url(credentials.base_url)
    media_type = str(definition.get("media_type") or "video")
    # The name of this job in the ComfyUI queue UI (``client_id`` is ``arcreel-<job_label>``, and uploaded materials are
    # named after it too). Test connection does not go through a worker and has no task_id; the backend's fallback is a
    # random hex string -- the user could not tell which job in their own manually run queue is the "test connection" they
    # just clicked. A random part is kept in the suffix: the same endpoint can be tested several times in a row, and name
    # clashes would make uploaded materials overwrite each other.
    job_label = f"{_TRIAL_RUN_LABEL_PREFIX}{token_hex(4)}"

    async def build() -> ComfyuiVideoBackend | ComfyuiImageBackend:
        backend_class = ComfyuiImageBackend if media_type == "image" else ComfyuiVideoBackend
        return backend_class(
            provider_id=label,
            model=parameters.model,
            base_url=credentials.base_url,
            api_key=credentials.api_key,
            definition=definition,
            job_label=job_label,
        )

    return TrialRunTarget(
        provider=label,
        model=parameters.model,
        build_backend=build,
        definition=definition,
        media_type=media_type,
        gate_capabilities=False,
    )


def _preview_url(base_url: str, path: str, query: Mapping[str, str]) -> str:
    """Preview URL of one route. When credentials are absent the host part stays a placeholder, so the request shape does not collapse."""
    url = f"{base_url or UNRESOLVED_BASE_URL}{path}"
    return restore_mask_in_url(f"{url}?{urlencode(query)}") if query else url


def _preview_media(
    definition: Mapping[str, Any],
    assets: EndpointTestAssets | None,
    *,
    model: str,
    placeholder_missing: bool,
) -> MediaInputs:
    """把素材换成摘要填进读图节点。

    ``placeholder_missing`` 为 True 时（独立预览），绑定了却没上传的格子按声明生成占位摘要：
    留空会让改图那一步把这些读图节点连同下游删掉，预览出来的就是一份缺了半条链路的图，而真发时
    用户是会带上素材的。参考音频同样按绑定段数占位。参考图只按**实际上传的张数**填——张数少于格子数正是会触发改图的那种输入，
    删了哪些节点由换算说明给出，这一格恰恰是预览最该说清的事。
    """
    bindings: Mapping[str, Any] = definition.get("bindings") or {}
    uploaded = assets.items("reference_images") if assets else []
    slots = len(_targets(bindings.get("reference_images")))
    if len(uploaded) > slots:
        media = definition.get("media_type") or "video"
        names = ", ".join(f"#{i}" for i in range(slots + 1, len(uploaded) + 1))
        if media == "image":
            raise ImageCapabilityError(
                "image_reference_images_exceeded", model=model, limit=slots, count=len(uploaded), names=names
            )
        raise VideoCapabilityError(
            "video_reference_images_exceeded", model=model, limit=slots, count=len(uploaded), names=names
        )
    if assets and assets.single("start_image") and not _targets(bindings.get("start_image")):
        raise VideoCapabilityError("video_first_frame_unsupported", provider="ComfyUI", model=model)
    if assets and assets.single("end_image") and not _targets(bindings.get("end_image")):
        raise VideoCapabilityError("video_last_frame_unsupported", provider="ComfyUI", model=model)
    if uploaded:
        references = tuple(_summary("reference_images", item.content) for item in uploaded)
    else:
        references = tuple(_placeholder("reference_images") for _ in range(slots)) if placeholder_missing else ()
    uploaded_audio = assets.items("reference_audio_files") if assets else []
    if uploaded_audio:
        audio = tuple(_summary("reference_audio_files", item.content) for item in uploaded_audio)
    elif placeholder_missing:
        audio = tuple(_placeholder("reference_audio_files") for _ in _targets(bindings.get("reference_audio")))
    else:
        audio = ()
    return MediaInputs(
        start_image=_single_media(assets, bindings, "start_image", placeholder_missing=placeholder_missing),
        end_image=_single_media(assets, bindings, "end_image", placeholder_missing=placeholder_missing),
        reference_images=references,
        reference_audio_files=audio,
    )


def _single_media(
    assets: EndpointTestAssets | None,
    bindings: Mapping[str, Any],
    key: str,
    *,
    placeholder_missing: bool,
) -> str | None:
    if not _targets(bindings.get(key)):
        return None
    raw = assets.single(key) if assets else None
    if raw is not None:
        return _summary(key, raw.content)
    return _placeholder(key) if placeholder_missing else None


def _summary(key: str, content: bytes) -> str:
    return f"<{key}, {len(content)} bytes>"


def _placeholder(key: str) -> str:
    return f"<{key} not uploaded>"


def _targets(raw: object) -> list[Mapping[str, Any]]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    return [target for target in raw if isinstance(target, Mapping)]
