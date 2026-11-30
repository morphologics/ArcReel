"""Custom provider model discovery (picks the SDK by discovery_format; returns endpoint)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping

from google import genai
from openai import OpenAI

from arcreel_catalog_core import MEDIA_TYPES, CatalogEntry
from lib.backends.artifact_download_guard import artifact_http_client
from lib.backends.http_status_errors import raise_for_status_redacted
from lib.catalog import query as catalog
from lib.config.anthropic_probe import anthropic_auth_headers
from lib.config.url_utils import anthropic_endpoint_url, validate_anthropic_base_url
from lib.custom_provider.endpoints import endpoint_to_media_type, infer_endpoint, infer_media_type
from lib.custom_provider.model_facts import matched_entry_summary

logger = logging.getLogger(__name__)

_DISCOVERY_TIMEOUT_SECONDS = 15.0


class UnsupportedDiscoveryFormatError(ValueError):
    """discovery_format value is not in the supported set; distinct from credential/network ValueErrors during SDK calls."""


async def discover_models(
    *,
    discovery_format: str,
    base_url: str | None,
    api_key: str,
) -> list[dict]:
    """Query the provider's available model list, each item marked with an endpoint.

    Returns:
        list of dict: model_id, display_name, endpoint, is_default, is_enabled


    Returns:
        list of dict: model_id, display_name, endpoint, is_default, is_enabled
    """
    if discovery_format == "openai":
        return await _discover_openai(base_url, api_key)
    if discovery_format == "google":
        return await _discover_google(base_url, api_key)
    if discovery_format == "anthropic":
        return await _discover_anthropic(base_url, api_key)
    if discovery_format == "elevenlabs":
        return await _discover_elevenlabs(base_url, api_key)
    raise UnsupportedDiscoveryFormatError(
        f"Unsupported discovery_format: {discovery_format!r}; supported: 'openai', 'google', 'anthropic'"
    )


async def _discover_openai(base_url: str | None, api_key: str) -> list[dict]:
    def _sync():
        from lib.config.url_utils import ensure_openai_base_url

        client = OpenAI(api_key=api_key, base_url=ensure_openai_base_url(base_url))
        raw_models = client.models.list()
        models = sorted(raw_models, key=lambda m: m.id)
        return _build_result_list([m.id for m in models], "openai")

    return await asyncio.to_thread(_sync)


async def _discover_elevenlabs(base_url: str | None, api_key: str) -> list[dict]:
    """YouReel: the account's text-to-speech models (``GET /v1/models``, ``can_do_text_to_speech``)."""
    import httpx

    from lib.backends.audio_backends.elevenlabs import KNOWN_TTS_MODELS, elevenlabs_base_url

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(f"{elevenlabs_base_url(base_url)}/v1/models", headers={"xi-api-key": api_key})
    if resp.status_code in (401, 403):
        # a restricted key without the Models permission: offer the current models instead
        return _build_result_list(list(KNOWN_TTS_MODELS), "elevenlabs")
    resp.raise_for_status()
    rows = resp.json()
    model_ids = sorted(
        str(row["model_id"])
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict) and row.get("model_id") and row.get("can_do_text_to_speech")
    )
    return _build_result_list(model_ids, "elevenlabs")


async def _discover_google(base_url: str | None, api_key: str) -> list[dict]:
    def _sync():
        from lib.config.url_utils import ensure_google_base_url

        kwargs: dict = {"api_key": api_key}
        effective_url = ensure_google_base_url(base_url) if base_url else None
        if effective_url:
            kwargs["http_options"] = {"base_url": effective_url}
        client = genai.Client(**kwargs)
        raw_models = client.models.list()

        model_ids: list[str] = []
        output_limits: dict[str, int] = {}
        for m in raw_models:
            if not m.name:
                continue
            model_id: str = m.name
            if model_id.startswith("models/"):
                model_id = model_id[len("models/") :]
            model_ids.append(model_id)
            limit = getattr(m, "output_token_limit", None)
            if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
                output_limits[model_id] = limit

        model_ids.sort()
        return _build_result_list(model_ids, "google", output_limits=output_limits)

    return await asyncio.to_thread(_sync)


async def _discover_anthropic(base_url: str | None, api_key: str) -> list[dict]:
    """Discover available models via Anthropic protocol GET {base_url}/v1/models.

    base_url is the same value as the Agent call address, sub-paths not stripped: when a gateway mounts the Claude protocol under
    a sub-path like /anthropic, the model list is under the same sub-path.

    The outbound destination is checked via ``artifact_http_client``, the same gate as artifact download: link-local and cloud
    metadata addresses are always rejected, loopback and private networks allowed (self-hosted gateways legitimately run there).
    Hostname resolution for this check is outside the client's I/O timeout budget; when resolution fails a request may wait up to
    ``DNS_RESOLVE_TIMEOUT_SECONDS`` more.

    Returned dicts have the same shape as the OpenAI/Google paths, but the endpoint field is an empty string
    (anthropic does not take part in ENDPOINT_REGISTRY dispatch; the frontend only reads model_id).

    Raises:
        InvalidAnthropicBaseUrlError: base_url contains query / fragment / userinfo or is not an absolute http(s) address.
        ArtifactDestinationRejectedError: the target scheme or resolved address is outside the allowed range.





    Raises:
    """
    normalized = validate_anthropic_base_url(base_url or "https://api.anthropic.com")
    url = anthropic_endpoint_url(normalized, "/v1/models")
    async with artifact_http_client(timeout=_DISCOVERY_TIMEOUT_SECONDS) as client:
        resp = await client.get(url, headers=anthropic_auth_headers(api_key))
        if resp.status_code == 401:
            # Some gateways (Volcengine Ark) only accept Authorization: Bearer and always 401 on x-api-key
            resp = await client.get(url, headers=anthropic_auth_headers(api_key, bearer=True))
    raise_for_status_redacted(resp)
    data = resp.json()
    entries = sorted(
        (m for m in data.get("data", []) if m.get("id")),
        key=lambda m: m["id"],
    )
    return [
        {
            "model_id": m["id"],
            "display_name": m.get("display_name") or m["id"],
            "endpoint": "",
            "is_default": False,
            "is_enabled": True,
        }
        for m in entries
    ]


def match_discovered_model(
    model_id: str, discovery_format: str, media_type: str | None = None
) -> tuple[CatalogEntry | None, str]:
    """Entry and default call endpoint for a fetched model ID (docs/adr/0105).

    There is no call endpoint yet, so first match the entry without restricting media type; when an amphibious model doesn't
    match that way, match by ``media_type``, or when not given, by the media type inferred from the name. For a matched entry, pick
    an endpoint within the entry's media type; for no match, infer both media type and endpoint from the name.
    """
    entry = catalog.find_entry(model_id) or catalog.find_entry(
        model_id, media_type=media_type or infer_media_type(model_id, discovery_format)
    )
    if entry is None:
        return None, infer_endpoint(model_id, discovery_format)
    return entry, infer_endpoint(model_id, discovery_format, entry.media_type)


def _build_result_list(
    model_ids: list[str], discovery_format: str, *, output_limits: Mapping[str, int] | None = None
) -> list[dict]:
    """Each model carries its matching entry summary and default call endpoint; the first item of each media type is the default.

    ``output_limits`` are the model max output lengths given by the protocol, only for text models; None when not given.
    ``endpoint_by_media_type`` are the default endpoints per media type when switched to an entry of another media type, so the
    fetch-models dialog can switch endpoint after the user picks a "matching model".
    """
    seen_media: set[str] = set()
    result: list[dict] = []
    for model_id in model_ids:
        entry, endpoint = match_discovered_model(model_id, discovery_format)
        media = endpoint_to_media_type(endpoint)
        is_default = media not in seen_media
        seen_media.add(media)
        result.append(
            {
                "model_id": model_id,
                "display_name": model_id,
                "endpoint": endpoint,
                "media_type": media,
                "is_default": is_default,
                "is_enabled": True,
                "max_output_tokens": (output_limits or {}).get(model_id) if media == "text" else None,
                "matched_entry": matched_entry_summary(model_id, media) if entry is not None else None,
                "recognized": entry is not None,
                "endpoint_by_media_type": {m: infer_endpoint(model_id, discovery_format, m) for m in MEDIA_TYPES},
            }
        )
    return result
