"""URL normalization utility functions."""

from __future__ import annotations

import re
from urllib.parse import urlparse

import httpx

# Official OpenAI endpoint: both the baseline for is_official_openai_base_url and the default that the upper-layer
# client factory must explicitly fill in when base_url is empty — AsyncOpenAI falls back to reading the OPENAI_BASE_URL
# environment variable for an empty base_url, and passing the official value explicitly cuts that fallback. Single
# source, do not scatter the literal.
OFFICIAL_OPENAI_HOSTNAME = "api.openai.com"
OFFICIAL_OPENAI_BASE_URL = f"https://{OFFICIAL_OPENAI_HOSTNAME}/v1"

# The Claude CLI's bundled SDK always appends this segment after base_url; probing, preview and runtime share the same constant.
# It is also the only suffix form when users copy the whole Messages endpoint from provider docs, and the only one that can be stripped unambiguously.
ANTHROPIC_MESSAGES_PATH = "/v1/messages"

# Official Anthropic endpoint: the anthropic SDK falls back to reading the ANTHROPIC_BASE_URL environment variable for an empty base_url;
# fill it in explicitly when base_url is empty to cut that fallback (same as OFFICIAL_OPENAI_BASE_URL).
OFFICIAL_ANTHROPIC_BASE_URL = "https://api.anthropic.com"


def is_official_openai_base_url(base_url: str | None) -> bool:
    """Whether an OpenAI-compatible base_url points at the official api.openai.com.

    On the official endpoint max_tokens is deprecated and rejected by reasoning models (o series / gpt-5 etc.), and
    max_completion_tokens should be used instead; third-party compatible endpoints (vLLM, various relays) vary in support
    for the new parameter, so conservatively keep max_tokens.

    base_url only comes from the DB config (the single source); when empty (None/blank string) it is judged official.

    Known limitation: base_urls pointing at relays/proxies are always judged non-official; if a relay forwards max_tokens
    as is to an official reasoning model it will still be rejected (an explicit 400 with a self-describing error message).
    """
    effective = (base_url or "").strip()
    if not effective:
        return True
    # hostname lowercases and drops the port itself; without a scheme hostname is None → conservatively judged non-official
    return urlparse(effective).hostname == OFFICIAL_OPENAI_HOSTNAME


def ensure_openai_base_url(url: str | None) -> str | None:
    """Automatically append the /v1 path suffix for OpenAI-compatible APIs.

    Users may enter only ``https://api.example.com``, but the OpenAI SDK expects ``https://api.example.com/v1``. This
    function appends it automatically when the version path is missing.
    """
    if not url:
        return url
    stripped = url.strip().rstrip("/")
    if not re.search(r"/v\d+$", stripped):
        stripped += "/v1"
    return stripped


def normalize_base_url(url: str | None) -> str | None:
    """Make sure base_url ends with /.

    The Google genai SDK's http_options.base_url requires a trailing /, otherwise request path joining fails. The preset
    Gemini backend uses this function.
    """
    if not url:
        return None
    url = url.strip()
    if not url:
        return None
    if not url.endswith("/"):
        url += "/"
    return url


def ensure_google_base_url(url: str | None) -> str | None:
    """Normalize the base_url for the Google genai SDK.

    The Google genai SDK automatically appends ``api_version`` (default ``v1beta``) after base_url. If the user mistakenly
    enters ``https://example.com/v1beta``, the SDK builds ``https://example.com/v1beta/v1beta/models`` and the request fails.

    This function strips a trailing version path (e.g. ``/v1beta``, ``/v1``) and ensures a trailing ``/``.
    """
    if not url:
        return None
    url = url.strip()
    if not url:
        return None
    url = url.rstrip("/")
    # Strip a trailing version path (/v1, /v1beta, /v1alpha etc.)
    # Use [a-zA-Z] instead of \w: the overlap of \d+\w* triggers a CodeQL polynomial regex warning
    url = re.sub(r"/v\d+[a-zA-Z]*$", "", url)
    if not url.endswith("/"):
        url += "/"
    return url


#: 路径覆盖 ``strip_version`` 规则剥去的末尾版本段（``/v1``、``/v2beta``、``/v1.5``）。只认 ASCII 数字，与前端
#: ``RequestAddresses`` 的 ``VERSION_SUFFIX`` 同口径：JS 的 ``\d`` 只匹配 ASCII，Python 默认还匹配全角数字。
_VERSION_SUFFIX = re.compile(r"/v\d+(?:\.\d+)?[a-zA-Z]*$", re.ASCII)


def strip_base_url_version(base_url: str) -> str:
    """按 ``strip_version`` 规则剥去 base_url 末尾的版本段；调用方先补协议、去尾斜杠。"""
    return _VERSION_SUFFIX.sub("", base_url)


class InvalidAnthropicBaseUrlError(ValueError):
    """The Agent credential base_url contains unsupported parts (query / fragment / userinfo) or is not an absolute http(s) address."""


def normalize_anthropic_base_url(raw: str) -> str:
    """Normalize the user's Anthropic base_url into the "stored value is the call value" form.

    Does only three things: trim whitespace; strip trailing slashes; strip the segment when it ends exactly with
    ``/v1/messages`` (the only unambiguous form of a user copying the full endpoint from docs).

    Does not strip ``/vN``, does not strip a lone ``/messages``, and neither recognizes nor appends ``/anthropic``-style
    subpaths: the Claude CLI's bundled SDK joins base_url and ``/v1/messages`` by string concatenation, and any guessing
    would make "test connection passed" and "404 at runtime" diverge.
    """
    stripped = raw.strip().rstrip("/")
    if stripped.endswith(ANTHROPIC_MESSAGES_PATH):
        # Strip trailing slashes once more after stripping the endpoint: the stored value of ``https://x//v1/messages`` must be ``https://x``.
        stripped = stripped[: -len(ANTHROPIC_MESSAGES_PATH)].rstrip("/")
    return stripped


def validate_anthropic_base_url(raw: str) -> str:
    """Normalize and validate the Agent credential base_url, returning the canonical value shared by storage / calls.

    Raises:
        InvalidAnthropicBaseUrlError: contains query / fragment / userinfo, or lacks scheme / host.
            The message is fixed text without echoing the input, to avoid writing credentials in the address into logs and responses.


    Raises:
    """
    normalized = normalize_anthropic_base_url(raw)
    if not normalized:
        raise InvalidAnthropicBaseUrlError("base_url is empty")
    # Block by character instead of checking whether urlparse's query / fragment is non-empty: ``https://x/a?`` with an empty query
    # likewise makes the CLI build ``https://x/a?/v1/messages``; identical to the frontend's blocking rule.
    if "?" in normalized or "#" in normalized:
        raise InvalidAnthropicBaseUrlError("base_url must not carry query or fragment")
    parsed = urlparse(normalized)
    try:
        has_userinfo = bool(parsed.username or parsed.password)
        host = parsed.hostname
        _ = parsed.port
        httpx.URL(normalized)
    except (ValueError, httpx.InvalidURL) as exc:
        raise InvalidAnthropicBaseUrlError("base_url is not a parsable URL") from exc
    if has_userinfo:
        raise InvalidAnthropicBaseUrlError("base_url must not carry userinfo")
    if parsed.scheme not in ("http", "https") or not host:
        raise InvalidAnthropicBaseUrlError("base_url must be an absolute http(s) URL")
    return normalized


def anthropic_endpoint_url(base_url: str, path_suffix: str) -> str:
    """Append ``path_suffix`` (e.g. ``/v1/messages``) to the end of ``base_url``.

    Joined by string concatenation like the Claude CLI's bundled SDK: ``base_url`` has passed
    :func:`validate_anthropic_base_url` (no query / fragment, no trailing slash), and only verbatim concatenation makes
    probing, model discovery and runtime request the same string; decoding via ``httpx.URL`` and writing the path back
    would turn escaped separators like ``%2F`` into real separators.
    """
    return base_url.rstrip("/") + path_suffix
