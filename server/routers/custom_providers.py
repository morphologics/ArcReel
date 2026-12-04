"""
Custom provider management API.

Provides endpoints for custom provider CRUD, model management, model discovery and connectivity checks.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AfterValidator, BaseModel, Field, ValidationError, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from arcreel_catalog_core import CatalogEntry
from arcreel_market_core.endpoint_definition import COMFYUI_KIND
from arcreel_market_core.video_backend_contract import (
    VideoAudioMode,
)
from lib.backends.artifact_download_guard import artifact_http_client
from lib.backends.http_status_errors import raise_for_status_redacted
from lib.backends.image_backends.base import ImageCapability
from lib.backends.image_capabilities import custom_image_quality_options
from lib.backends.video_capabilities import projected_video_capabilities
from lib.capabilities.override_schema import LEGACY_AUDIO_KEYS, OVERRIDE_KEYS, same_override_value
from lib.catalog.model_id import has_dot_segment
from lib.catalog.query import binding_key, find_bound_entry
from lib.config.model_setting_keys import PROJECT_MODEL_SETTING_KEYS
from lib.config.repository import mask_secret
from lib.config.resolver import VoiceConsistency, derive_voice_consistency
from lib.config.tts import TTS_KEYS
from lib.custom_provider import is_custom_endpoint, make_provider_id
from lib.custom_provider.capabilities import (
    custom_image_snapshot,
    custom_video_snapshot,
    filter_valid_overrides,
)
from lib.custom_provider.capability_view import (
    CapabilityView,
    OverrideRejected,
    custom_capability_view,
    overridable_keys,
    validate_snapshot_overrides,
    validate_text_overrides,
)
from lib.custom_provider.discovery_formats import endpoint_attachment_holds, is_comfyui_protocol
from lib.custom_provider.endpoint_resolution import endpoint_spec_from_row, resolve_endpoint_spec
from lib.custom_provider.endpoints import (
    ENDPOINT_REGISTRY,
    EndpointSpec,
    endpoint_spec_to_dict,
    get_endpoint_spec,
    infer_endpoint,
    static_media_type,
)
from lib.custom_provider.model_facts import (
    COMFYUI_VIDEO_OVERRIDE_KEYS,
    matched_entry_summary,
    model_fact_overrides,
    model_fact_type_name,
    model_fact_value_matches,
    text_capability_snapshot,
)
from lib.custom_provider.path_overrides import BaseUrlRule, effective_path_overrides, path_problem
from lib.db import get_async_session
from lib.db.base import dt_to_iso
from lib.db.models.custom_provider import CustomProviderModel
from lib.db.repositories.custom_endpoint_repo import CustomEndpointRepository
from lib.db.repositories.custom_provider_repo import CustomProviderRepository
from lib.infra.api_errors import BadRequestError
from lib.infra.async_thread import run_sync_transaction
from lib.speech.narration_config import TTS_BACKEND_FIELD, TTS_GROUP_FIELDS
from server.i18n import Translator


def _validate_endpoint(value: str) -> str:
    """Pydantic layer validates the shape of a built-in key or a valid custom endpoint key; existence is confirmed
    asynchronously by the write transaction.
    """
    if value not in ENDPOINT_REGISTRY and not is_custom_endpoint(value):
        raise ValueError(f"unknown endpoint: {value!r}")
    return value


# On the write path the endpoint field always goes through runtime validation; the key set follows ENDPOINT_REGISTRY
# automatically.
# The response path needs no validation, plain str.
EndpointType = Annotated[str, AfterValidator(_validate_endpoint)]
DiscoveryFormatLiteral = Literal["openai", "google", "comfyui", "elevenlabs"]

# Concurrency-limit field type: nullable positive integer (>=1); None = unset -> capacity loading falls back to the
# global default.
MaxWorkers = Annotated[int | None, Field(default=None, ge=1)]

CAPABILITY_OVERRIDE_ALLOWLIST = frozenset().union(*OVERRIDE_KEYS.values(), LEGACY_AUDIO_KEYS)


_IMAGE_CAPABILITY_BY_OVERRIDE_KEY: dict[str, ImageCapability] = {
    "text_to_image": ImageCapability.TEXT_TO_IMAGE,
    "image_to_image": ImageCapability.IMAGE_TO_IMAGE,
}


def _comfyui_override_keys(media_type: str) -> frozenset[str]:
    """Override dimensions accepted on a ComfyUI endpoint: only the selectable durations of video rows (docs/adr/0104)."""
    return COMFYUI_VIDEO_OVERRIDE_KEYS if media_type == "video" else frozenset()


def _narrow_to_allowlist(overrides: dict[str, object]) -> dict[str, object]:
    """Narrow down to the open allowlist. Shared by the write side and the echo side, so both key sets come from one
    source instead of being derived separately and kept consistent only by comment convention.
    """
    return {k: v for k, v in overrides.items() if k in CAPABILITY_OVERRIDE_ALLOWLIST}


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/custom-providers", tags=["Custom Providers"])

_CONNECTIVITY_CHECK_TIMEOUT = 15

#: Connectivity probe path for ComfyUI. On a zero-auth base install it can also be accessed anonymously, so it doubles
#: as the test for "is the address right".
_COMFYUI_SYSTEM_STATS_PATH = "/system_stats"

# Keys in the global DB settings that may reference a custom provider (dangling references are cleaned up when
# deleting a provider / model)
_BACKEND_SETTING_KEYS = (
    "default_video_backend",
    "default_image_backend",
    "default_image_backend_t2i",
    "default_image_backend_i2i",
    "default_text_backend",
    "default_audio_backend",
    "text_backend_simple",
    "text_backend_complex",
)

# Project-level override keys in project.json (named differently from the global keys: the resolver reads
# video_backend / audio_backend / image_provider_* per medium; text tier keys and the project default model keys share
# names with the global ones); this set is used when cleaning dangling project references.
# Deliberately excludes the video bucket keys (video_provider_i2v / video_provider_r2v): dangling video bucket
# references are caught by the resolve gate _ensure_video_bucket_capability raising an error, and the write side does
# not cascade-clean them (docs/adr/0054); image buckets have no matching capability gate, so they are still cleaned
# here
_PROJECT_BACKEND_KEYS = (
    "video_backend",
    "audio_backend",
    "image_provider_t2i",
    "image_provider_i2i",
    "default_image_backend",
    "text_backend_simple",
    "text_backend_complex",
    "default_text_backend",
)

# All keys in the global DB settings that may reference a custom model; references are rewritten from this set when a
# model's ID changes. Maintained separately from _BACKEND_SETTING_KEYS: the latter defines the cascade-cleanup scope
# on delete, where video bucket keys are excluded per ADR 0054, but an ID change must still follow them.
_GLOBAL_BUCKET_REFERENCE_KEYS = (
    *_BACKEND_SETTING_KEYS,
    "default_video_backend_i2v",
    "default_video_backend_r2v",
)


class ModelInput(BaseModel):
    model_id: str
    display_name: str
    endpoint: EndpointType
    is_default: bool = False
    is_enabled: bool = True
    resolution: str | None = None
    # Sparse override dict: model-fact dimensions and video channel-fact dimensions (docs/adr/0104); None or a missing
    # key = follow the entry and the channel declaration.
    # Saving the model list has whole-replacement semantics; this field must be sent back with the list, or existing
    # overrides are cleared.
    capability_overrides: dict[str, object] | None = None
    # Path overrides: request name -> fully replaced path (docs/adr/0101); like capability_overrides it must be sent
    # back with the list.
    # An empty dict collapses to None.
    path_overrides: dict[str, str] | None = None

    @field_validator("path_overrides")
    @classmethod
    def _empty_path_overrides_to_none(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        return value or None

    # Provider model multiplier (docs/adr/0100); multiplied with the provider multiplier and applied to the whole
    # reference cost.
    multiplier: float = Field(default=1.0, ge=0, allow_inf_nan=False)
    # Entry binding (docs/adr/0105): "model maker/official model name"; None = match the entry by name. Like the
    # overrides, it must be sent back with the list.
    entry_binding: str | None = None

    @field_validator("entry_binding")
    @classmethod
    def _entry_binding_shape(cls, value: str | None) -> str | None:
        """Entry binding only validates the shape "model maker/official model name", not whether the entry is still in
        the catalog: after the official data drops an entry, an existing binding sent back with a whole-table PUT
        must not block unrelated edits with a 422; the read side falls back to name matching for bindings it cannot
        find.
        """
        value = (value or "").strip() or None
        if value is not None and binding_key(value, "text") is None:
            raise ValueError("entry_binding must look like 'maker/name'")
        return value

    @field_validator("capability_overrides")
    @classmethod
    def _keep_open_capabilities_only(cls, value: dict[str, object] | None) -> dict[str, object] | None:
        """Silently drop override keys outside the open allowlist; an empty dict collapses to None.

        Keys outside the allowlist can only come from manual DB edits: the UI neither shows them nor offers a way to
        delete them, so if the write side raised an error for them the user would be stuck on a 422 they cannot
        resolve, unable even to save a display-name change. Dropping is the only exit for such keys, so the stored
        override dict only contains the currently open dimensions. The drop is silent to the user but logs a
        warning: it is the only trace of discarded data, needed when ops investigate "why did the DB value I changed
        disappear".
        """
        if not value:
            return None
        kept = _narrow_to_allowlist(value)
        if dropped := sorted(value.keys() - kept.keys()):
            logger.warning("Capability overrides contained keys that are not open; removed on save: %s", ", ".join(dropped))
        return kept or None

    def to_db_dict(self, endpoint_spec: EndpointSpec) -> dict:
        """Return a dict suitable for writing to the database.

        Prices are not on the model row: a model is priced by the price table of its matching entry (docs/adr/0106).
        Selectable durations and max output tokens are stored only as capability overrides and are not pre-filled on
        save: presets are only used to pre-fill when creating a model entry and as the runtime fallback
        (``docs/adr/0105``).

        Selectable durations of a ComfyUI video endpoint default to just the workflow's native duration; options
        after the user adds or removes some are stored as a ``durations`` override (``docs/adr/0082``, ``0104``):
        not stored when identical to the options derived from the endpoint; never stored when the endpoint cannot
        drive duration (empty option set), since that dimension is fixed by the workflow.

        The media type is read from the spec the caller already resolved: a ``ce-`` endpoint's media type is written
        in its own definition and cannot be inferred from the key prefix.
        """
        d = self.model_dump()
        overrides = d.get("capability_overrides")
        if endpoint_spec.kind == COMFYUI_KIND and isinstance(overrides, dict) and "durations" in overrides:
            endpoint_durations = endpoint_spec.endpoint_durations or []
            durations = overrides.get("durations")
            if not endpoint_durations or (
                isinstance(durations, list) and sorted(set(durations)) == sorted(set(endpoint_durations))
            ):
                overrides = {k: v for k, v in overrides.items() if k != "durations"}
            d["capability_overrides"] = overrides or None
        return d


class CreateProviderRequest(BaseModel):
    display_name: str
    discovery_format: DiscoveryFormatLiteral
    base_url: str
    api_key: str
    models: list[ModelInput] = []
    image_max_workers: MaxWorkers
    video_max_workers: MaxWorkers
    audio_max_workers: MaxWorkers


class UpdateProviderRequest(BaseModel):
    display_name: str | None = None
    base_url: str | None = None
    api_key: str | None = None


class FullUpdateProviderRequest(BaseModel):
    """PUT 全量更新：provider 元数据，以及可选的模型列表。

    ``models`` 不传（``None``）时不改模型：供应商详情的模型经供应商模型接口逐个保存，整表回传会覆盖其间单行的
    启停与设置。传列表时整体替换。
    """

    display_name: str
    base_url: str
    api_key: str | None = None
    models: list[ModelInput] | None = None
    # The concurrency limit is submitted in full with the PUT (empty input -> None -> global default); None means
    # clear, not "do not modify".
    image_max_workers: MaxWorkers
    video_max_workers: MaxWorkers
    audio_max_workers: MaxWorkers


class ConnectivityCheckRequest(BaseModel):
    # The connectivity check deliberately accepts any string; _run_connectivity_check soft-fails with 200 +
    # success=False.
    discovery_format: str
    base_url: str
    api_key: str


class EndpointRequestDescriptor(BaseModel):
    """调用端点发出的一条可覆盖路径的请求，与 lib.custom_provider.path_overrides.EndpointRequest 对齐。"""

    name: str
    display_name_key: str
    default_path: str
    placeholders: list[str]
    base_url_rule: BaseUrlRule


class ModelResponse(BaseModel):
    id: int
    model_id: str
    display_name: str
    endpoint: str
    is_default: bool
    is_enabled: bool
    resolution: str | None = None
    # System-derived values (all four fields); only video endpoints have them; None for non-video or when the endpoint
    # declaration is broken.
    system_capabilities: dict[str, object] | None = None
    audio_track: VideoAudioMode | None = None
    reference_route_audio_track: VideoAudioMode | None = None
    voice_consistency: VoiceConsistency | None = None
    # User overrides (sparse dict); a plain merge with system_capabilities gives the effective values.
    capability_overrides: dict[str, object] | None = None
    # Effective path overrides (docs/adr/0101): request names no longer present in the endpoint definition are not
    # echoed, and are dropped on the next save.
    path_overrides: dict[str, str] | None = None
    # Requests of the current endpoint whose path can be overridden (request name, display name key, default path),
    # used by the UI to render the request address.
    requests: list[EndpointRequestDescriptor] = []
    multiplier: float = 1.0
    entry_binding: str | None = None
    # Summary of the matched entry (maker / name / media_type / display_name / priced); None when no entry matches,
    # and calls of this model are recorded as unpriced.
    matched_entry: dict[str, object] | None = None
    qualities: list[str] = []


class ProviderResponse(BaseModel):
    id: int
    display_name: str
    discovery_format: str
    base_url: str
    api_key_masked: str
    models: list[ModelResponse]
    created_at: str | None = None
    image_max_workers: int | None = None
    video_max_workers: int | None = None
    audio_max_workers: int | None = None


class ConnectivityCheckResponse(BaseModel):
    success: bool
    message: str
    model_count: int = 0


class DiscoverResponse(BaseModel):
    models: list[dict] = []
    # This protocol has no enumerable model list. A ComfyUI "model" is a node choice inside the workflow, and the
    # server cannot give a list that maps to model rows; returning an empty list would be read as "none discovered",
    # and the frontend would show "please check the credential".
    # The frontend uses this flag to replace the "Discover models" button with an explanation.
    not_applicable: bool = False
    reason: str | None = None


class DiscoverAnthropicRequest(BaseModel):
    base_url: str | None = None
    api_key: str | None = None


class EndpointDescriptor(BaseModel):
    """前端从 catalog API 拿到的单条 endpoint 描述（与 lib.custom_provider.endpoints.EndpointSpec 对齐，去掉闭包）。"""

    key: str
    media_type: str
    family: str
    # Implementation form: "python" (backend code) | "declarative" (declarative definition) | "comfyui" (workflow plus
    # node bindings). The frontend uses this to decide whether "Copy as mine / View definition" is visible (only valid
    # for declarative endpoints), and to filter the endpoint selector's options by provider protocol.
    kind: str
    # Endpoint source: built-in (shipped with the release, not editable or deletable) or user-defined (stored in the
    # custom_endpoint table).
    # The frontend groups by this and only allows editing and deleting for custom.
    source: Literal["builtin", "custom"] = "builtin"
    display_name_key: str
    # Display name of a declarative endpoint (meta.name in the definition; proper nouns are not translated); None for
    # Python built-ins, where the frontend takes the i18n text by display_name_key. Exactly one of the two is set; the
    # frontend checks this field first when picking a name.
    display_name: str | None = None
    request_method: str
    request_path_template: str
    image_capabilities: list[str] | None = None
    # Whether this endpoint's execution layer actually passes down the end frame constraint; only meaningful for
    # video. The frontend uses it to narrow the "force on" choice in the last_frame override control; otherwise users
    # would only find out this path is closed by hitting a 422 on the write side.
    end_image_capable: bool = False
    # Four parameter constraints; only ComfyUI endpoints take non-default values (``docs/adr/0082``): whether ArcReel
    # can drive the size / duration dimensions is decided by node bindings, and when it cannot, the corresponding
    # selector is disabled with an explicit note; native_resolution is the tier this workflow actually produces when
    # no tier is chosen, used as the empty-value placeholder of the resolution selector.
    size_fixed: bool = False
    duration_fixed: bool = False
    # Second cause of empty options: frames is bound but no frame-rate source can be read. Like duration_fixed, it is
    # a flag that only picks the wording.
    duration_frame_rate_missing: bool = False
    # Options cannot be produced at all (frames not bound, bound but no frame-rate source, or a frame rate exists but
    # cannot be converted to whole-second options): the duration dimension is not driven by ArcReel; the option editor
    # of the model row is read-only and the project page does not render the duration control. The two flags above are
    # subsets of this one and only decide whether the wording says "inherently fixed", "missing frame-rate source, add
    # one" or "cannot convert to whole-second durations".
    duration_tier_empty: bool = False
    native_resolution: str | None = None
    # Requests whose path can be overridden (docs/adr/0101); empty list = this endpoint does not allow changing
    # request addresses.
    requests: list[EndpointRequestDescriptor] = []


class EndpointCatalogResponse(BaseModel):
    endpoints: list[EndpointDescriptor]


def _effective_overrides_for_response(
    endpoint: str,
    model_id: str,
    overrides: object | None,
    endpoint_spec: EndpointSpec | None = None,
    entry_binding: str | None = None,
) -> dict[str, object] | None:
    if endpoint_spec is None:
        try:
            endpoint_spec = get_endpoint_spec(endpoint)
        except ValueError:
            return None
    media_type = endpoint_spec.media_type
    if media_type == "video":
        return (
            filter_valid_overrides(
                endpoint=endpoint,
                model_id=model_id,
                overrides=overrides,
                endpoint_spec=endpoint_spec,
                entry_binding=entry_binding,
            )
            or None
        )
    if media_type == "image":
        try:
            snapshot = custom_image_snapshot(
                endpoint=endpoint,
                model_id=model_id,
                overrides=overrides,
                endpoint_spec=endpoint_spec,
                entry_binding=entry_binding,
            )
        except ValueError:
            return None
        return snapshot.override_dict() or None
    if endpoint_spec.kind == COMFYUI_KIND:
        return None
    if media_type == "text":
        return (
            text_capability_snapshot(
                model_id, overrides, endpoint=endpoint_spec.text_description(), entry_binding=entry_binding
            ).override_dict()
            or None
        )
    return dict(model_fact_overrides(overrides, media_type, model_id=model_id)) or None


async def _read_endpoint_specs(
    session: AsyncSession,
    models,
    *,
    on_unknown: Callable[[str], None] | None = None,
) -> dict[str, EndpointSpec]:
    """Resolve the spec once per distinct endpoint, shared by the whole batch of models.

    ``on_unknown`` decides what happens when resolution fails: the echo side only logs and renders that row degraded
    as legacy dirty config; the write side passes a callback that raises 422, so a row referencing a nonexistent
    endpoint is not stored.
    """
    repo = CustomEndpointRepository(session)
    specs: dict[str, EndpointSpec] = {}
    for endpoint in {model.endpoint for model in models}:
        try:
            specs[endpoint] = await resolve_endpoint_spec(endpoint, repo.get)
        except ValueError:
            if on_unknown is not None:
                on_unknown(endpoint)
            logger.warning("Cannot resolve the model endpoint; echoing it back as legacy dirty config: endpoint=%r", endpoint)
    return specs


def _model_to_response(
    m,
    endpoint_spec: EndpointSpec | None = None,
) -> ModelResponse:
    requests = endpoint_spec.requests if endpoint_spec is not None else ()
    try:
        media_type = endpoint_spec.media_type if endpoint_spec is not None else static_media_type(m.endpoint)
    except ValueError:
        media_type = None
    audio_caps = None
    system = None
    applied = None
    if media_type == "video":
        try:
            snapshot = custom_video_snapshot(
                endpoint=m.endpoint,
                model_id=m.model_id,
                overrides=m.capability_overrides,
                endpoint_spec=endpoint_spec,
                entry_binding=m.entry_binding,
            )
            audio_caps = projected_video_capabilities(snapshot)
            system = {
                k: v
                for k, v in asdict(projected_video_capabilities(snapshot, base=True)).items()
                if k not in LEGACY_AUDIO_KEYS
            }
            applied = snapshot.override_dict() or None
        except ValueError:
            logger.warning("Cannot determine video capabilities: endpoint=%r model_id=%r", m.endpoint, m.model_id)
    else:
        applied = _effective_overrides_for_response(
            m.endpoint, m.model_id, m.capability_overrides, endpoint_spec, m.entry_binding
        )
    return ModelResponse(
        audio_track=audio_caps.audio_track_for_route("i2v") if audio_caps else None,
        reference_route_audio_track=audio_caps.audio_track_for_route("r2v") if audio_caps else None,
        voice_consistency=derive_voice_consistency(
            reference_audio_mode=audio_caps.reference_audio_mode,
            generation_mode=None,
            has_audio=audio_caps.audio_track_for_route("i2v").has_audio_track,
            character_voice_binding=None,
        )
        if audio_caps
        else None,
        path_overrides=effective_path_overrides(m.path_overrides, requests) or None,
        requests=[EndpointRequestDescriptor(**asdict(r)) for r in requests],
        system_capabilities=system,
        capability_overrides=applied,
        id=m.id,
        model_id=m.model_id,
        display_name=m.display_name,
        endpoint=m.endpoint,
        is_default=m.is_default,
        is_enabled=m.is_enabled,
        resolution=m.resolution,
        multiplier=m.multiplier,
        entry_binding=m.entry_binding,
        matched_entry=(
            matched_entry_summary(m.model_id, media_type, m.entry_binding) if media_type is not None else None
        ),
        qualities=(
            list(custom_image_quality_options(m.model_id, endpoint_spec=endpoint_spec, entry_binding=m.entry_binding))
            if endpoint_spec is not None and endpoint_spec.media_type == "image"
            else []
        ),
    )


def _provider_to_response(
    provider,
    models,
    endpoint_specs: Mapping[str, EndpointSpec] | None = None,
) -> ProviderResponse:
    return ProviderResponse(
        id=provider.id,
        display_name=provider.display_name,
        discovery_format=provider.discovery_format,
        base_url=provider.base_url,
        api_key_masked=mask_secret(provider.api_key),
        models=[
            _model_to_response(
                m,
                None if endpoint_specs is None else endpoint_specs.get(m.endpoint),
            )
            for m in models
        ],
        created_at=dt_to_iso(provider.created_at),
        image_max_workers=provider.image_max_workers,
        video_max_workers=provider.video_max_workers,
        audio_max_workers=provider.audio_max_workers,
    )


async def _clear_global_provider_refs(
    session: AsyncSession, provider_id: int, model_ids: set[str] | None = None
) -> None:
    """Clear dangling references to this provider in the global settings, touching only _BACKEND_SETTING_KEYS; does not
    commit the transaction.

    When ``model_ids`` is None, clears keys pointing to any model of this provider (provider deletion); otherwise
    only clears keys pointing to those models (models removed on save).
    """
    if model_ids is not None and not model_ids:
        return
    from lib.config.service import ConfigService

    svc = ConfigService(session)
    from lib.config.repository import SystemSettingRepository

    await SystemSettingRepository(session).lock_audio_group()
    prefix = f"{make_provider_id(provider_id)}/"
    for key in _BACKEND_SETTING_KEYS:
        val = await svc.get_setting(key, "")
        if val.startswith(prefix) and (model_ids is None or val[len(prefix) :] in model_ids):
            await svc.set_setting(key, "")
            if key == TTS_KEYS[0]:
                for tts_key in TTS_KEYS[1:]:
                    await svc.set_setting(tts_key, "")


async def _rename_global_provider_refs(session: AsyncSession, provider_id: int, old_id: str, new_id: str) -> None:
    """After a model ID change, rewrite references to the old ID in the global settings to the new ID (including video
    bucket keys); does not commit the transaction.
    """
    from lib.config.service import ConfigService

    svc = ConfigService(session)
    prefix = make_provider_id(provider_id)
    old_ref, new_ref = f"{prefix}/{old_id}", f"{prefix}/{new_id}"
    for key in _GLOBAL_BUCKET_REFERENCE_KEYS:
        if await svc.get_setting(key, "") == old_ref:
            await svc.set_setting(key, new_ref)


def _mutate_all_projects(mutate: Callable[[dict], None]) -> None:
    """Apply ``mutate`` to every project's project.json; projects that fail to read or are not writable are skipped
    (non-fatal).
    """
    from lib.project.project_manager import get_project_manager

    pm = get_project_manager()
    for proj_name in pm.list_projects():
        try:
            pm.update_project(proj_name, mutate)
        except Exception:
            logger.warning("Failed to sync model references for project %s; skipped", proj_name, exc_info=True)


def _cleanup_project_refs(prefix: str, setting_keys: tuple[str, ...], model_ids: set[str] | None = None) -> None:
    """After deleting a provider or some of its models, clean dangling references in all projects' project.json.

    When ``model_ids`` is None, clears references to any model of this provider (provider deletion); otherwise only
    references to those models.
    Entries of these models in ``model_settings`` are always cleared regardless of ``setting_keys``: resolution
    overrides of a deleted model are useless, and if kept they would be taken over by a later new model with the
    same ID.
    """
    if model_ids is not None and not model_ids:
        return

    def _hits(ref: object) -> bool:
        return (
            isinstance(ref, str) and ref.startswith(prefix) and (model_ids is None or ref[len(prefix) :] in model_ids)
        )

    def _mutate(p: dict) -> None:
        for key in setting_keys:
            if _hits(p.get(key, "")):
                p.pop(key, None)
                if key == TTS_BACKEND_FIELD:
                    for tts_field in TTS_GROUP_FIELDS:
                        p.pop(tts_field, None)
        model_settings = p.get("model_settings")
        if isinstance(model_settings, dict):
            for ref in [r for r in model_settings if _hits(r)]:
                del model_settings[ref]

    _mutate_all_projects(_mutate)


def _rename_project_refs(prefix: str, old_id: str, new_id: str) -> None:
    """After a model ID change, rewrite references to the old ID in all projects to the new ID: the 10 reference keys
    and the keys of ``model_settings``.
    """
    old_ref, new_ref = f"{prefix}{old_id}", f"{prefix}{new_id}"

    def _mutate(p: dict) -> None:
        for key in PROJECT_MODEL_SETTING_KEYS:
            if p.get(key) == old_ref:
                p[key] = new_ref
        model_settings = p.get("model_settings")
        if isinstance(model_settings, dict) and old_ref in model_settings:
            model_settings[new_ref] = model_settings.pop(old_ref)

    _mutate_all_projects(_mutate)


async def cleanup_project_model_refs(provider_id: int, model_ids: set[str]) -> None:
    """After a committed model deletion, clean project references to these models (synchronous file I/O, run in the
    thread pool).
    """
    if model_ids:
        await run_sync_transaction(
            _cleanup_project_refs, f"{make_provider_id(provider_id)}/", _PROJECT_BACKEND_KEYS, model_ids
        )


async def rename_project_model_refs(provider_id: int, old_id: str, new_id: str) -> None:
    """After a committed model ID change, rewrite project references to the old ID to the new ID (synchronous file I/O,
    run in the thread pool).
    """
    if old_id != new_id:
        await run_sync_transaction(_rename_project_refs, f"{make_provider_id(provider_id)}/", old_id, new_id)


def _check_duplicate_model_ids(models: list[ModelInput], _t: Callable[..., str]) -> None:
    """Validate the model list: API model names are unique within one provider; enabled models have a valid model_id
    and endpoint.
    """
    seen: set[str] = set()
    for m in models:
        if m.is_enabled and not m.model_id.strip():
            raise HTTPException(status_code=422, detail=_t("model_id_required"))
        if m.is_enabled and not m.endpoint:
            raise HTTPException(status_code=422, detail=_t("endpoint_required"))
        if has_dot_segment(m.model_id):
            raise HTTPException(status_code=422, detail=_t("model_id_dot_segment", model=m.model_id))
        if m.model_id in seen:
            raise HTTPException(status_code=422, detail=_t("duplicate_model_id", model_id=m.model_id))
        if m.model_id:
            seen.add(m.model_id)


def _check_capability_overrides(
    overrides: dict[str, object] | None,
    endpoint: str,
    model_id: str,
    _t: Callable[..., str],
    spec: EndpointSpec | None = None,
    entry_binding: str | None = None,
    carried: Mapping[str, object] | None = None,
    pending: CatalogEntry | None = None,
    explicit: bool = True,
) -> dict[str, object] | None:
    if not overrides:
        return None
    resolved_spec = spec or get_endpoint_spec(endpoint)
    media_type = resolved_spec.media_type
    if media_type in ("video", "image"):
        try:
            if media_type == "video":
                snapshot = custom_video_snapshot(
                    endpoint=endpoint,
                    model_id=model_id,
                    endpoint_spec=resolved_spec,
                    entry_binding=entry_binding,
                    pending=pending,
                )
            else:
                snapshot = custom_image_snapshot(
                    endpoint=endpoint,
                    model_id=model_id,
                    endpoint_spec=resolved_spec,
                    entry_binding=entry_binding,
                    pending=pending,
                )
            return validate_snapshot_overrides(
                snapshot,
                overrides,
                model_id=model_id,
                endpoint=endpoint,
                carried=carried,
                explicit=explicit,
            )
        except OverrideRejected as exc:
            raise HTTPException(status_code=422, detail=_t(exc.code, **exc.params)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail=_t(
                    "capability_override_not_applicable",
                    model_id=model_id,
                    endpoint=endpoint,
                    media_type=media_type,
                    capability=str(exc),
                ),
            ) from exc
    if media_type == "text" and resolved_spec.kind != COMFYUI_KIND:
        try:
            snapshot = text_capability_snapshot(
                model_id,
                endpoint=resolved_spec.text_description(),
                entry_binding=entry_binding,
                pending=pending,
            )
            return validate_text_overrides(
                snapshot,
                overrides,
                model_id=model_id,
                endpoint=endpoint,
                carried=carried,
                explicit=explicit,
            )
        except OverrideRejected as exc:
            raise HTTPException(status_code=422, detail=_t(exc.code, **exc.params)) from exc
    if carried:
        valid = _effective_overrides_for_response(endpoint, model_id, overrides, resolved_spec, entry_binding) or {}
        overrides = {
            k: v
            for k, v in overrides.items()
            if k in valid or k not in carried or not same_override_value(k, carried[k], v)
        }
    applicable = overridable_keys(media_type)
    for key, value in overrides.items():
        if key not in applicable:
            raise HTTPException(
                status_code=422,
                detail=_t(
                    "capability_override_not_applicable",
                    model_id=model_id,
                    endpoint=endpoint,
                    media_type=media_type,
                    capability=key,
                ),
            )
        if not model_fact_value_matches(key, value):
            raise HTTPException(
                status_code=422,
                detail=_t(
                    "capability_override_invalid_value",
                    model_id=model_id,
                    capability=key,
                    expected=model_fact_type_name(key),
                ),
            )
        # Image text-to-image / image-to-image overrides replace the model-fact side; the effective capability is
        # still intersected with the channel declaration: a capability the endpoint does not implement cannot be
        # turned on by an override, so reject it here instead of letting the UI show it as on.
        if key in _IMAGE_CAPABILITY_BY_OVERRIDE_KEY and value is True:
            implemented = resolved_spec.image_capabilities or frozenset()
            if _IMAGE_CAPABILITY_BY_OVERRIDE_KEY[key] not in implemented:
                raise HTTPException(
                    status_code=422,
                    detail=_t(
                        "capability_override_image_unsupported",
                        model_id=model_id,
                        endpoint=endpoint,
                        capability=key,
                    ),
                )
    return overrides


def _check_model_capability_overrides(
    models: list[ModelInput],
    _t: Callable[..., str],
    specs: Mapping[str, EndpointSpec],
    stored: Mapping[str, CustomProviderModel] | None = None,
    pending: CatalogEntry | None = None,
    explicit: bool = True,
) -> None:
    for m in models:
        row = (stored or {}).get(m.model_id)
        carried = row.capability_overrides if row and row.endpoint != m.endpoint else None
        m.capability_overrides = _check_capability_overrides(
            m.capability_overrides,
            m.endpoint,
            m.model_id,
            _t,
            specs[m.endpoint],
            m.entry_binding,
            carried if isinstance(carried, Mapping) else None,
            pending,
            explicit,
        )


def _check_model_path_overrides(
    models: list[ModelInput],
    specs: Mapping[str, EndpointSpec],
    _t: Callable[..., str],
) -> None:
    """Write-side validation of path overrides: the request name belongs to the current endpoint, the path starts with
    ``/``, and placeholders are within what that request allows.

    ComfyUI endpoints and endpoints that declare no requests have no overridable requests; any override is rejected
    as the request name not belonging to the endpoint.
    """
    for m in models:
        requests = {r.name: r for r in specs[m.endpoint].requests}
        for name, path in (m.path_overrides or {}).items():
            request = requests.get(name)
            if request is None:
                raise HTTPException(
                    status_code=422,
                    detail=_t("path_override_unknown_request", model_id=m.model_id, request=name),
                )
            if problem := path_problem(request, path):
                raise HTTPException(
                    status_code=422,
                    detail=_t(
                        problem,
                        model_id=m.model_id,
                        path=path,
                        allowed=", ".join(f"{{{{ {p} }}}}" for p in request.placeholders),
                    ),
                )


def _drop_rebound_path_overrides(m: ModelInput, stored: CustomProviderModel | None) -> ModelInput:
    """Drop existing path overrides when the call endpoint changes (docs/adr/0101).

    A whole-table PUT sends existing overrides back as-is: for a row whose endpoint changed, entries with the same
    name and value as in the DB are the existing overrides and are dropped; entries newly filled in after the
    endpoint change are kept and handed to :func:`_check_model_path_overrides` to validate against the new endpoint.
    """
    if stored is None or stored.endpoint == m.endpoint or not m.path_overrides:
        return m
    original = stored.path_overrides or {}
    kept = {name: path for name, path in m.path_overrides.items() if original.get(name) != path}
    return m.model_copy(update={"path_overrides": kept or None})


def _check_protocol_constraints(
    models: list[ModelInput],
    discovery_format: str,
    specs: Mapping[str, EndpointSpec],
    _t: Callable[..., str],
) -> None:
    """Two write constraints specific to the ComfyUI protocol: endpoint attachment is paired both ways, and capability
    overrides are closed.

    Attachment pairing is two-way (``docs/adr/0081``): a ComfyUI endpoint's runtime only makes sense for a ComfyUI
    service, and declarative endpoints make no sense for a ComfyUI service either. A wrong attachment gives no sign
    at save time and only surfaces in the transport layer when a generation is started, so both directions are
    rejected on the write side. The check itself is in :func:`endpoint_attachment_holds`; here we only pick out
    which direction is violated.

    This check must run before :func:`_check_model_capability_overrides`: a ComfyUI endpoint's capability flags are
    all empty, so its overrides would also fail the generic validation; checking the protocol first is what yields
    the dedicated message "this protocol does not support overrides" instead of "endpoint does not support end
    frame".

    Capability overrides are closed for this protocol: a ComfyUI endpoint's capabilities are derived from node
    bindings, and override values have no counterpart in the execution layer. The matching handling on the echo side
    is to ignore existing values (see :func:`lib.custom_provider.capabilities.filter_valid_overrides`).

    Only applies to the comfyui protocol; free attachment and override editing for other protocols are unchanged.
    """
    comfyui_provider = is_comfyui_protocol(discovery_format)
    for m in models:
        spec = specs[m.endpoint]
        if not endpoint_attachment_holds(endpoint_kind=spec.kind, discovery_format=discovery_format):
            key = (
                "comfyui_provider_requires_comfyui_endpoint"
                if comfyui_provider
                else "comfyui_endpoint_requires_comfyui_provider"
            )
            raise HTTPException(status_code=422, detail=_t(key, model_id=m.model_id, endpoint=m.endpoint))
        if (
            comfyui_provider
            and m.capability_overrides
            and not (
                spec.kind == COMFYUI_KIND and m.capability_overrides.keys() <= _comfyui_override_keys(spec.media_type)
            )
        ):
            raise HTTPException(
                status_code=422,
                detail=_t("capability_overrides_not_supported_for_comfyui", model_id=m.model_id),
            )


async def _resolve_model_endpoint_specs(
    session: AsyncSession,
    models: list[ModelInput],
    _t: Callable[..., str],
) -> dict[str, EndpointSpec]:
    """Write-side resolution: if any model row references a nonexistent endpoint, return 422 and store nothing."""

    def reject(endpoint: str) -> None:
        raise HTTPException(status_code=422, detail=_t("unknown_endpoint", endpoint=endpoint))

    return await _read_endpoint_specs(session, models, on_unknown=reject)


def _check_unique_defaults(models: list[ModelInput], specs: dict[str, EndpointSpec], _t: Callable[..., str]) -> None:
    """Validate mutual exclusion of default models.

    - Non-image endpoints (text / video / audio): at most 1 is_default=True per media_type.
    - Image endpoints: image capability sets are pairwise disjoint (i.e. at most 1 default per capability).

    Media type and capability flags are both read from the already resolved spec in ``specs``: for a ``ce-``
    endpoint these two are written in the definition and cannot be inferred from the key prefix, and the built-in
    lookup always raises for it. ``specs`` is resolved fresh by :func:`_resolve_model_endpoint_specs`; rows that
    cannot be resolved were already stopped there with a 422.
    """
    text_video_defaults: dict[str, list[str]] = {}
    image_defaults: list[tuple[str, frozenset[ImageCapability]]] = []
    for m in models:
        if not m.is_default:
            continue
        spec = specs[m.endpoint]
        if spec.media_type != "image":
            text_video_defaults.setdefault(spec.media_type, []).append(m.model_id)
            continue
        image_defaults.append((m.model_id, spec.image_capabilities or frozenset()))

    duplicates: dict[str, list[str]] = {mt: ids for mt, ids in text_video_defaults.items() if len(ids) > 1}

    # image: reverse index by capability; any slot with >1 default is a conflict (O(n) instead of pairwise caps
    #        intersection in O(n^2))
    cap_to_ids: dict[ImageCapability, list[str]] = {}
    for mid, caps in image_defaults:
        for c in caps:
            cap_to_ids.setdefault(c, []).append(mid)
    conflict_ids = [mid for ids in cap_to_ids.values() if len(ids) > 1 for mid in ids]
    # An empty capability set means "this endpoint doesn't say what it can do": it cannot be told apart from any image
    # default, so it conflicts as long as there is another image default. Saving two of them looks fine at save time,
    # but picking the default model would return two rows and blow up at generation time.
    if len(image_defaults) > 1 and any(not caps for _mid, caps in image_defaults):
        conflict_ids = [mid for mid, _caps in image_defaults]
    if conflict_ids:
        duplicates["image"] = list(dict.fromkeys(conflict_ids))

    if duplicates:
        parts = [f"{mt}({', '.join(ids)})" for mt, ids in duplicates.items()]
        raise HTTPException(
            status_code=422,
            detail=_t("default_model_conflict", conflict="; ".join(parts)),
        )


async def invalidate_provider_caches(request: Request) -> None:
    """Clear the backend instance cache + refresh the worker rate-limit config."""
    from server.services.tasks.generation_context import invalidate_backend_cache

    invalidate_backend_cache()
    worker = getattr(request.app.state, "generation_worker", None)
    if worker:
        await worker.reload_limits()


CUSTOM_MODEL_SETTING_FIELDS = frozenset(
    {
        "model_id",
        "endpoint",
        "is_default",
        "is_enabled",
        "resolution",
        "capability_overrides",
        "path_overrides",
        "multiplier",
        "entry_binding",
    }
)


def _row_to_input(row: CustomProviderModel, changes: Mapping[str, object] | None = None) -> ModelInput:
    data: dict[str, object] = {
        "model_id": row.model_id,
        "display_name": row.display_name,
        "endpoint": row.endpoint,
        "is_default": row.is_default,
        "is_enabled": row.is_enabled,
        "resolution": row.resolution,
        "capability_overrides": row.capability_overrides,
        "path_overrides": row.path_overrides,
        "multiplier": row.multiplier,
        "entry_binding": row.entry_binding,
    }
    data.update(changes or {})
    return ModelInput.model_validate(data)


def _default_group_conflicts(target: ModelInput, other: ModelInput, specs: Mapping[str, EndpointSpec]) -> bool:
    """Whether two default models fall into the same default group (same rules as :func:`_check_unique_defaults`)."""
    target_spec, other_spec = specs[target.endpoint], specs[other.endpoint]
    if target_spec.media_type != other_spec.media_type:
        return False
    if target_spec.media_type != "image":
        return True
    target_caps = target_spec.image_capabilities or frozenset()
    other_caps = other_spec.image_capabilities or frozenset()
    return not target_caps or not other_caps or bool(target_caps & other_caps)


async def update_custom_model(
    session: AsyncSession,
    provider_id: int,
    model_id: str,
    changes: Mapping[str, object],
    _t: Callable[..., str],
    *,
    pending: CatalogEntry | None = None,
) -> CustomProviderModel:
    """Save the provider settings of one custom provider model without committing the transaction; returns the saved
    model row.

    ``changes`` only contains the fields to change (see :data:`CUSTOM_MODEL_SETTING_FIELDS`); validation rules are
    the same as for the whole-table save. Disabling also removes the default; setting as default also enables it and
    removes the default from other models in the same default group. When the model ID changes, references to the
    old ID in the global settings are rewritten to the new ID; project references are rewritten by the caller after
    commit with :func:`rename_project_model_refs`.

    Entry binding only validates the shape; whether it is in the catalog and has the same media type as the saved
    call endpoint is checked by the caller before commit (see ``_apply_binding`` in
    ``server/routers/provider_models.py``), because entries created in the same save are not in the catalog yet at
    this point.
    """
    repo = CustomProviderRepository(session)
    provider = await repo.get_provider(provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail=_t("provider_not_found"))
    rows = await repo.list_models(provider_id)
    row = next((r for r in rows if r.model_id == model_id), None)
    if row is None:
        raise HTTPException(status_code=404, detail=_t("provider_model_not_found", model=model_id))
    patch = dict(changes)
    if isinstance(patch.get("model_id"), str):
        patch["model_id"] = str(patch["model_id"]).strip()
    if patch.get("is_enabled") is False:
        patch["is_default"] = False
    elif patch.get("is_default") is True:
        patch["is_enabled"] = True
    try:
        target = _row_to_input(row, patch)
    except ValidationError as exc:
        # The request model has already validated values such as the multiplier; only the shape of the call endpoint
        # and entry binding can be rejected here
        raise _model_input_rejected(exc, patch.get("endpoint"), patch.get("entry_binding"), _t) from exc
    if not target.model_id:
        raise HTTPException(status_code=422, detail=_t("model_id_required"))
    if target.model_id != row.model_id and has_dot_segment(target.model_id):
        raise HTTPException(status_code=422, detail=_t("model_id_dot_segment", model=target.model_id))
    if target.model_id != row.model_id and row.display_name in ("", row.model_id):
        target = target.model_copy(update={"display_name": target.model_id})
    others = [r for r in rows if r is not row]
    if any(r.model_id == target.model_id for r in others):
        raise HTTPException(status_code=422, detail=_t("duplicate_model_id", model_id=target.model_id))

    specs = await _resolve_model_endpoint_specs(session, [target], _t)
    target = _drop_rebound_path_overrides(target, row)
    _check_protocol_constraints([target], provider.discovery_format, specs, _t)
    _check_model_capability_overrides(
        [target], _t, specs, {target.model_id: row}, pending, explicit="capability_overrides" in patch
    )
    _check_model_path_overrides([target], specs, _t)
    if target.is_default:
        default_rows = [r for r in others if r.is_default]
        default_specs = await _read_endpoint_specs(session, default_rows)
        for other in default_rows:
            other_spec = default_specs.get(other.endpoint)
            if other_spec is None:
                continue
            if _default_group_conflicts(
                target, _row_to_input(other), {target.endpoint: specs[target.endpoint], other.endpoint: other_spec}
            ):
                other.is_default = False

    old_model_id = row.model_id
    for key, value in target.to_db_dict(specs[target.endpoint]).items():
        setattr(row, key, value)
    await session.flush()
    if target.model_id != old_model_id:
        await _rename_global_provider_refs(session, provider_id, old_model_id, target.model_id)
    return row


def _model_input_rejected(
    exc: ValidationError, endpoint: object, entry_binding: object, _t: Callable[..., str]
) -> HTTPException:
    """422 for a single model whose call endpoint or entry binding shape is wrong: says which one was rejected."""
    if any(error["loc"][:1] == ("entry_binding",) for error in exc.errors()):
        return HTTPException(status_code=422, detail=_t("provider_model_binding_not_found", binding=entry_binding))
    return HTTPException(status_code=422, detail=_t("unknown_endpoint", endpoint=endpoint))


async def remove_custom_model(session: AsyncSession, provider_id: int, model_id: str, _t: Callable[..., str]) -> None:
    """Remove one model from a custom provider and clear references to it in the global settings; does not commit the
    transaction.

    Project references are cleaned by the caller after commit with :func:`cleanup_project_model_refs`.
    """
    repo = CustomProviderRepository(session)
    row = await repo.get_model_by_ids(provider_id, model_id)
    if row is None:
        raise HTTPException(status_code=404, detail=_t("provider_model_not_found", model=model_id))
    await repo.delete_model(row.id)
    await _clear_global_provider_refs(session, provider_id, {model_id})


async def _comfyui_default_endpoint(session: AsyncSession, media_type: str | None) -> str | None:
    """Default call endpoint when adding a model to a ComfyUI provider: a ComfyUI endpoint with the same media type
    first, otherwise the first ComfyUI endpoint.
    """
    specs: list[EndpointSpec] = []
    for row in await CustomEndpointRepository(session).list_all():
        try:
            spec = endpoint_spec_from_row(row)
        except ValueError:
            continue
        if spec.kind == COMFYUI_KIND:
            specs.append(spec)
    preferred = next((spec for spec in specs if spec.media_type == media_type), None)
    chosen = preferred or (specs[0] if specs else None)
    return chosen.key if chosen is not None else None


async def add_custom_model(
    session: AsyncSession,
    provider_id: int,
    model_id: str,
    *,
    endpoint: str | None,
    media_type: str | None,
    entry_binding: str | None,
    _t: Callable[..., str],
) -> CustomProviderModel:
    """Add one model to a custom provider without committing the transaction; returns the new model row.

    When no call endpoint is given it is inferred per docs/adr/0105: if there is an entry binding or the name
    matches an entry, choose within the entry's media type (for dual-media models, the entry is picked by
    ``media_type``); otherwise, if ``media_type`` is given choose within that media type, else infer it from the
    name as well. ComfyUI providers take an imported ComfyUI endpoint.
    If this media type has no default model yet, the new model becomes the default. Validation rules are the same as
    for the whole-table save.
    """
    from lib.custom_provider.discovery import match_discovered_model

    repo = CustomProviderRepository(session)
    provider = await repo.get_provider(provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail=_t("provider_not_found"))
    model_id = model_id.strip()
    if not model_id:
        raise HTTPException(status_code=422, detail=_t("builtin_model_id_required"))
    if has_dot_segment(model_id):
        raise HTTPException(status_code=422, detail=_t("model_id_dot_segment", model=model_id))
    rows = await repo.list_models(provider_id)
    if any(r.model_id == model_id for r in rows):
        raise HTTPException(status_code=422, detail=_t("builtin_model_duplicate", model=model_id))

    bound = find_bound_entry(entry_binding, media_type) if entry_binding and media_type else None
    if endpoint is None:
        if is_comfyui_protocol(provider.discovery_format):
            endpoint = await _comfyui_default_endpoint(session, bound.media_type if bound else media_type)
            if endpoint is None:
                raise HTTPException(status_code=422, detail=_t("comfyui_model_endpoint_missing"))
        elif bound is not None:
            endpoint = infer_endpoint(model_id, provider.discovery_format, bound.media_type)
        else:
            entry, by_name = match_discovered_model(model_id, provider.discovery_format, media_type)
            endpoint = (
                infer_endpoint(model_id, provider.discovery_format, media_type)
                if entry is None and media_type is not None
                else by_name
            )
    try:
        target = ModelInput(
            model_id=model_id, display_name=model_id, endpoint=endpoint, is_enabled=True, entry_binding=entry_binding
        )
    except ValidationError as exc:
        raise _model_input_rejected(exc, endpoint, entry_binding, _t) from exc

    specs = await _resolve_model_endpoint_specs(session, [target], _t)
    _check_protocol_constraints([target], provider.discovery_format, specs, _t)
    # The bound entry must be in the catalog and have the same media type as the call endpoint; a mismatched binding
    # is ignored for both reads and billing
    if entry_binding and find_bound_entry(entry_binding, specs[target.endpoint].media_type) is None:
        raise HTTPException(status_code=422, detail=_t("provider_model_binding_not_found", binding=entry_binding))
    default_rows = [r for r in rows if r.is_default]
    default_specs = await _read_endpoint_specs(session, default_rows)
    taken = any(
        other.endpoint in default_specs
        and _default_group_conflicts(
            target,
            _row_to_input(other),
            {target.endpoint: specs[target.endpoint], other.endpoint: default_specs[other.endpoint]},
        )
        for other in default_rows
    )
    if not taken:
        target = target.model_copy(update={"is_default": True})
    row = CustomProviderModel(provider_id=provider_id, **target.to_db_dict(specs[target.endpoint]))
    session.add(row)
    await session.flush()
    return row


@dataclass(frozen=True)
class CustomModelSettings:
    """Settings on the Sheet unique to custom provider models: call endpoint, request address and default resolution,
    plus "parameters this provider supports".
    """

    endpoint: str
    resolution: str | None
    path_overrides: dict[str, str] | None
    requests: list[EndpointRequestDescriptor]
    capabilities: CapabilityView | None


async def custom_model_settings(session: AsyncSession, row: CustomProviderModel) -> CustomModelSettings:
    """Read the Sheet settings of one custom provider model; when the call endpoint cannot be resolved, request
    addresses and the parameter view are empty.
    """
    specs = await _read_endpoint_specs(session, [row])
    spec = specs.get(row.endpoint)
    if spec is None:
        return CustomModelSettings(row.endpoint, row.resolution, None, [], None)
    return CustomModelSettings(
        endpoint=row.endpoint,
        resolution=row.resolution,
        path_overrides=effective_path_overrides(row.path_overrides, spec.requests) or None,
        requests=[EndpointRequestDescriptor(**asdict(r)) for r in spec.requests],
        capabilities=custom_capability_view(
            model_id=row.model_id,
            endpoint=row.endpoint,
            spec=spec,
            raw_overrides=row.capability_overrides,
            applied_overrides=None
            if spec.media_type in ("video", "text")
            else _effective_overrides_for_response(
                row.endpoint, row.model_id, row.capability_overrides, spec, row.entry_binding
            ),
            entry_binding=row.entry_binding,
        ),
    )


@router.get("")
async def list_providers(
    session: AsyncSession = Depends(get_async_session),
):
    """列出所有自定义供应商（含模型列表）。"""
    repo = CustomProviderRepository(session)
    pairs = await repo.list_providers_with_models()
    endpoint_specs = await _read_endpoint_specs(session, [model for _, models in pairs for model in models])
    return {
        "providers": [
            _provider_to_response(
                p,
                models,
                endpoint_specs,
            )
            for p, models in pairs
        ]
    }


# /endpoints must be registered before /{provider_id}, otherwise FastAPI treats the string "endpoints" as a
# provider_id.
@router.get("/endpoints", response_model=EndpointCatalogResponse)
async def list_endpoint_catalog(
    session: AsyncSession = Depends(get_async_session),
) -> EndpointCatalogResponse:
    """暴露两个命名空间的 endpoint 作为前端单一真相源：渲染下拉、显示路径与分组都派生自此返回值。

    内置取自 ENDPOINT_REGISTRY，自定义由 custom_endpoint 表的定义现构造——不做启动时全量装载，
    定义原地改完、目录下次拉取即是新的。单行定义构造不出 spec（只可能来自手工改库）时跳过并
    告警，而不是让整份目录失败：一条坏定义不该把端点下拉整个打空。
    """
    specs = list(ENDPOINT_REGISTRY.values())
    for row in await CustomEndpointRepository(session).list_all():
        try:
            specs.append(endpoint_spec_from_row(row))
        except (KeyError, TypeError, ValueError):
            logger.warning("Cannot build a spec from the custom endpoint definition; skipped: id=%s", row.id, exc_info=True)
    return EndpointCatalogResponse(
        endpoints=[EndpointDescriptor(**endpoint_spec_to_dict(spec)) for spec in specs],
    )


@router.get("/endpoints/{endpoint_key}/definition")
async def get_endpoint_definition(endpoint_key: str, _t: Translator) -> dict[str, Any]:
    """取内置声明式端点的定义 JSON，供「复制为我的」原样 POST 成 ce-<id> 副本。

    Python 实现的内置端点没有定义可取，与未知键一并回 404。返回体是定义原样（零封套），
    与导入导出的文件格式同一份东西。
    """
    spec = ENDPOINT_REGISTRY.get(endpoint_key)
    if spec is None or spec.definition is None:
        raise HTTPException(status_code=404, detail=_t("endpoint_definition_not_found", endpoint=endpoint_key))
    return dict(spec.definition)


@router.post("", status_code=201)
async def create_provider(
    body: CreateProviderRequest,
    request: Request,
    _t: Translator,
    session: AsyncSession = Depends(get_async_session),
):
    """创建自定义供应商，可同时创建模型列表。"""
    specs: dict[str, EndpointSpec] = {}
    if body.models:
        _check_duplicate_model_ids(body.models, _t)
        specs = await _resolve_model_endpoint_specs(session, body.models, _t)
        _check_unique_defaults(body.models, specs, _t)
        _check_protocol_constraints(body.models, body.discovery_format, specs, _t)
        _check_model_capability_overrides(body.models, _t, specs)
        _check_model_path_overrides(body.models, specs, _t)
    repo = CustomProviderRepository(session)
    model_dicts = [m.to_db_dict(specs[m.endpoint]) for m in body.models] if body.models else None
    provider = await repo.create_provider(
        display_name=body.display_name,
        discovery_format=body.discovery_format,
        base_url=body.base_url,
        api_key=body.api_key,
        models=model_dicts,
        image_max_workers=body.image_max_workers,
        video_max_workers=body.video_max_workers,
        audio_max_workers=body.audio_max_workers,
    )
    await session.commit()
    await invalidate_provider_caches(request)
    await session.refresh(provider)
    models = await repo.list_models(provider.id)
    return _provider_to_response(
        provider,
        models,
        await _read_endpoint_specs(session, models),
    )


@router.get("/{provider_id}")
async def get_provider(
    provider_id: int,
    _t: Translator,
    session: AsyncSession = Depends(get_async_session),
):
    """获取单个自定义供应商详情。"""
    repo = CustomProviderRepository(session)
    provider = await repo.get_provider(provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail=_t("provider_not_found"))
    models = await repo.list_models(provider_id)
    return _provider_to_response(
        provider,
        models,
        await _read_endpoint_specs(session, models),
    )


@router.patch("/{provider_id}")
async def update_provider(
    provider_id: int,
    body: UpdateProviderRequest,
    request: Request,
    _t: Translator,
    session: AsyncSession = Depends(get_async_session),
):
    """更新自定义供应商配置。"""
    repo = CustomProviderRepository(session)
    kwargs = {}
    if body.display_name is not None:
        kwargs["display_name"] = body.display_name
    if body.base_url is not None:
        kwargs["base_url"] = body.base_url
    if body.api_key is not None:
        kwargs["api_key"] = body.api_key

    if not kwargs:
        raise HTTPException(status_code=400, detail=_t("at_least_one_field_required"))

    provider = await repo.update_provider(provider_id, **kwargs)
    if provider is None:
        raise HTTPException(status_code=404, detail=_t("provider_not_found"))

    await session.commit()
    await invalidate_provider_caches(request)
    await session.refresh(provider)
    models = await repo.list_models(provider_id)
    return _provider_to_response(
        provider,
        models,
        await _read_endpoint_specs(session, models),
    )


@router.put("/{provider_id}")
async def full_update_provider(
    provider_id: int,
    body: FullUpdateProviderRequest,
    request: Request,
    _t: Translator,
    session: AsyncSession = Depends(get_async_session),
):
    """原子更新供应商元数据与模型列表（单一事务），并清理全局默认中指向被删模型的引用。

    ``models`` 不传时只更新元数据与并发上限，模型原样不动。
    """
    repo = CustomProviderRepository(session)
    # The protocol is fixed at creation and cannot change later, so read this row from the DB rather than the request
    # body. The row is fetched before the write: the protocol constraint must be checked before the override
    # validation so that comfyui rows get the dedicated message "this protocol does not support overrides" instead of
    # being rejected first by the generic "endpoint does not support end frame".
    provider = await repo.get_provider(provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail=_t("provider_not_found"))
    stored_models = {m.model_id: m for m in await repo.list_models(provider_id)}
    models: list[ModelInput] | None = None
    removed_model_ids: set[str] = set()
    specs: dict[str, EndpointSpec] = {}
    if body.models is not None:
        _check_duplicate_model_ids(body.models, _t)
        specs = await _resolve_model_endpoint_specs(session, body.models, _t)
        _check_unique_defaults(body.models, specs, _t)
        models = [_drop_rebound_path_overrides(m, stored_models.get(m.model_id)) for m in body.models]
        _check_protocol_constraints(models, provider.discovery_format, specs, _t)
        _check_model_capability_overrides(models, _t, specs, stored_models)
        _check_model_path_overrides(models, specs, _t)
    kwargs: dict = {
        "display_name": body.display_name,
        "base_url": body.base_url,
        # PUT is the authoritative source for the concurrency limit: always written (including clearing with None), no
        # "update only if non-empty"
        "image_max_workers": body.image_max_workers,
        "video_max_workers": body.video_max_workers,
        "audio_max_workers": body.audio_max_workers,
    }
    if body.api_key is not None:
        kwargs["api_key"] = body.api_key
    provider = await repo.update_provider(provider_id, **kwargs)
    if provider is None:
        raise HTTPException(status_code=404, detail=_t("provider_not_found"))
    if models is not None:
        await repo.replace_models(provider_id, [m.to_db_dict(specs[m.endpoint]) for m in models])
        removed_model_ids = stored_models.keys() - {m.model_id for m in models}
        await _clear_global_provider_refs(session, provider_id, removed_model_ids)
    await session.commit()
    await invalidate_provider_caches(request)
    await cleanup_project_model_refs(provider_id, removed_model_ids)
    await session.refresh(provider)
    saved_models = await repo.list_models(provider_id)
    return _provider_to_response(
        provider,
        saved_models,
        await _read_endpoint_specs(session, saved_models),
    )


@router.delete("/{provider_id}", status_code=204)
async def delete_provider(
    provider_id: int,
    request: Request,
    _t: Translator,
    session: AsyncSession = Depends(get_async_session),
):
    """删除自定义供应商（级联删除模型，清理悬空默认配置）。"""
    repo = CustomProviderRepository(session)
    provider = await repo.get_provider(provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail=_t("provider_not_found"))
    prefix = f"{make_provider_id(provider_id)}/"
    await repo.delete_provider(provider_id)
    await _clear_global_provider_refs(session, provider_id)
    await session.commit()
    await invalidate_provider_caches(request)
    # Clean project-level config referencing this provider (synchronous file I/O, run in the thread pool to avoid
    # blocking the event loop)
    await run_sync_transaction(_cleanup_project_refs, prefix, _PROJECT_BACKEND_KEYS)


@router.post("/discover")
async def discover_models_endpoint(
    body: ConnectivityCheckRequest,
    _t: Translator,
):
    """模型发现：根据 discovery_format + base_url + api_key 查询可用模型。"""
    return await _run_discover(body.discovery_format, body.base_url, body.api_key, _t)


@router.post("/discover-anthropic", response_model=DiscoverResponse)
async def discover_anthropic_models_endpoint(
    body: DiscoverAnthropicRequest,
    _t: Translator,
    session: AsyncSession = Depends(get_async_session),
):
    """Anthropic 协议模型发现：Agent 配置专用。

    凭据缺失时 fallback 到 active credential（AgentCredentialRepository）。
    """
    body_key = (body.api_key or "").strip()
    needs_key = not body_key
    needs_url = body.base_url is None

    cred = None
    if needs_key or needs_url:
        from lib.db.repositories.agent_credential_repo import AgentCredentialRepository

        cred = await AgentCredentialRepository(session).get_active()

    api_key = body_key if not needs_key else (cred.api_key if cred else "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail=_t("anthropic_discovery_no_key"))

    base_url = body.base_url if not needs_url else (_credential_discovery_base(cred) if cred else None)
    if base_url:
        from lib.config.url_utils import InvalidAnthropicBaseUrlError, validate_anthropic_base_url

        try:
            base_url = validate_anthropic_base_url(base_url)
        except InvalidAnthropicBaseUrlError as exc:
            # Fixed message, input not echoed: the address may contain an api_key the user filled in by mistake
            raise HTTPException(status_code=422, detail=_t("agent_base_url_invalid")) from exc

    return await _run_discover("anthropic", base_url, api_key, _t)


@router.post("/{provider_id}/discover")
async def discover_models_by_id(
    provider_id: int,
    _t: Translator,
    session: AsyncSession = Depends(get_async_session),
):
    """使用已存储凭证发现指定供应商的可用模型。"""
    return await discover_custom_provider_models(session, provider_id, _t)


async def discover_custom_provider_models(
    session: AsyncSession, provider_id: int, _t: Callable[..., str]
) -> DiscoverResponse:
    """Fetch a custom provider's models with the stored credential; each model carries its matching entry and default
    call endpoint.
    """
    provider = await CustomProviderRepository(session).get_provider(provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail=_t("provider_not_found"))
    return await _run_discover(provider.discovery_format, provider.base_url, provider.api_key, _t)


@router.post("/test")
async def check_connectivity(
    body: ConnectivityCheckRequest,
    _t: Translator,
):
    """连通性检查：验证 discovery_format + base_url + api_key 是否可达。免费探针，不证明任何模型可生成。"""
    return await _run_connectivity_check(body.discovery_format, body.base_url, body.api_key, _t)


@router.post("/{provider_id}/test")
async def check_connectivity_by_id(
    provider_id: int, _t: Translator, session: AsyncSession = Depends(get_async_session)
):
    """用已存储凭证对指定供应商做连通性检查。"""
    repo = CustomProviderRepository(session)
    provider = await repo.get_provider(provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail=_t("provider_not_found"))
    return await _run_connectivity_check(provider.discovery_format, provider.base_url, provider.api_key, _t)


def _credential_discovery_base(cred: Any) -> str | None:
    """Root address used for model discovery with the active credential.

    When a preset credential has not overridden base_url (the stored value still equals the preset's
    ``messages_url``), the model list is fetched from the preset catalog's ``discovery_url`` (DeepSeek's list is not
    under the messages root); custom or overridden credentials use the stored value.
    Same rule as the frontend credential form's "a pre-filled value is not an override".
    """
    from lib.agent.agent_provider_catalog import get_preset

    preset = get_preset(cred.preset_id) if cred.preset_id else None
    if preset is not None and cred.base_url == preset.messages_url:
        return preset.discovery_url or preset.messages_url
    return cred.base_url


async def _run_discover(
    discovery_format: str,
    base_url: str | None,
    api_key: str,
    _t: Callable[..., str],
    *,
    discover_models_fn: Callable[..., Awaitable[list[dict]]] | None = None,
) -> DiscoverResponse:
    """Shared model discovery logic (shared by the plaintext-credential and stored-credential entry points)."""
    from lib.config.url_utils import InvalidAnthropicBaseUrlError
    from lib.custom_provider.discovery import UnsupportedDiscoveryFormatError, discover_models

    if is_comfyui_protocol(discovery_format):
        # A structured "not applicable" instead of a 422: this is not a failed discovery, the protocol simply has no
        # such step.
        return DiscoverResponse(not_applicable=True, reason=_t("discovery_not_applicable_comfyui"))
    try:
        discover = discover_models_fn or discover_models
        models = await discover(
            discovery_format=discovery_format,
            base_url=base_url or None,
            api_key=api_key,
        )
        return DiscoverResponse(models=[m for m in models if not has_dot_segment(str(m.get("model_id", "")))])
    except UnsupportedDiscoveryFormatError as exc:
        raise BadRequestError("invalid_discovery_format", discovery_format=discovery_format) from exc
    except InvalidAnthropicBaseUrlError as exc:
        # An address rejected by the entry validation is not an upstream failure: 422 like /discover-anthropic, and
        # the message does not echo the input.
        raise HTTPException(status_code=422, detail=_t("agent_base_url_invalid")) from exc
    except Exception as exc:
        err_msg = str(exc)
        if len(err_msg) > 200:
            err_msg = err_msg[:200] + "..."
        logger.warning("Model discovery failed: %s", err_msg)
        raise HTTPException(status_code=502, detail=_t("discovery_failed", err_msg=err_msg)) from exc


async def _run_connectivity_check(
    discovery_format: str,
    base_url: str,
    api_key: str,
    _t: Callable[..., str],
    *,
    openai_probe: Callable[[str, str, Callable[..., str]], ConnectivityCheckResponse] | None = None,
    google_probe: Callable[[str, str, Callable[..., str]], ConnectivityCheckResponse] | None = None,
) -> ConnectivityCheckResponse:
    """Shared connectivity check logic: shared by the plaintext-credential and stored-credential entry points."""
    try:
        if discovery_format == "openai":
            result = await asyncio.wait_for(
                asyncio.to_thread(openai_probe or _check_openai, base_url, api_key, _t),
                timeout=_CONNECTIVITY_CHECK_TIMEOUT,
            )
        elif discovery_format == "google":
            result = await asyncio.wait_for(
                asyncio.to_thread(google_probe or _check_google, base_url, api_key, _t),
                timeout=_CONNECTIVITY_CHECK_TIMEOUT,
            )
        elif discovery_format == "elevenlabs":
            result = await asyncio.wait_for(_check_elevenlabs(base_url, api_key, _t), timeout=_CONNECTIVITY_CHECK_TIMEOUT)
        elif is_comfyui_protocol(discovery_format):
            # Not run via to_thread: the ComfyUI probe calls httpx directly and is already a coroutine; the other two
            # are synchronous SDK calls.
            result = await asyncio.wait_for(
                _check_comfyui(base_url, api_key, _t),
                timeout=_CONNECTIVITY_CHECK_TIMEOUT,
            )
        else:
            return ConnectivityCheckResponse(
                success=False,
                message=_t("connectivity_check_unsupported_format", discovery_format=discovery_format),
            )
        return result
    except TimeoutError:
        return ConnectivityCheckResponse(
            success=False,
            message=_t("connectivity_check_timeout"),
        )
    except Exception as exc:
        err_msg = str(exc)
        if len(err_msg) > 200:
            err_msg = err_msg[:200] + "..."
        logger.warning("Connectivity check failed [%s]: %s", discovery_format, err_msg)
        return ConnectivityCheckResponse(
            success=False,
            message=_t("connectivity_check_failed", err_msg=err_msg),
        )


def _check_openai(
    base_url: str,
    api_key: str,
    _t: Callable[..., str],
    *,
    client_factory: Callable[..., Any] | None = None,
) -> ConnectivityCheckResponse:
    """Verify an OpenAI-compatible API via models.list()."""
    from openai import OpenAI

    from lib.config.url_utils import ensure_openai_base_url

    client = (client_factory or OpenAI)(api_key=api_key, base_url=ensure_openai_base_url(base_url))
    models = client.models.list()
    count = sum(1 for _ in models)
    return ConnectivityCheckResponse(
        success=True,
        message=_t("connectivity_check_ok"),
        model_count=count,
    )


def _check_google(
    base_url: str,
    api_key: str,
    _t: Callable[..., str],
    *,
    client_factory: Callable[..., Any] | None = None,
) -> ConnectivityCheckResponse:
    """Verify the Google genai API via models.list()."""
    from google import genai

    from lib.config.url_utils import ensure_google_base_url

    effective_url = ensure_google_base_url(base_url)
    http_options: genai.types.HttpOptionsDict | None = {"base_url": effective_url} if effective_url else None
    client = (client_factory or genai.Client)(api_key=api_key, http_options=http_options)
    pager = client.models.list()
    count = sum(1 for _ in pager)
    return ConnectivityCheckResponse(
        success=True,
        message=_t("connectivity_check_ok"),
        model_count=count,
    )


def _comfyui_probe_headers(api_key: str) -> dict[str, str]:
    """Request headers for the ComfyUI probe: ``api_key`` is sent as a bare Bearer token; if empty, no credential is
    sent at all.

    The ``auth`` section of the endpoint definition is not rendered here (``docs/adr/0081``): it is an
    endpoint-level credential template that the provider-level probe cannot access and should not guess on behalf of
    one endpoint. Deployments that use custom request headers for reverse-proxy auth may therefore fail the probe,
    which the frontend labels "the connection test is authoritative".
    """
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


async def _check_elevenlabs(
    base_url: str,
    api_key: str,
    _t: Callable[..., str],
) -> ConnectivityCheckResponse:
    """YouReel: ElevenLabs takes the ``xi-api-key`` header (not a Bearer token). A restricted key may lack the Models
    permission, so the voice list is tried next; either answering proves the key. A refusal echoes ElevenLabs' own
    reason (detail.status / detail.message), which names a missing permission."""
    from lib.backends.audio_backends.elevenlabs import elevenlabs_base_url, elevenlabs_error_text

    host = elevenlabs_base_url(base_url)
    headers = {"xi-api-key": api_key}
    reason = ""
    async with artifact_http_client(timeout=_CONNECTIVITY_CHECK_TIMEOUT) as client:
        for path, params in (("/v1/models", None), ("/v2/voices", {"page_size": 1})):
            resp = await client.get(f"{host}{path}", headers=headers, params=params)
            if resp.is_success:
                return ConnectivityCheckResponse(success=True, message=_t("connectivity_check_ok"))
            reason = f"{resp.status_code} {path}: {elevenlabs_error_text(resp)}"
            if resp.status_code not in (401, 403):
                break
    return ConnectivityCheckResponse(success=False, message=_t("connectivity_check_failed", err_msg=reason))


async def _check_comfyui(
    base_url: str,
    api_key: str,
    _t: Callable[..., str],
) -> ConnectivityCheckResponse:
    """Verify ComfyUI is reachable via ``GET {base_url}/system_stats`` and echo ``comfyui_version``.

    ``model_count`` is not filled: ComfyUI has no enumerable model list, and 0 would be read as "no models at all".

    The outbound destination is validated by ``artifact_http_client``, the same gate as this protocol's submit /
    poll / artifact download: link-local and cloud metadata addresses are always rejected, loopback and private
    networks are allowed (self-hosted ComfyUI legitimately runs there). A rejection is echoed through the failure
    exit of ``_run_connectivity_check``, in the same form as an unreachable upstream.
    """
    url = base_url.strip().rstrip("/") + _COMFYUI_SYSTEM_STATS_PATH
    async with artifact_http_client(timeout=_CONNECTIVITY_CHECK_TIMEOUT) as client:
        resp = await client.get(url, headers=_comfyui_probe_headers(api_key))
    raise_for_status_redacted(resp)
    payload = resp.json()
    system = payload.get("system") if isinstance(payload, dict) else None
    version = system.get("comfyui_version") if isinstance(system, dict) else None
    # A missing version still counts as reachable: old versions and some proxies do not return this field, and failing
    # on it would lock out working deployments.
    message = (
        _t("connectivity_check_comfyui_ok", version=str(version))
        if version
        else _t("connectivity_check_comfyui_ok_unknown_version")
    )
    return ConnectivityCheckResponse(success=True, message=message)
