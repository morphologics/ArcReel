"""
Ark (Volcano Engine Ark) shared utility module

Reused by text_backends / image_backends / video_backends / providers.

Contains:
- ARK_BASE_URL — Volcano Engine Ark API base URL
- resolve_ark_api_key — API Key resolution (raises if missing, no longer uses env fallback)
- ark_base_url — normalizes user input (strip + remove trailing slash), falling back to ARK_BASE_URL
- create_ark_client — Ark client factory
"""

from __future__ import annotations

import httpx

from lib.backends.transport_layer import TransportLayer, layer_sync_client

ARK_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"


def resolve_ark_api_key(api_key: str | None = None) -> str:
    if api_key is None or not api_key.strip():
        raise ValueError("Enter the Ark API Key on the settings page")
    return api_key.strip()


def ark_base_url(configured: str | None = None) -> str:
    """Normalize the user-entered base_url: strip + remove trailing slash, falling back to ARK_BASE_URL.

    Unlike dashscope/minimax/agnes, it does not derive the host by known suffixes and rebuild -- ark backends pass in
    non-standard variant paths (such as /api/plan/v3 used by ark-agent-plan), and rebuilding by suffix would break such
    paths, so only conservative whitespace/trailing-slash normalization is done without rewriting the path structure.
    """
    # Strip before checking for empty: a whitespace-only string ("   ") is truthy and bypasses `or`, so the fallback must come after strip.
    base = (configured or "").strip()
    return base.rstrip("/") if base else ARK_BASE_URL


def create_ark_client(
    *, api_key: str | None = None, base_url: str | None = None, transport_layer: TransportLayer | None = None
):
    """Create an Ark client; base_url defaults to ARK_BASE_URL (i.e. /api/v3), normalized via ark_base_url.

    The SDK is a synchronous client; ``transport_layer`` is layered on top of the synchronous httpx client.
    """
    from volcenginesdkarkruntime import Ark

    base = ark_base_url(base_url)
    key = resolve_ark_api_key(api_key)
    if transport_layer is None:
        return Ark(base_url=base, api_key=key)
    return Ark(
        base_url=base, api_key=key, http_client=layer_sync_client(httpx.Client(follow_redirects=True), transport_layer)
    )
