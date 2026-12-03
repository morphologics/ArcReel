"""YouReel calls: a generation whose model, endpoint and key come with the request instead of this studio's model setup.

A caller (YouReel Studio) queues a generation with ``youreel_call``: the model id at the provider, a declarative
endpoint definition, the model's limits, a base URL and a call ticket. The base URL is the caller's relay, and the
ticket goes where a provider key would (the definition's ``{{ api_key }}``): the relay checks it, adds the real key
and forwards the request to the provider, so this studio never holds a provider key. The task is queued under
provider ``youreel`` and runs through the usual declarative engine. Nothing is read from, or written to, this
studio's providers, model rows, endpoints or catalogue; the studio's own models are untouched.

Turned off with ``YOUREEL_CALLS=0`` in the environment.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlsplit

from arcreel_market_core.endpoint_definition import definition_media_type, validate_definition

logger = logging.getLogger(__name__)

YOUREEL_PROVIDER = "youreel"
CALL_VERSION = 1


class YoureelCallError(ValueError):
    """A ``youreel_call`` that can't be used (malformed, wrong media, invalid definition)."""


def youreel_calls_enabled() -> bool:
    return os.environ.get("YOUREEL_CALLS", "1").strip().lower() not in ("0", "false", "no", "off")


def _https_url(value: object, name: str) -> str:
    text = str(value or "").strip()
    parts = urlsplit(text)
    if parts.scheme != "https" or not parts.hostname:
        raise YoureelCallError(f"youreel_call.{name} must be an https URL")
    return text


@dataclass(frozen=True)
class YoureelCall:
    """A checked ``youreel_call``."""

    media: str
    model_id: str
    base_url: str
    endpoint: dict[str, Any]
    key_ticket: str
    capabilities: dict[str, Any] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def max_reference_images(self) -> int:
        value = self.capabilities.get("max_reference_images")
        if value is None:
            value = (self.endpoint.get("capabilities") or {}).get("max_reference_images")
        return int(value or 0)


def parse_call(raw: object, *, media: str) -> YoureelCall:
    """Check a ``youreel_call`` (at enqueue and again in the worker). Raises YoureelCallError."""
    if not youreel_calls_enabled():
        raise YoureelCallError("YouReel calls are turned off in this studio (YOUREEL_CALLS=0)")
    if not isinstance(raw, dict):
        raise YoureelCallError("youreel_call must be an object")
    if raw.get("version") != CALL_VERSION:
        raise YoureelCallError(f"youreel_call.version must be {CALL_VERSION}")
    if raw.get("media") != media:
        raise YoureelCallError(f"youreel_call.media must be {media!r} here")
    model_id = str(raw.get("model_id") or "").strip()
    if not model_id or len(model_id) > 200:
        raise YoureelCallError("youreel_call.model_id is required (at most 200 characters)")
    endpoint = raw.get("endpoint")
    if not isinstance(endpoint, dict):
        raise YoureelCallError("youreel_call.endpoint must be an endpoint definition (object)")
    diagnostics = validate_definition(endpoint)
    if diagnostics.errors:
        first = diagnostics.errors[0]
        raise YoureelCallError(f"youreel_call.endpoint is not a valid definition: {getattr(first, 'code', first)}")
    if definition_media_type(endpoint) != media:
        raise YoureelCallError(f"youreel_call.endpoint is not an {media} endpoint")
    ticket = str(raw.get("key_ticket") or "").strip()
    if not ticket or len(ticket) > 600:
        raise YoureelCallError("youreel_call.key_ticket is required")
    caps = raw.get("capabilities") or {}
    params = raw.get("params") or {}
    if not isinstance(caps, dict) or not isinstance(params, dict):
        raise YoureelCallError("youreel_call.capabilities and .params must be objects")
    return YoureelCall(media=media, model_id=model_id, base_url=_https_url(raw.get("base_url"), "base_url"),
                        endpoint=endpoint, key_ticket=ticket, capabilities=caps, params=params, raw=raw)


# The call's capability flags and the endpoint inputs (slots) each one opens.
_IMAGE_FLAGS = {"text_to_image": "text_to_image", "image_to_image": "image_to_image"}
_VIDEO_FLAGS = {"text_to_video": "text_to_video", "first_frame": "first_frame", "last_frame": "last_frame"}


def _call_endpoint(call: YoureelCall, endpoint, flags: dict[str, str], wanted: dict[str, bool]):
    """The definition's endpoint description with the call's capabilities as the authority (owner 2026-11-30: Director's
    model tables decide what a model can do; the definition only shapes the request). The inputs the call names are
    opened and the ones it turns off are closed; the definition's limits no longer cap the call's numbers. A call that
    claims an input the definition has no field for is logged (the provider would get no such field)."""
    slots = set(endpoint.slots)
    for key, slot in flags.items():
        if wanted.get(key):
            if slot not in slots:
                logger.warning("YouReel call %s: %s claimed but the endpoint definition has no %s input",
                               call.model_id, key, slot)
            slots.add(slot)
        else:
            slots.discard(slot)
    if call.max_reference_images > 0:
        if "reference_images" not in slots and endpoint.media == "video":
            logger.warning("YouReel call %s: reference pictures claimed but the endpoint definition takes none",
                           call.model_id)
        slots.add("reference_images")
    elif endpoint.media == "video":
        slots.discard("reference_images")
    return replace(endpoint, slots=frozenset(slots), limits={})


def build_image_backend(call: YoureelCall):
    """A CustomImageBackend for the call: the definition through the declarative engine (the ticket in the key's
    place, the relay as the base URL), with a capability snapshot from the call's own capabilities and limits (nothing
    is read from this studio's models or catalogue, and the call's values are not trimmed to the definition's)."""
    from lib.capabilities.kernel import resolve
    from lib.custom_provider.endpoint_resolution import _SPEC_BY_KIND, _dispatch
    from lib.custom_provider.endpoints import ProviderConnectionSnapshot
    from lib.custom_provider.path_overrides import NO_PATH_OVERRIDES

    spec = _dispatch(_SPEC_BY_KIND, call.endpoint)(YOUREEL_PROVIDER, call.endpoint)
    facts: dict[str, Any] = {
        "text_to_image": bool(call.capabilities.get("text_to_image", True)),
        "image_to_image": bool(call.capabilities.get("image_to_image", call.max_reference_images > 0)),
        "max_reference_images": call.max_reference_images,
    }
    qualities = call.capabilities.get("qualities")
    if isinstance(qualities, list) and qualities:
        facts["qualities"] = tuple(str(q) for q in qualities)
    sizes = [str(wh) for wh in (call.params.get("sizes") or [])]
    if sizes:
        facts["sizes"] = tuple(sizes)
    endpoint = _call_endpoint(call, spec.image_description(), _IMAGE_FLAGS, facts)
    # the call's reference count, not the definition's default
    endpoint = replace(endpoint, defaults={**endpoint.defaults, "max_reference_images": call.max_reference_images or None})
    snapshot = resolve(
        endpoint,
        facts=facts,
        model_id=call.model_id,
        provider_id=YOUREEL_PROVIDER,
        default_resolution=str(call.params.get("resolution") or "") or None,
    )
    connection = ProviderConnectionSnapshot(None, backend_provider_id(call), call.base_url, call.key_ticket)
    backend = spec.build_backend(connection, call.model_id, NO_PATH_OVERRIDES)
    return backend.with_snapshot(snapshot)


def build_video_backend(call: YoureelCall):
    """A CustomVideoBackend for the call: the definition through the declarative engine (the ticket in the key's
    place, the relay as the base URL), with a capability snapshot from the call's own capabilities (first_frame,
    last_frame, text_to_video, max_reference_images, ...) and ``params.durations``: the call is the authority, the
    definition only shapes the request (nothing is read from this studio's models or catalogue)."""
    from lib.backends.video_capabilities import UNRECORDED_VIDEO_FACTS, resolve_video_model
    from lib.capabilities.override_schema import OVERRIDE_KEYS
    from lib.custom_provider.backends import CustomVideoBackend
    from lib.custom_provider.duration_presets import infer_supported_durations
    from lib.custom_provider.endpoint_resolution import _SPEC_BY_KIND, _dispatch
    from lib.custom_provider.endpoints import ProviderConnectionSnapshot
    from lib.custom_provider.path_overrides import NO_PATH_OVERRIDES

    spec = _dispatch(_SPEC_BY_KIND, call.endpoint)(YOUREEL_PROVIDER, call.endpoint)
    connection = ProviderConnectionSnapshot(None, backend_provider_id(call), call.base_url, call.key_ticket)
    backend = spec.build_backend(connection, call.model_id, NO_PATH_OVERRIDES)
    if not isinstance(backend, CustomVideoBackend):
        raise YoureelCallError("youreel_call.endpoint does not build a video backend")
    endpoint = spec.video_description(call.model_id, None)
    # an unset flag keeps what the definition says
    wanted = {key: bool(call.capabilities.get(key, slot in endpoint.slots)) for key, slot in _VIDEO_FLAGS.items()}
    endpoint = _call_endpoint(call, endpoint, _VIDEO_FLAGS, wanted)
    # the call's values go in as overrides: every input it names is now open, so none is refused for the definition
    overrides = {k: v for k, v in call.capabilities.items() if k in OVERRIDE_KEYS["video"]}
    overrides.update(wanted)
    overrides["max_reference_images"] = call.max_reference_images
    # the call's clip lengths; without any, the usual guess from the model id (as for a custom model with no entry)
    overrides["durations"] = list(allowed_durations(call) or infer_supported_durations(call.model_id))
    snapshot = resolve_video_model(
        endpoint,
        UNRECORDED_VIDEO_FACTS,
        overrides,
        model_id=call.model_id,
        provider_id=YOUREEL_PROVIDER,
        default_resolution=str(call.params.get("resolution") or "") or None,
    )
    # a model that takes only its own sizes (Wan 832x480, Seedance Mini 864x496, ...): the call's params.sizes, as
    # for pictures; the engine sends the allowed size whose shape matches the request
    sizes = call_sizes(call)
    if sizes and hasattr(backend._delegate, "fixed_sizes"):
        backend._delegate.fixed_sizes = sizes
    # no endpoint guard: a YouReel video call is never resumed after a restart (no checkpoint), it fails cleanly instead
    return backend.with_snapshot(snapshot)


def call_sizes(call: YoureelCall) -> tuple[tuple[int, int], ...]:
    """The sizes the call's model accepts (``params.sizes``: ["WxH", ...]), in order; empty = any size."""
    from lib.capabilities.override_schema import sizes_value

    return sizes_value(call.params.get("sizes") or []) or ()


def backend_provider_id(call: YoureelCall) -> str:
    """The provider name an engine call's backend carries: ``youreel:<provider>`` (e.g. ``youreel:runware``) when the
    call names its provider, so a failure message can say "Runware/<model>" (lib.i18n.display_names); else
    ``youreel``. Usage records and dispatch keep the plain ``youreel`` (the task's provider id)."""
    provider = str(call.raw.get("provider") or "").strip().lower()
    return f"{YOUREEL_PROVIDER}:{provider}" if re.fullmatch(r"[a-z0-9_-]{1,40}", provider) else YOUREEL_PROVIDER


def allowed_durations(call: YoureelCall) -> tuple[int, ...]:
    """The clip lengths (seconds) the call allows (``params.durations``), positive integers in order; empty = no list."""
    raw = call.params.get("durations") or []
    if not isinstance(raw, (list, tuple)):
        return ()
    values: set[int] = set()
    for item in raw:
        try:
            value = int(float(item))
        except (TypeError, ValueError):
            continue
        if value > 0:
            values.add(value)
    return tuple(sorted(values))
