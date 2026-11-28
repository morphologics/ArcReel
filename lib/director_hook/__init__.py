"""Director mode: a generation whose model, endpoint and key come with the request instead of this studio's model setup.

A caller (YouReel Director) queues a generation with ``director_call``: the model id at the provider, the provider's
base URL, a declarative endpoint definition, the model's limits, and a key ticket. The task is queued under provider
``director``; when the worker builds the backend it fetches the key for this one call from the caller (``key_url`` +
``key_ticket``) and runs the definition through the usual declarative engine. Nothing is read from, or written to,
this studio's providers, model rows, endpoints or catalogue; the studio's own models are untouched.

Turned off with ``DIRECTOR_CALLS=0`` in the environment.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import httpx

from arcreel_market_core.endpoint_definition import definition_media_type, validate_definition

DIRECTOR_PROVIDER = "director"
CALL_VERSION = 1
KEY_TIMEOUT_SECONDS = 15.0


class DirectorCallError(ValueError):
    """A ``director_call`` that can't be used (malformed, wrong media, invalid definition, key not available)."""


def director_calls_enabled() -> bool:
    return os.environ.get("DIRECTOR_CALLS", "1").strip().lower() not in ("0", "false", "no", "off")


def _https_url(value: object, name: str) -> str:
    text = str(value or "").strip()
    parts = urlsplit(text)
    if parts.scheme != "https" or not parts.hostname:
        raise DirectorCallError(f"director_call.{name} must be an https URL")
    return text


@dataclass(frozen=True)
class DirectorCall:
    """A checked ``director_call``."""

    media: str
    model_id: str
    base_url: str
    endpoint: dict[str, Any]
    key_url: str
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


def parse_call(raw: object, *, media: str) -> DirectorCall:
    """Check a ``director_call`` (at enqueue and again in the worker). Raises DirectorCallError."""
    if not director_calls_enabled():
        raise DirectorCallError("director calls are turned off in this studio (DIRECTOR_CALLS=0)")
    if not isinstance(raw, dict):
        raise DirectorCallError("director_call must be an object")
    if raw.get("version") != CALL_VERSION:
        raise DirectorCallError(f"director_call.version must be {CALL_VERSION}")
    if raw.get("media") != media:
        raise DirectorCallError(f"director_call.media must be {media!r} here")
    model_id = str(raw.get("model_id") or "").strip()
    if not model_id or len(model_id) > 200:
        raise DirectorCallError("director_call.model_id is required (at most 200 characters)")
    endpoint = raw.get("endpoint")
    if not isinstance(endpoint, dict):
        raise DirectorCallError("director_call.endpoint must be an endpoint definition (object)")
    diagnostics = validate_definition(endpoint)
    if diagnostics.errors:
        first = diagnostics.errors[0]
        raise DirectorCallError(f"director_call.endpoint is not a valid definition: {getattr(first, 'code', first)}")
    if definition_media_type(endpoint) != media:
        raise DirectorCallError(f"director_call.endpoint is not an {media} endpoint")
    ticket = str(raw.get("key_ticket") or "").strip()
    if not ticket or len(ticket) > 600:
        raise DirectorCallError("director_call.key_ticket is required")
    caps = raw.get("capabilities") or {}
    params = raw.get("params") or {}
    if not isinstance(caps, dict) or not isinstance(params, dict):
        raise DirectorCallError("director_call.capabilities and .params must be objects")
    return DirectorCall(media=media, model_id=model_id, base_url=_https_url(raw.get("base_url"), "base_url"),
                        endpoint=endpoint, key_url=_https_url(raw.get("key_url"), "key_url"), key_ticket=ticket,
                        capabilities=caps, params=params, raw=raw)


async def fetch_key(call: DirectorCall, *, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """The provider key for this call, from the caller (never stored here). Raises DirectorCallError."""
    try:
        async with httpx.AsyncClient(transport=transport, timeout=KEY_TIMEOUT_SECONDS, trust_env=False) as http:
            r = await http.post(call.key_url, json={"ticket": call.key_ticket})
    except httpx.HTTPError as exc:
        raise DirectorCallError(f"the key could not be fetched from {urlsplit(call.key_url).hostname}: "
                                f"{type(exc).__name__}") from exc
    if r.status_code != 200:
        detail = ""
        try:
            detail = str(r.json().get("detail") or "")
        except ValueError:
            pass
        raise DirectorCallError(f"the key was refused (HTTP {r.status_code}){': ' + detail if detail else ''}")
    values = (r.json() or {}).get("values") or {}
    key = str(values.get("api_key") or "").strip()
    if not key:
        raise DirectorCallError("no API key came back for this call")
    return key


def build_image_backend(call: DirectorCall, api_key: str):
    """A CustomImageBackend for the call: the definition through the declarative engine, with a capability snapshot
    built from the call's limits (the call's model facts; nothing is read from this studio's catalogue)."""
    from lib.capabilities.kernel import resolve
    from lib.custom_provider.endpoint_resolution import _SPEC_BY_KIND, _dispatch
    from lib.custom_provider.endpoints import ProviderConnectionSnapshot
    from lib.custom_provider.path_overrides import NO_PATH_OVERRIDES

    spec = _dispatch(_SPEC_BY_KIND, call.endpoint)(DIRECTOR_PROVIDER, call.endpoint)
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
    snapshot = resolve(
        spec.image_description(),
        facts=facts,
        model_id=call.model_id,
        provider_id=DIRECTOR_PROVIDER,
        default_resolution=str(call.params.get("resolution") or "") or None,
    )
    connection = ProviderConnectionSnapshot(None, DIRECTOR_PROVIDER, call.base_url, api_key)
    backend = spec.build_backend(connection, call.model_id, NO_PATH_OVERRIDES)
    return backend.with_snapshot(snapshot)
