"""Alibaba Bailian DashScope (Model Studio) shared utility module.

Reused by image_backends / video_backends / text_backends factory / custom_provider / config. Contains:
- DASHSCOPE_BASE_URL — Bailian host part (without path suffix), Beijing region as the starting point
- resolve_dashscope_api_key — API Key resolution (raises if missing, no env fallback)
- dashscope_text_base_url / dashscope_native_base_url — two bases derived from the host
  (text uses /compatible-mode/v1, native image/video uses /api/v1), tolerating with/without suffix
- dashscope_headers — Bearer auth headers; async video additionally carries X-DashScope-Async: enable
- async video task tools — status checks / failure reason / task_id / video_url / billed duration extraction
- extract_image_url — URL extraction from synchronous image responses (multimodal choices)
- safe_body_for_log — allowlisted log view (keeps base64 images or long prompts out of logs)
"""

from __future__ import annotations

import logging
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from lib.backends.data_uri import image_to_data_uri as _image_to_data_uri
from lib.db.repositories.usage_repo import MAX_BILLED_DURATION_SECONDS

logger = logging.getLogger(__name__)

# Host part (scheme://host), without the /api/v1 or /compatible-mode/v1 suffix; both bases are derived from it.
DASHSCOPE_BASE_URL = "https://dashscope.aliyuncs.com"


DASHSCOPE_STATUS_PENDING = "PENDING"
DASHSCOPE_STATUS_RUNNING = "RUNNING"
DASHSCOPE_STATUS_SUCCEEDED = "SUCCEEDED"
DASHSCOPE_STATUS_FAILED = "FAILED"
DASHSCOPE_STATUS_CANCELED = "CANCELED"
# After a task_id passes its 24h validity, queries return UNKNOWN (the resume path uses this to detect expiry)
DASHSCOPE_STATUS_UNKNOWN = "UNKNOWN"

_TERMINAL_STATES = frozenset(
    {
        DASHSCOPE_STATUS_SUCCEEDED,
        DASHSCOPE_STATUS_FAILED,
        DASHSCOPE_STATUS_CANCELED,
        DASHSCOPE_STATUS_UNKNOWN,
    }
)
_FAILURE_STATES = frozenset({DASHSCOPE_STATUS_FAILED, DASHSCOPE_STATUS_CANCELED})

_IMAGE_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

DASHSCOPE_POLL_INTERVAL_SECONDS = 15.0

# Known path suffixes, stripped when deriving the host to tolerate users entering a full base (including region switching).
_KNOWN_SUFFIXES = ("/compatible-mode/v1", "/api/v1")


def resolve_dashscope_api_key(api_key: str | None = None) -> str:
    if api_key is None or not api_key.strip():
        raise ValueError("Enter the DashScope API Key on the settings page")
    return api_key.strip()


def _dashscope_host(configured: str | None) -> str:
    """Extract the host part from the configured base_url (stripping known path suffixes), falling back to the Beijing host."""
    # Strip before checking for empty: a whitespace-only string ("   ") is truthy and bypasses `or`, so the fallback must come after strip,
    # otherwise base becomes an empty string and derives invalid relative URLs like "/api/v1".
    base = ((configured or "").strip() or DASHSCOPE_BASE_URL).rstrip("/")
    for suffix in _KNOWN_SUFFIXES:
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def dashscope_text_base_url(configured: str | None = None) -> str:
    """Text (OpenAI-compatible mode) base: {host}/compatible-mode/v1."""
    return f"{_dashscope_host(configured)}/compatible-mode/v1"


def dashscope_native_base_url(configured: str | None = None) -> str:
    """Native (image/video) base: {host}/api/v1."""
    return f"{_dashscope_host(configured)}/api/v1"


def dashscope_headers(api_key: str, *, async_mode: bool = False) -> dict[str, str]:
    """Bearer auth headers; video/async image must carry X-DashScope-Async: enable, synchronous image does not."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if async_mode:
        headers["X-DashScope-Async"] = "enable"
    return headers


def image_to_data_uri(image_path: Path) -> str:
    """Local image → base64 data URI (Bailian media/image accepts a URL or data URI)."""
    return _image_to_data_uri(image_path, _IMAGE_MIME_TYPES)


def _as_dict(value: object) -> dict:
    """Normalize any value to a dict: non-dicts (including None / list / str and other abnormal upstream structures) all return an empty dict.

    The DashScope docs guarantee output/usage are objects, but relays or error responses may return truthy non-dicts;
    this helper is a uniform fallback to avoid AttributeError from calling .get on them.
    """
    return value if isinstance(value, dict) else {}


def _task_status(payload: dict) -> str | None:
    return _as_dict(payload.get("output")).get("task_status")


def is_dashscope_succeeded(payload: dict) -> bool:
    return _task_status(payload) == DASHSCOPE_STATUS_SUCCEEDED


def is_dashscope_terminal(payload: dict) -> bool:
    """SUCCEEDED / FAILED / CANCELED / UNKNOWN are all terminal states; polling stops."""
    return _task_status(payload) in _TERMINAL_STATES


def is_dashscope_expired(payload: dict) -> bool:
    """An expired task_id (24h) returns UNKNOWN on query; the resume path raises ResumeExpiredError based on it."""
    return _task_status(payload) == DASHSCOPE_STATUS_UNKNOWN


def dashscope_failure_reason(payload: dict) -> str | None:
    """FAILED/CANCELED return the error description; UNKNOWN is not a failure (handled separately as expired).

    Also covers top-level error responses from the submit phase (``{code, message, request_id}`` without output).
    """
    output = _as_dict(payload.get("output"))
    status = output.get("task_status")
    if status in _FAILURE_STATES:
        code = output.get("code") or "unknown"
        message = output.get("message") or ""
        return f"DashScope task failed status={status} code={code}: {message}".strip()
    if status is None and payload.get("code"):
        return f"DashScope submit failed code={payload.get('code')}: {payload.get('message', '')}".strip()
    return None


def extract_task_id(submit_payload: dict) -> str:
    """Extract output.task_id from the submit response."""
    task_id = _as_dict(submit_payload.get("output")).get("task_id")
    if not task_id:
        reason = dashscope_failure_reason(submit_payload)
        raise RuntimeError(reason or f"DashScope submit response is missing task_id: {submit_payload}")
    return task_id


def extract_video_url(payload: dict) -> str:
    """Extract output.video_url from a SUCCEEDED poll response."""
    url = _as_dict(payload.get("output")).get("video_url")
    if not url:
        raise RuntimeError(f"DashScope task completed but video_url is missing: {payload}")
    return url


def extract_billing_duration(payload: dict) -> int | None:
    """Take the real billed duration from usage.duration (wan2.7-r2v includes the input video duration).

    Tolerates int / float / numeric strings; rounds half-up (4.5→5) rather than truncating or banker's rounding, to avoid
    under-billing seconds. Non-positive values (0 / negative / unparseable) and values beyond a reasonable cap (24h, to
    prevent huge values overflowing the DB Integer column) all return None; the caller falls back to the requested
    duration rather than billing 0 seconds.
    """
    raw = _as_dict(payload.get("usage")).get("duration")
    if raw is None:
        return None
    try:
        decimal_value = Decimal(str(raw))
        # The cap is checked on the raw value before rounding: 86400.4 already exceeds 24h and must not be accepted by half-up landing back within the cap
        # (NaN in a comparison raises InvalidOperation and returns None via the same path as a parse failure)
        if not 0 < decimal_value <= MAX_BILLED_DURATION_SECONDS:
            return None
        value = int(decimal_value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return value if value > 0 else None


def extract_image_url(payload: dict) -> str:
    """Extract the first URL from a synchronous image response's output.choices[0].message.content[*].image."""
    choices = _as_dict(payload.get("output")).get("choices")
    if not isinstance(choices, list) or not choices:
        reason = dashscope_failure_reason(payload)
        raise RuntimeError(reason or f"DashScope image response is missing choices: {payload}")
    # Abnormal upstream structures (choices[0]/message not a dict) are normalized to empty dicts to avoid AttributeError from .get
    content = _as_dict(_as_dict(choices[0]).get("message")).get("content")
    # Check for list explicitly: when content is a truthy non-list (e.g. int / bool / dict) `or []` can't catch it,
    # and iterating directly would raise TypeError; the isinstance guard routes everything to the RuntimeError below.
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and (url := item.get("image")):
                return url
    raise RuntimeError(f"DashScope image response content has no image field: {payload}")


def extract_audio_url(payload: dict) -> str:
    """Extract the audio file URL (wav, valid 24h) from a synchronous speech synthesis response's output.audio.url."""
    url = _as_dict(_as_dict(payload.get("output")).get("audio")).get("url")
    if not url:
        reason = dashscope_failure_reason(payload)
        raise RuntimeError(reason or f"DashScope speech synthesis response is missing audio.url: {payload}")
    return url


# Allowlist of scalar fields allowed into logs; everything else (including base64 images / media urls) stays out of logs.
_SAFE_LOG_KEYS: frozenset[str] = frozenset(
    {"model", "size", "resolution", "ratio", "duration", "n", "watermark", "prompt_extend", "seed"}
)


def safe_body_for_log(body: dict) -> dict:
    """Produce a safe log view: allowlisted scalars + truncated prompt + media/messages only counted.

    The body contains input.messages (image) or input.media (video) with embedded base64/URLs; these are never expanded,
    keeping sensitive data out of logs (aligned with the CodeQL clear-text-logging constraint).
    """
    # _as_dict rather than `or {}`: with a truthy non-dict (e.g. parameters/input being list/str) `or {}` can't catch it,
    # and the following .get / in would raise AttributeError/TypeError, letting a fail-safe log helper mask the original exception.
    params = _as_dict(body.get("parameters"))
    view: dict = {"model": body.get("model")}
    for key in _SAFE_LOG_KEYS:
        if key in params:
            view[key] = params[key]

    inp = _as_dict(body.get("input"))
    prompt = inp.get("prompt")
    if isinstance(prompt, str):
        view["prompt"] = prompt[:120] + ("…" if len(prompt) > 120 else "")

    media = inp.get("media")
    if isinstance(media, list) and media:
        view["media"] = f"<{len(media)} item>"

    messages = inp.get("messages")
    if isinstance(messages, list) and messages and isinstance(messages[0], dict):
        content = messages[0].get("content")
        if isinstance(content, list):
            images = sum(1 for c in content if isinstance(c, dict) and "image" in c)
            texts = sum(1 for c in content if isinstance(c, dict) and "text" in c)
            view["content"] = f"<{images} image, {texts} text>"
    return view
