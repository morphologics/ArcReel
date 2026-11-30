"""MiniMax (Hailuo) shared utility module.

Reused by text_backends / image_backends / video_backends / config / connection tests. MiniMax itself is OpenAI
compatible with a single `/v1` base (no text/native dual base derivation like DashScope); text and native video
endpoints share the same base:
- MINIMAX_BASE_URL — default base for the China site (including `/v1`)
- MINIMAX_INTL_BASE_URL — international site base, as a reference for config overrides
- resolve_minimax_api_key — Bearer API Key resolution (raises if missing, no env fallback)
- minimax_text_base_url / minimax_video_base_url — normalized to {host}/v1, tolerating the user entering a host or one with a `/v1` suffix
- minimax_video_v2_base_url — multimodal video endpoint base {host}/v2 (H3)
- minimax_headers — Bearer auth headers
- extract_image_url / extract_image_base64 — take the first image from a single-step image_generation response
- minimax_failure_reason — error description when the image response's base_resp.status_code is non-zero
- safe_body_for_log — allowlisted log view (strips base64/URL/prompt)
- two-step video URL state machine: submit → poll query until status=Success to get file_id → files/retrieve to get download_url
- v2 single-step video URL state machine: submit → poll query until task.status=succeeded, then take task.content.url directly
"""

from __future__ import annotations

from pathlib import Path

from lib.backends.data_uri import image_to_data_uri as _image_to_data_uri

# Default base for the China site (including /v1); the international site overrides base_url in config to point to MINIMAX_INTL_BASE_URL.
MINIMAX_BASE_URL = "https://api.minimaxi.com/v1"
MINIMAX_INTL_BASE_URL = "https://api.minimax.io/v1"

# The single known path suffix, stripped when normalizing the host to tolerate users entering a full base.
_V1_SUFFIX = "/v1"
# The v2 video endpoint (H3) has the same host as v1 but a different prefix, see minimax_video_v2_base_url.
_V2_SUFFIX = "/v2"

# Terminal states of async video tasks: Success/Fail; intermediate states Preparing/Queueing/Processing keep polling.
MINIMAX_STATUS_SUCCESS = "Success"
MINIMAX_STATUS_FAIL = "Fail"
_TERMINAL_VIDEO_STATES = frozenset({MINIMAX_STATUS_SUCCESS, MINIMAX_STATUS_FAIL})

# v2 task status values are completely different from v1 (lowercase, plus a cancelled state), and a success response gives the download URL directly
# without a file_id retrieval step, so the two state machines are independent and v1's checks don't get an extra branch.
MINIMAX_V2_STATUS_SUCCEEDED = "succeeded"
MINIMAX_V2_STATUS_FAILED = "failed"
MINIMAX_V2_STATUS_CANCELLED = "cancelled"
_TERMINAL_V2_VIDEO_STATES = frozenset(
    {MINIMAX_V2_STATUS_SUCCEEDED, MINIMAX_V2_STATUS_FAILED, MINIMAX_V2_STATUS_CANCELLED}
)

# Poll interval (seconds): Hailuo video generation usually takes tens of seconds to several minutes; 10s balances latency and request volume.
MINIMAX_VIDEO_POLL_INTERVAL_SECONDS = 10.0

# Image suffix → MIME (first_frame_image accepts a data URI). This table is shared by the MiniMax video series, taking the union of the formats
# accepted by each model; heic/heif are only accepted by H3 (source:
# https://platform.minimaxi.com/docs/api-reference/video-generation-v2-create.md).
_IMAGE_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
}


def resolve_minimax_api_key(api_key: str | None = None) -> str:
    if api_key is None or not api_key.strip():
        raise ValueError("Enter the MiniMax API Key on the settings page")
    return api_key.strip()


def _minimax_host(configured: str | None) -> str:
    """Extract the host part from the configured base_url (stripping the `/v1` suffix), falling back to the China site host."""
    # Strip before checking for empty: a whitespace-only string ("   ") is truthy and bypasses `or`, so the fallback must come after strip,
    # otherwise base becomes an empty string and derives invalid relative URLs like "/v1".
    base = ((configured or "").strip() or MINIMAX_BASE_URL).rstrip("/")
    if base.endswith(_V1_SUFFIX):
        return base[: -len(_V1_SUFFIX)]
    return base


def minimax_text_base_url(configured: str | None = None) -> str:
    """Text (OpenAI-compatible) base: {host}/v1."""
    return f"{_minimax_host(configured)}{_V1_SUFFIX}"


def minimax_video_base_url(configured: str | None = None) -> str:
    """Native video endpoint base: {host}/v1. Shares the single /v1 base with text; the name only distinguishes the purpose."""
    return f"{_minimax_host(configured)}{_V1_SUFFIX}"


def minimax_video_v2_base_url(configured: str | None = None) -> str:
    """Multimodal video endpoint base: {host}/v2. Same host as /v1, used by H3's content[] endpoint."""
    return f"{_minimax_host(configured)}{_V2_SUFFIX}"


def minimax_headers(api_key: str) -> dict[str, str]:
    """Bearer auth headers."""
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


def _as_dict(value: object) -> dict:
    """Normalize any value to a dict: non-dicts (None / list / str and other abnormal upstream structures) all return an empty dict.

    Avoids AttributeError from calling .get on truthy non-dicts returned by relay proxies / error responses.
    """
    return value if isinstance(value, dict) else {}


def image_to_data_uri(image_path: Path) -> str:
    """Local image → base64 data URI (first_frame_image accepts a URL or data URI)."""
    return _image_to_data_uri(image_path, _IMAGE_MIME_TYPES)


def extract_image_url(payload: object) -> str | None:
    """Take the first URL from the image_generation response's data.image_urls (response_format=url, valid 24h).

    Returns None when no URL is usable (top level / data not a dict, field missing, not a list, all empty); the caller falls back to base64 or errors.
    """
    urls = _as_dict(_as_dict(payload).get("data")).get("image_urls")
    if isinstance(urls, list):
        for url in urls:
            if isinstance(url, str) and url:
                return url
    return None


def extract_image_base64(payload: object) -> str | None:
    """Take the first base64 from the image_generation response's data.image_base64 (response_format=base64).

    Returns None when no base64 is usable (top level / data not a dict, field missing, etc.); the caller errors.
    """
    items = _as_dict(_as_dict(payload).get("data")).get("image_base64")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, str) and item:
                return item
    return None


def minimax_failure_reason(payload: object) -> str | None:
    """Returns an error description when base_resp.status_code is non-zero; None on success (0) or missing base_resp.

    MiniMax business errors are carried as HTTP 200 + non-zero base_resp.status_code (auth failures etc. may also come as
    4xx, caught by submit_post/raise_for_status), so synchronous image responses must check base_resp before taking the image.
    """
    base = _as_dict(_as_dict(payload).get("base_resp"))
    status = base.get("status_code")
    if status is not None and status != 0:
        msg = base.get("status_msg") or ""
        return f"MiniMax image generation failed status_code={status}: {msg}".strip()
    return None


# Allowlist of scalar fields allowed into logs; prompt only logs its length, subject_reference is only counted,
# base64/URLs never go into logs (aligned with the CodeQL clear-text-logging constraint).
_SAFE_LOG_KEYS: frozenset[str] = frozenset(
    {
        "model",
        "aspect_ratio",
        "width",
        "height",
        "response_format",
        "n",
        "prompt_optimizer",
        "seed",
        "size",
        "area",
        "output_format",
        "disable_prompt_enhanced",
    }
)


def safe_body_for_log(body: dict) -> dict:
    """Produce a safe log view: allowlisted scalars + prompt length only + subject_reference count only.

    subject_reference embeds reference image base64/URLs and prompt is long text; neither is expanded.
    """
    view: dict = {key: body[key] for key in _SAFE_LOG_KEYS if key in body}
    prompt = body.get("prompt")
    if isinstance(prompt, str):
        view["prompt_len"] = len(prompt)
    refs = body.get("subject_reference")
    if isinstance(refs, list) and refs:
        view["subject_reference"] = f"<{len(refs)} ref>"
    return view


def _base_resp_error(payload: dict) -> str | None:
    """``base_resp.status_code != 0`` → error description; 0 or missing → None.

    All MiniMax responses carry ``base_resp`` (``{status_code, status_msg}``), 0 meaning success.
    Failures of the submit/query/retrieve endpoints themselves (auth, invalid task_id, etc.) surface here.
    """
    base = _as_dict(payload.get("base_resp"))
    code = base.get("status_code")
    if code is not None and code != 0:
        return f"MiniMax base_resp status_code={code}: {base.get('status_msg', '')}".strip()
    return None


def extract_minimax_video_task_id(submit_payload: dict) -> str:
    """Extract the top-level task_id from the submit response; if missing, raise per the base_resp error or as is."""
    task_id = submit_payload.get("task_id")
    if not task_id:
        reason = _base_resp_error(submit_payload)
        raise RuntimeError(reason or f"MiniMax video submit response is missing task_id: {submit_payload}")
    return str(task_id)


def minimax_video_status(payload: dict) -> str | None:
    """The status field of the query response (Preparing/Queueing/Processing/Success/Fail)."""
    return payload.get("status")


def is_minimax_video_terminal(payload: dict) -> bool:
    """Success / Fail are terminal and stop polling; anything else (including unknown/empty) keeps polling."""
    return minimax_video_status(payload) in _TERMINAL_VIDEO_STATES


def minimax_video_failure_reason(payload: dict) -> str | None:
    """status=Fail or a top-level base_resp hard error of the query endpoint → error description; otherwise None.

    status=Success / intermediate states return None (intermediate states are judged not done by is_terminal and keep polling).
    """
    if minimax_video_status(payload) == MINIMAX_STATUS_FAIL:
        base = _as_dict(payload.get("base_resp"))
        return (
            f"MiniMax video task failed task_id={payload.get('task_id')} "
            f"status_code={base.get('status_code')}: {base.get('status_msg', '')}"
        ).strip()
    # Top-level base_resp hard error (e.g. task_id doesn't exist / auth failure): non-zero means failure.
    return _base_resp_error(payload)


def extract_minimax_file_id(query_payload: dict) -> str:
    """Extract file_id from a status=Success query response."""
    file_id = query_payload.get("file_id")
    if not file_id:
        raise RuntimeError(f"MiniMax video task completed but file_id is missing: {query_payload}")
    return str(file_id)


def extract_minimax_download_url(retrieve_payload: dict) -> str:
    """Extract file.download_url from the files/retrieve response."""
    url = _as_dict(retrieve_payload.get("file")).get("download_url")
    if not url:
        reason = _base_resp_error(retrieve_payload)
        raise RuntimeError(reason or f"MiniMax files/retrieve response is missing download_url: {retrieve_payload}")
    return url


def minimax_v2_video_status(payload: dict) -> str | None:
    """task.status of the query response (queued/running/succeeded/failed/cancelled)."""
    return _as_dict(payload.get("task")).get("status")


def is_minimax_v2_video_terminal(payload: dict) -> bool:
    """succeeded / failed / cancelled are terminal; queued / running (including unknown) keep polling."""
    return minimax_v2_video_status(payload) in _TERMINAL_V2_VIDEO_STATES


def minimax_v2_video_failure_reason(payload: dict) -> str | None:
    """status=failed/cancelled or a top-level base_resp hard error → error description; otherwise None.

    The cancelled state is also treated as failure: the task will never produce a video, and polling further would only wait until timeout.
    """
    status = minimax_v2_video_status(payload)
    if status in (MINIMAX_V2_STATUS_FAILED, MINIMAX_V2_STATUS_CANCELLED):
        task = _as_dict(payload.get("task"))
        detail = task.get("error") or task.get("status_msg") or ""
        return f"MiniMax video task {status} task_id={task.get('id')}: {detail}".strip()
    return _base_resp_error(payload)


def extract_minimax_v2_download_url(query_payload: dict) -> str:
    """Extract task.content.url (time-limited download address) from a status=succeeded query response."""
    url = _as_dict(_as_dict(query_payload.get("task")).get("content")).get("url")
    if not url:
        raise RuntimeError(f"MiniMax video task completed but content.url is missing: {query_payload}")
    return str(url)
