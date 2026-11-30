"""Agnes shared utility module.

Reused by image_backends / video_backends / text_backends / config / connection tests. Agnes provides OpenAI-style
endpoints through the apihub gateway, with a single `/v1` base and single-key Bearer auth:
- AGNES_BASE_URL — default base (including `/v1`)
- resolve_agnes_api_key — Bearer API Key resolution (raises if missing, no env fallback)
- agnes_base_url — normalized to {host}/v1, tolerating the user entering a host or one with a `/v1` suffix
- agnes_host — normalized to {host} (without `/v1`), for building non-OpenAI-style endpoints mounted at the gateway root
- agnes_headers — Bearer auth headers
"""

from __future__ import annotations

# Default base (including /v1); users can override base_url in config to point to a self-hosted relay.
AGNES_BASE_URL = "https://apihub.agnes-ai.com/v1"

# The single known path suffix, stripped when normalizing the host to tolerate users entering a full base.
_V1_SUFFIX = "/v1"


def resolve_agnes_api_key(api_key: str | None = None) -> str:
    if api_key is None or not api_key.strip():
        raise ValueError("Enter the Agnes API Key on the settings page")
    return api_key.strip()


def agnes_host(configured: str | None = None) -> str:
    """Extract the host part from the configured base_url (stripping the `/v1` suffix), falling back to the default host.

    Not all gateway endpoints are under `/v1` -- the final video query `/agnesapi` is mounted directly at the host root
    and needs this base without the version segment.
    """
    # Strip before checking for empty: a whitespace-only string ("   ") is truthy and bypasses `or`, so the fallback must come after strip,
    # otherwise base becomes an empty string and derives invalid relative URLs like "/v1".
    base = ((configured or "").strip() or AGNES_BASE_URL).rstrip("/")
    if base.endswith(_V1_SUFFIX):
        return base[: -len(_V1_SUFFIX)]
    return base


def agnes_base_url(configured: str | None = None) -> str:
    """OpenAI-compatible base: {host}/v1."""
    return f"{agnes_host(configured)}{_V1_SUFFIX}"


def agnes_headers(api_key: str) -> dict[str, str]:
    """Bearer auth headers.

    Reuses resolve_agnes_api_key validation: empty / whitespace-only raises locally, avoiding building
    ``Authorization: Bearer `` and only getting an upstream 401 at request time for a missing key.
    """
    api_key = resolve_agnes_api_key(api_key)
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
