"""Connectivity health check + diagnosis classification for Anthropic-compatible endpoints.

Only probes ``POST {base_url}/v1/messages``, which the Agent actually calls: the test-connection verdict must match
runtime; model discovery is a separate best-effort path and takes no part in the check.

Uses httpx directly (not the Claude SDK subprocess):
- the SDK path has a 6s+ cold start / 30s timeout / stderr without HTTP status, poor diagnostic precision
- direct httpx gets the exact status code and upstream error body, so classification is more reliable and faster

Logs strictly only URL and status, never body / headers / api_key.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

import httpx

from lib.agent.agent_provider_catalog import CUSTOM_SENTINEL_ID, get_preset
from lib.config.url_utils import (
    ANTHROPIC_MESSAGES_PATH,
    anthropic_endpoint_url,
    validate_anthropic_base_url,
)
from lib.infra.httpx_shared import get_http_client

logger = logging.getLogger(__name__)

_ERR_TRUNCATE = 200

# Timeouts and other network errors alike have status_code=None; an error starting with this prefix means "service
# reachable but slow to respond", which classify uses to tell it apart from "network unreachable". Only ReadTimeout
# (connection established, request sent, timed out waiting for the response) proves the service is reachable;
# ConnectTimeout / WriteTimeout / PoolTimeout do not and take the same path as other network errors.
_TIMEOUT_ERROR_PREFIX = "timeout: "

# Upper bound for the messages probe. Reasoning models (e.g. the doubao-seed series of Volcengine Ark Agent Plan) often
# take 8~10s to the first token; the bound must leave enough margin, or healthy endpoints get misjudged as unreachable.
_MESSAGES_PROBE_TIMEOUT_S = 30.0

# When "missing parameter" wording in a 400 error body sits right next to model = the model parameter was not sent
# (not that the model name is unrecognized). Any characters are allowed in between to accommodate wording like
# "missing parameter model", but the distance is limited so a missing-parameter hint for another parameter in the body
# (e.g. missing max_tokens) does not implicate model.
_MISSING_MODEL_RE = re.compile(r"(missing|required|empty).{0,16}model|model.{0,16}(missing|required|is empty)")


def anthropic_auth_headers(api_key: str, *, bearer: bool = False) -> dict[str, str]:
    """Anthropic protocol request headers; ``bearer=True`` is for gateways that only accept Authorization (Volcengine Ark)."""
    auth = {"Authorization": f"Bearer {api_key}"} if bearer else {"x-api-key": api_key}
    return {**auth, "anthropic-version": "2023-06-01"}


class DiagnosisCode(StrEnum):
    OPENAI_COMPAT_ONLY = "openai_compat_only"
    AUTH_FAILED = "auth_failed"
    MODEL_NOT_FOUND = "model_not_found"
    MODEL_REQUIRED = "model_required"
    RATE_LIMITED = "rate_limited"
    NETWORK = "network"
    TIMEOUT = "timeout"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ProbeResult:
    success: bool
    status_code: int | None
    latency_ms: int | None
    error: str | None


async def _post(
    *,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout_s: float,
    http_client: httpx.AsyncClient | None = None,
) -> httpx.Response:
    """Outbound POST indirection; uses the shared client when ``http_client`` is omitted."""
    client = http_client or get_http_client()
    return await client.post(url, headers=headers, json=payload, timeout=timeout_s)


def _truncate(s: str | None) -> str | None:
    if s is None:
        return None
    return s if len(s) <= _ERR_TRUNCATE else s[:_ERR_TRUNCATE] + "…"


async def probe_messages(
    *,
    base_url: str,
    api_key: str,
    model: str,
    timeout_s: float = _MESSAGES_PROBE_TIMEOUT_S,
    http_client: httpx.AsyncClient | None = None,
) -> ProbeResult:
    """POST a minimal request (max_tokens=1) to {base_url}/v1/messages.

    Verdict:
    - 2xx and response JSON contains type=message → success
    - 2xx but the response does not look like anthropic JSON → failure (later classified as OPENAI_COMPAT_ONLY)
    - non-2xx → failure (upstream error body truncated to 200 characters into the error field)
    - network error / timeout → failure (status_code=None)
    """
    url = anthropic_endpoint_url(base_url, ANTHROPIC_MESSAGES_PATH)
    payload = {
        "model": model,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "ping"}],
    }
    headers = {**anthropic_auth_headers(api_key), "content-type": "application/json"}
    started = time.perf_counter()
    try:
        resp = await _post(url=url, headers=headers, payload=payload, timeout_s=timeout_s, http_client=http_client)
    except httpx.ReadTimeout as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        logger.info("probe_messages timeout url=%s elapsed_ms=%d", url, elapsed)
        return ProbeResult(success=False, status_code=None, latency_ms=elapsed, error=f"{_TIMEOUT_ERROR_PREFIX}{exc!s}")
    except httpx.HTTPError as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        logger.info("probe_messages network err url=%s elapsed_ms=%d", url, elapsed)
        return ProbeResult(success=False, status_code=None, latency_ms=elapsed, error=_truncate(str(exc)))

    elapsed = int((time.perf_counter() - started) * 1000)
    logger.info("probe_messages url=%s status=%d elapsed_ms=%d", url, resp.status_code, elapsed)

    if resp.status_code >= 400:
        return ProbeResult(
            success=False,
            status_code=resp.status_code,
            latency_ms=elapsed,
            error=_truncate(resp.text),
        )

    # 2xx: check that it really is anthropic JSON (to spot OpenAI-compatible proxies posing as it)
    try:
        data = resp.json()
    except ValueError:
        return ProbeResult(
            success=False,
            status_code=resp.status_code,
            latency_ms=elapsed,
            error="non-anthropic response: not JSON",
        )
    if not isinstance(data, dict) or data.get("type") != "message":
        return ProbeResult(
            success=False,
            status_code=resp.status_code,
            latency_ms=elapsed,
            error="non-anthropic JSON: missing type=message",
        )
    return ProbeResult(success=True, status_code=resp.status_code, latency_ms=elapsed, error=None)


def classify_probe_failure(result: ProbeResult) -> DiagnosisCode:
    """Map a failed ProbeResult to a DiagnosisCode."""
    if result.success:
        return DiagnosisCode.UNKNOWN  # caller misuse
    err = (result.error or "").lower()
    code = result.status_code
    if code in (401, 403):
        return DiagnosisCode.AUTH_FAILED
    if code == 429:
        return DiagnosisCode.RATE_LIMITED
    # Heuristic: a 404 body containing the keyword "model" counts as model not found; degrades to UNKNOWN if the backend changes its wording
    if code == 404 and ("model" in err or "model_not_found" in err):
        return DiagnosisCode.MODEL_NOT_FOUND
    # 400 + body mentions model: the gateway rejected it at parameter validation. A missing parameter (Volcengine Ark's
    # MissingParameter) and an unrecognized model name call for different user actions, so they are split by body keywords.
    if code == 400 and "model" in err:
        if _MISSING_MODEL_RE.search(err):
            return DiagnosisCode.MODEL_REQUIRED
        return DiagnosisCode.MODEL_NOT_FOUND
    if code is not None and 200 <= code < 300:
        # 2xx but the probe judged failure = protocol mismatch (OpenAI-compatible response posing as anthropic)
        return DiagnosisCode.OPENAI_COMPAT_ONLY
    if code is None:
        if (result.error or "").startswith(_TIMEOUT_ERROR_PREFIX):
            return DiagnosisCode.TIMEOUT
        return DiagnosisCode.NETWORK
    return DiagnosisCode.UNKNOWN


_DEFAULT_TEST_MODEL = "claude-3-5-sonnet-20241022"


@dataclass(frozen=True)
class SuggestionAction:
    kind: Literal["check_api_key", "run_discovery", "see_docs"]
    suggested_value: str | None = None


@dataclass(frozen=True)
class TestConnectionResponse:
    overall: Literal["ok", "fail"]
    messages_probe: ProbeResult
    diagnosis: DiagnosisCode | None
    suggestion: SuggestionAction | None
    messages_url: str
    """本次实际请求的完整地址；预览与请求同一个字符串。"""


async def run_test(
    *,
    preset_id: str | None,
    base_url: str | None,
    api_key: str,
    model: str | None,
    http_client: httpx.AsyncClient | None = None,
) -> TestConnectionResponse:
    """Validate base_url → probe the messages endpoint the Agent actually calls → diagnose.

    Raises:
        ValueError: unknown preset, custom mode missing base_url, or invalid base_url
            (``InvalidAnthropicBaseUrlError`` is a subclass of it).


    Raises:
    """
    if preset_id and preset_id != CUSTOM_SENTINEL_ID:
        preset = get_preset(preset_id)
        if preset is None:
            raise ValueError(f"unknown preset: {preset_id!r}")
        # When preset.messages_url is overridden (e.g. an internal proxy), take the same path as custom mode; otherwise use the catalog value
        effective_base = validate_anthropic_base_url(base_url) if base_url else preset.messages_url
        effective_model = model or preset.default_model
    else:
        if not base_url:
            raise ValueError("base_url required for __custom__ mode")
        effective_base = validate_anthropic_base_url(base_url)
        effective_model = model or _DEFAULT_TEST_MODEL

    messages_url = anthropic_endpoint_url(effective_base, ANTHROPIC_MESSAGES_PATH)

    # Empty preset model: the messages request is bound to be rejected upstream for "missing model", so short-circuit,
    # letting the user see "fill in the default model first" instead of a generic upstream error.
    if not effective_model:
        return TestConnectionResponse(
            overall="fail",
            messages_probe=ProbeResult(success=False, status_code=None, latency_ms=None, error=None),
            diagnosis=DiagnosisCode.MODEL_REQUIRED,
            suggestion=SuggestionAction(kind="run_discovery"),
            messages_url=messages_url,
        )

    msg = await probe_messages(
        base_url=effective_base,
        api_key=api_key,
        model=effective_model,
        http_client=http_client,
    )
    return TestConnectionResponse(
        overall="ok" if msg.success else "fail",
        messages_probe=msg,
        diagnosis=None if msg.success else classify_probe_failure(msg),
        suggestion=None,
        messages_url=messages_url,
    )
