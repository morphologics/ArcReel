"""Preview request: render the request about to be sent from the definition and parameters, sending not a single byte out.

Rendering uses the runtime's own :func:`render_request`, so the previewed shape is exactly what would really be sent;
the only differences are three substitutions, none changing template semantics: credentials enter the render context
as masked values (the api_key placeholder is only allowed in the auth section, so masking naturally lands only on
credential injection points and never touches identical unrelated substrings in host / prompt / request body),
materials are replaced by size summaries, and ``task_id`` / ``result_id`` in the poll section stay placeholders
unchanged (before submission they don't exist yet).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from arcreel_market_core.endpoint_definition import (
    RenderedRequest,
    TemplateRenderError,
    build_context,
    definition_media_type,
    render_request,
)
from lib.backends.video_frame_slots import resolve_first_frame_aspect_ratio
from lib.custom_provider.builtin_definitions import declarative_video_capabilities
from lib.custom_provider.declarative_backend import (
    OVERRIDE_BASE_URL,
    apply_path_overrides,
    normalize_declarative_base_url,
)
from lib.custom_provider.path_overrides import NO_PATH_OVERRIDES, PathOverrides, raw_base_url

from .errors import EndpointTestDefinitionError
from .inputs import ASSET_SOURCES, EndpointTestAssets, EndpointTestCredentials, EndpointTestParameters

#: Placeholders kept unchanged in a credential-less preview: the purpose of preview is to check fields against provider docs, and absent credentials should not collapse the request shape.
UNRESOLVED_API_KEY = "{{ api_key }}"
UNRESOLVED_BASE_URL = "{{ base_url }}"

#: Values in the poll and secondary fetch sections that only exist after submission: preview always keeps the placeholder.
UNRESOLVED_TASK_ID = "{{ task_id }}"
UNRESOLVED_RESULT_ID = "{{ result_id }}"

_MASK_TAIL = 4
_MASK = "****"
#: auth.query additions are percent-encoded, so the mask becomes ``%2A%2A%2A%2A``; the preview URL restores it to the usual form.
_ENCODED_MASK = quote(_MASK, safe="")


@dataclass(frozen=True)
class PreviewedRequest:
    """One request section after rendering and redaction."""

    method: str
    url: str
    headers: dict[str, str]
    body: object | None


@dataclass(frozen=True)
class RequestPreview:
    """Everything one preview produces: submit, poll, and the fetch request when the definition declares a secondary fetch section.

    ``conversions`` explains "how this request was computed"; its shape is decided by kind and goes into the response
    body unchanged: declarative endpoint requests come entirely from direct template filling with no conversion to
    explain, so it is ``None``; for ComfyUI endpoints size, frame count, seed and graph adjustment are all computed, keys
    in :class:`~.comfyui.ComfyuiConversions`.
    """

    submit: PreviewedRequest
    poll: PreviewedRequest
    result: PreviewedRequest | None
    conversions: Mapping[str, Any] | None = None


def preview_request(
    definition: Mapping[str, Any],
    parameters: EndpointTestParameters,
    *,
    credentials: EndpointTestCredentials | None = None,
    assets: EndpointTestAssets | None = None,
    placeholder_missing_assets: bool = True,
    path_overrides: PathOverrides = NO_PATH_OVERRIDES,
) -> RequestPreview:
    """Render the submit / poll / result request sections. The definition must already have passed the shared validator.

    ``path_overrides`` are the model row's path overrides (``docs/adr/0101``), relative to the unchanged base_url, same as a real send.

    ``placeholder_missing_assets`` is True only for standalone preview: there, materials not uploaded get placeholder
    summaries per declaration so the user can check fields against docs. The test connection result passes False -- what
    it records must be the shape really sent, and the runtime deletes the whole field for absent materials.
    """
    api_key = masked_api_key(credentials.api_key) if credentials else UNRESOLVED_API_KEY
    base_url = _preview_base_url(definition, credentials)
    definition = apply_path_overrides(definition, path_overrides)
    inputs = asset_summaries(definition.get("inputs") or {}, assets, placeholder_missing=placeholder_missing_assets)
    media_type = definition_media_type(definition)
    generation = (
        _video_variables(definition, parameters, inputs)
        if media_type == "video"
        else {
            "prompt": parameters.prompt,
            "aspect_ratio": parameters.aspect_ratio,
            "resolution": parameters.resolution,
            "seed": None,
        }
    )
    context = build_context(
        {
            "api_key": api_key,
            "base_url": base_url,
            OVERRIDE_BASE_URL: raw_base_url(credentials.base_url) if credentials else base_url,
            "model": parameters.model,
            **generation,
            "task_id": UNRESOLVED_TASK_ID,
            "result_id": UNRESOLVED_RESULT_ID,
        },
        inputs,
        definition.get("defaults"),
        media_type=media_type,
    )
    return RequestPreview(
        submit=_preview_section(definition, "submit", context),
        poll=_preview_section(definition, "poll", context),
        result=_preview_section(definition, "result", context) if "result" in definition else None,
    )


def _video_variables(
    definition: Mapping[str, Any], parameters: EndpointTestParameters, inputs: Mapping[str, object]
) -> dict[str, object]:
    """Generation parameter variables of a video definition."""
    # The rendered request must match the real send: endpoints declaring first_frame_ratio_adaptive_only only accept
    # adaptive on requests with a first frame, so apply the same override based on whether a first frame is actually rendered into the request.
    aspect_ratio = resolve_first_frame_aspect_ratio(
        caps=declarative_video_capabilities(definition),
        aspect_ratio=parameters.aspect_ratio,
        has_first_frame=any(
            inputs.get(name) is not None
            for name, declaration in (definition.get("inputs") or {}).items()
            if declaration.get("source") == "start_image"
        ),
    )
    return {
        "prompt": parameters.prompt,
        "duration": parameters.duration_seconds,
        "duration_seconds": parameters.duration_seconds,
        "aspect_ratio": aspect_ratio,
        "resolution": parameters.resolution,
        "generate_audio": parameters.generate_audio,
        "seed": None,
    }


def asset_summaries(
    declarations: Mapping[str, Mapping[str, str]],
    assets: EndpointTestAssets | None,
    *,
    placeholder_missing: bool = True,
) -> dict[str, object]:
    """Replace materials with summaries like ``<data:image/png;base64, 1234 bytes>``.

    When ``placeholder_missing`` is True (standalone preview), sources not uploaded get placeholder summaries per
    declaration instead of being left empty: leaving them empty would make the ``$when`` guard and whole-string
    placeholders delete the entire field, and the previewed request would lack a section, while on a real send the user
    would include the materials. When False (test connection result) keep absent ones as ``None`` -- same shape as the
    runtime ``encode_inputs``, so the field is deleted as in a real send.
    """
    summaries: dict[str, object] = {}
    for name, declaration in declarations.items():
        source = declaration["source"]
        encoding = declaration["encoding"]
        if ASSET_SOURCES.get(source, False):
            items = assets.items(source) if assets else []
            if items:
                summaries[name] = [_summary(encoding, item.mime_type, len(item.content)) for item in items]
            else:
                summaries[name] = [_placeholder_summary(encoding, source)] if placeholder_missing else None
            continue
        raw = assets.single(source) if assets else None
        if raw is not None:
            summaries[name] = _summary(encoding, raw.mime_type, len(raw.content))
        else:
            summaries[name] = _placeholder_summary(encoding, source) if placeholder_missing else None
    return summaries


def masked_api_key(api_key: str) -> str:
    """Masked form of the credential: ``****`` plus the last 4 characters. An empty string is returned as is -- an empty credential has nothing to mask."""
    if not api_key:
        return api_key
    return f"{_MASK}{api_key[-_MASK_TAIL:]}" if len(api_key) > _MASK_TAIL else _MASK


def restore_mask_in_url(url: str) -> str:
    """Restore the percent-encoded mask in a URL to ``****``.

    Only the encoded form is replaced, never any substring of the credential itself -- the encoded form of ``****`` does not appear in a real address.
    """
    return url.replace(_ENCODED_MASK, _MASK)


def _preview_base_url(definition: Mapping[str, Any], credentials: EndpointTestCredentials | None) -> str:
    # Same normalisation as the runtime: when the definition has an explicit version segment, strip the trailing version segment of the config; preview and real-send URLs must match.
    if credentials:
        return normalize_declarative_base_url(credentials.base_url, definition)
    meta = definition.get("meta")
    hints = meta.get("hints") if isinstance(meta, Mapping) else None
    hinted = hints.get("base_url") if isinstance(hints, Mapping) else None
    if isinstance(hinted, str) and hinted:
        return normalize_declarative_base_url(hinted, definition)
    return UNRESOLVED_BASE_URL


def _preview_section(
    definition: Mapping[str, Any],
    section: str,
    context: Mapping[str, object],
) -> PreviewedRequest:
    rendered = _render(definition, section, context)
    return PreviewedRequest(
        method=rendered.method,
        # Only restore the percent-encoded mask to ****, never do substring replacement on the credential itself.
        url=rendered.url.replace(_ENCODED_MASK, _MASK),
        headers=dict(rendered.headers),
        body=rendered.body,
    )


def _render(definition: Mapping[str, Any], section: str, context: Mapping[str, object]) -> RenderedRequest:
    try:
        return render_request(
            definition[section],
            context,
            enum_maps=definition.get("enum_maps"),
            auth=definition.get("auth"),
        )
    except TemplateRenderError as exc:
        raise EndpointTestDefinitionError.from_render_failure(section, exc) from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise EndpointTestDefinitionError.from_render_failure(section, str(exc)) from exc


def _summary(encoding: str, mime_type: str, size: int) -> str:
    return f"<{_encoding_label(encoding, mime_type)}, {size} bytes>"


def _placeholder_summary(encoding: str, source: str) -> str:
    return f"<{_encoding_label(encoding, _PLACEHOLDER_MIME_TYPES[source])}, {source} not uploaded>"


def _encoding_label(encoding: str, mime_type: str) -> str:
    return f"data:{mime_type};base64" if encoding == "data_uri" else "base64"


_PLACEHOLDER_MIME_TYPES = {
    "start_image": "image/png",
    "end_image": "image/png",
    "reference_images": "image/png",
    "reference_audio_files": "audio/mpeg",
}
