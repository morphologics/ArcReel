"""Runtime support for backends: submit and poll, retry decisions, requests with credential scoping, artifact download to
disk, provider response recording, and persisting provider task ids.

Video, image and audio backends and the custom provider backend share this module. The video contract lives in
:mod:`arcreel_market_core.video_backend_contract`; the image and audio contracts live in the ``base`` of their backend
packages. Image and audio backends don't load the video backend package through this module: video requests only appear
as type annotations, and video capability exceptions are only fetched inside video-specific functions.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
import subprocess
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast
from urllib.parse import urlsplit

import httpx
from PIL import Image
from sqlalchemy.exc import InterfaceError, OperationalError

from lib.backends.artifact_download_guard import (
    VIDEO_ARTIFACT_MAX_BYTES,
    artifact_http_client,
    buffered_error_response,
    stream_body_to_file,
)
from lib.backends.data_uri import file_to_data_uri, image_mime_from_bytes
from lib.backends.http_status_errors import (
    AmbiguousGatewaySubmitError,
    AmbiguousSubmitError,
    ArtifactDownloadError,
    provider_rejected_error,
    redacted_status_error,
)
from lib.backends.image_errors import ImageCapabilityError
from lib.backends.input_limits import reference_image_name
from lib.infra.async_thread import run_noninterruptible_async
from lib.infra.ffmpeg import FfmpegUnavailableError, ffmpeg_executable
from lib.infra.logging_utils import redact_diagnostic_text, sanitize_diagnostic_payload
from lib.infra.mp4_faststart import FASTSTART_SUFFIXES, ensure_faststart
from lib.infra.retry import (
    BASE_RETRYABLE_ERRORS,
    AsyncClock,
    NonRetryableError,
    resolve_clock,
    should_retry,
    with_retry_async,
)

if TYPE_CHECKING:
    from arcreel_market_core.video_backend_contract import ProviderResponseStage, VideoGenerationRequest


logger = logging.getLogger(__name__)

VIDEO_POLL_INTERVAL_SECONDS = 5.0
VIDEO_POLL_MAX_CONSECUTIVE_FAILURES = 10
VIDEO_POLL_MAX_BACKOFF_SECONDS = 60.0


# Set of transient DB errors: sqlite "database is locked", pg "could not connect" / connection closed.
# Deliberately excludes the DBAPIError parent -- it would catch non-transient errors like IntegrityError/DataError/ProgrammingError
# (SQL syntax / constraint violations), where retrying is pointless and delays fail-fast.
_PERSIST_RETRYABLE_ERRORS: tuple[type[Exception], ...] = (
    OperationalError,
    InterfaceError,
    ConnectionError,
    TimeoutError,
)
_PERSIST_BACKOFF_SECONDS: tuple[int, ...] = (1, 2, 4)


class ProviderJobIdStore(Protocol):
    """Persistence entry for provider task ids: protocol identifier and actual request domain are written in the same write as job_id."""

    async def persist_provider_job_id(
        self, task_id: str, job_id: str, *, endpoint: str | None = None, base_url: str | None = None
    ) -> None: ...


_provider_job_id_store: Callable[[], ProviderJobIdStore] | None = None


def install_provider_job_id_store(get_store: Callable[[], ProviderJobIdStore]) -> None:
    """Register how the persistence entry is obtained; registered by the generation queue when its module loads.

    The persistence entry is injected from above rather than imported here: the generation queue reaches the declarative
    runtime via config resolution, so if runtime support imported it directly, every backend using runtime support
    (including the ComfyUI subpackage) would be dragged in by that chain. ``get_store`` is called on each persist, without
    caching the instance it returns.
    """
    global _provider_job_id_store
    _provider_job_id_store = get_store


@with_retry_async(
    max_attempts=3,
    backoff_seconds=_PERSIST_BACKOFF_SECONDS,
    retry_if=lambda e: isinstance(e, _PERSIST_RETRYABLE_ERRORS),
)
async def _persist_with_retry(task_id: str, job_id: str, endpoint: str | None, base_url: str | None) -> None:
    if _provider_job_id_store is None:
        raise RuntimeError("provider_job_id store not installed: lib.generation.generation_queue was never imported")
    await _provider_job_id_store().persist_provider_job_id(task_id, job_id, endpoint=endpoint, base_url=base_url)


async def persist_provider_job_id(
    task_id: str,
    job_id: str,
    *,
    provider: str,
    endpoint: str | None = None,
    base_url: str | None = None,
) -> None:
    """Call immediately after submit: persist job_id to the DB so a restart can resume.

    The caller passes task_id explicitly; ``endpoint`` is the protocol identifier (protocol dimension, only custom providers
    have it, recording which protocol this provider task was submitted with), ``base_url`` is the domain the request was
    actually sent to (connection dimension, common to both kinds of providers; resume uses it to replay polling against the
    original domain). Both land in the same write as job_id. Transient DB errors are retried up to 3 times; business
    exceptions raise immediately. When retries are exhausted it raises, and the worker's finally marks it failed (fail-fast).
    """
    try:
        await _persist_with_retry(task_id, job_id, endpoint, base_url)
        logger.info("provider_job_id persisted task_id=%s provider=%s job_id=%s", task_id, provider, job_id)
    except Exception as exc:
        logger.error(
            "provider_job_id_persist_failed task_id=%s provider=%s job_id=%s error=%s",
            task_id,
            provider,
            job_id,
            exc,
        )
        raise


class ProviderJobIdPersistenceMixin:
    """The single point for persisting provider_job_id in submit-poll video backends.

    Each backend calls ``self._persist_provider_job_id`` after submit returns a job_id in ``generate()`` to write it back;
    persistence timing (after submit, before poll), skipping on None (non-worker path) and fail-fast semantics are
    concentrated at this single call point. Submit-poll backends get the capability by inheriting this mixin without
    handling persistence conditions themselves.

    ``provider`` is still passed explicitly by the backend as a PROVIDER_* constant rather than derived from ``self.name``:
    gemini's ``name`` is ``gemini-aistudio`` / ``gemini-vertex``, which differs from ``PROVIDER_GEMINI`` (``gemini``) used
    for billing/log attribution; taking the name automatically would rewrite the provider field of the persistence log.
    """

    async def _persist_provider_job_id(
        self,
        request: VideoGenerationRequest,
        job_id: str,
        *,
        provider: str,
        endpoint: str | None = None,
    ) -> None:
        """Call immediately after a successful submit: the worker path writes back job_id; the non-worker path (task_id=None) skips.

        Also writes back, per dimension, the endpoint info used by this submit: the protocol identifier comes from
        ``request.execution_endpoint`` (injected by the custom provider wrapper before forwarding; built-in providers lack this
        dimension and it is always None), the actual request domain from the ``endpoint`` parameter (passed by backends whose
        submit domain varies with user config; resume uses it to replay polling against the original domain). Both kinds of
        providers use the same writing method, and the domain always lands in ``submitted_base_url``. Persistence failures
        raise (transient DB errors were already retried 3 times inside ``persist_provider_job_id``) and the worker's finally
        marks it failed -- keeping the existing fail-fast semantics (ADR 0007).
        """
        if request.task_id is not None:
            await persist_provider_job_id(
                request.task_id,
                job_id,
                provider=provider,
                endpoint=request.execution_endpoint,
                base_url=endpoint,
            )
        if request.on_provider_resubmit_unsafe is not None:
            request.on_provider_resubmit_unsafe()


def is_retryable_http_status(status_code: int, *, retry_not_found: bool = False) -> bool:
    """HTTP status code → whether retryable.

    Transient errors are always retried: 408 Request Timeout / 425 Too Early / 429 Too Many Requests / 5xx.
    404 fails fast by default (deterministic "does not exist", e.g. a misspelled endpoint); polling/download pass
    retry_not_found=True and retry it as "briefly not ready after task submit / resource not propagated". Other 4xx
    (400/401/403/422 etc.) are deterministic client errors and always fail fast -- retrying would only drag on to the
    max_wait timeout, wasting a worker slot.
    """
    if status_code in (408, 425, 429):
        return True
    if 500 <= status_code <= 599:
        return True
    if status_code == 404:
        return retry_not_found
    return False


# The subset of httpx transport errors where "the request definitely wasn't delivered": failure during connection establishment / never got a connection / proxy handshake failure.
# Safe to retry -- the server can't have created a task / billed. Transport errors in the read/write phase and after (ReadTimeout,
# WriteError, connection dropped midway, RemoteProtocolError, etc.) may have reached the server; they're ambiguous and not in this list.
_NOT_SENT_TRANSPORT_ERRORS: tuple[type[Exception], ...] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    # proxy connect/handshake failure: the request never left the client→proxy leg and didn't reach the target provider
    httpx.ProxyError,
)

# Local/protocol errors that definitely fail before any request bytes are sent: unsupported URL scheme (UnsupportedProtocol)
# or local request construction violating the protocol (LocalProtocolError). Neither risks double billing, and retrying until max_wait
# won't help -- the poll path fails fast, the submit path raises as is (not ambiguous, no "request may have been delivered" wrapper).
# Note RemoteProtocolError is a sibling ProtocolError subclass, but it means "server disconnected midway" and is not in this list.
_NON_RETRYABLE_LOCAL_ERRORS: tuple[type[Exception], ...] = (
    httpx.LocalProtocolError,
    httpx.UnsupportedProtocol,
)

_AMBIGUOUS_SUBMIT_HTTP_STATUS_CODES: frozenset[int] = frozenset({502, 504})


def should_retry_submit(exc: Exception, *, idempotent: bool = False) -> bool:
    """Retry predicate for the create/submit phase (non-idempotent "create + bill" POST).

    Key difference from ``should_retry_poll``: transport errors are only retried for the "request definitely not delivered"
    subset (``_NOT_SENT_TRANSPORT_ERRORS``: connection establishment failure / never got a connection / proxy handshake
    failure), so retries never create duplicate tasks or double bill. Ambiguous states (ReadTimeout etc., "the request may
    have been processed by the server") are wrapped by ``submit_post`` into a terminal ``AmbiguousSubmitError`` failure,
    for which (and for all business exceptions) this predicate returns False. HTTPStatusError is gated explicitly by
    status_code: 408/425/429 and transient codes such as 500/503 are retried, 404 and deterministic 4xx fail fast; a
    non-idempotent submit that gets the ambiguous gateway codes 502/504 is not retried automatically either (same cause as
    ReadTimeout: the upstream service may already have accepted and billed it; the user retries manually after checking).
    A future submit endpoint that supports idempotency keys can pass ``idempotent=True`` to allow automatic retries on
    502/504.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        if not idempotent and status_code in _AMBIGUOUS_SUBMIT_HTTP_STATUS_CODES:
            return False
        return is_retryable_http_status(status_code, retry_not_found=False)
    return isinstance(exc, _NOT_SENT_TRANSPORT_ERRORS)


def should_retry_poll(exc: Exception) -> bool:
    """Retry predicate for the poll/download phase (idempotent GET).

    Retrying idempotent queries has no side effects, so transport/network errors (RequestError) and base transient errors
    are always retried; only local/protocol errors (``_NON_RETRYABLE_LOCAL_ERRORS``: UnsupportedProtocol /
    LocalProtocolError) definitely fail before the request is sent, won't improve by retrying until max_wait, and fail fast.
    HTTPStatusError is gated by status_code, with 404 treated as "briefly not ready after task submit / resource not
    propagated" and retried. HTTPStatusError messages contain the URL/task_id, whose "500"/"503" substrings would be
    misjudged by the string fallback, so explicit status_code judgement is used to sidestep that; business exceptions such
    as ResumeExpiredError always fail fast.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return is_retryable_http_status(exc.response.status_code, retry_not_found=True)
    if isinstance(exc, _NON_RETRYABLE_LOCAL_ERRORS):
        return False
    return isinstance(exc, (httpx.RequestError, *BASE_RETRYABLE_ERRORS))


def should_retry_signed_download(exc: Exception) -> bool:
    """Retry predicate for pre-signed URL downloads: all 4xx are deterministic failures.

    A signed URL is fully usable the moment it's issued, so 403/404 can only mean a bad signature or a missing object, and
    retrying until max won't help. Only 5xx/408/425/429 and transport/network errors are retried (retrying an idempotent
    GET has no side effects). HTTPStatusError is gated explicitly by status_code, sidestepping the string fallback's
    misjudgement of substrings like "503"/"timeout" in the result URL.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return is_retryable_http_status(exc.response.status_code, retry_not_found=False)
    if isinstance(exc, _NON_RETRYABLE_LOCAL_ERRORS):
        return False
    return isinstance(exc, (httpx.RequestError, *BASE_RETRYABLE_ERRORS))


def should_retry_download(exc: Exception) -> bool:
    """Retry predicate for video artifact downloads (idempotent GET of the result URL issued after the provider task succeeded).

    On top of :func:`should_retry_signed_download` it additionally retries 403/404: the artifact not yet ready after the
    terminal state or the CDN not yet synced is a real shape seen in sampling (ark ``video_not_ready``); a wrongly written
    URL itself is caught by the endpoint test before saving.
    """
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (403, 404):
        return True
    return should_retry_signed_download(exc)


async def submit_post(
    post_fn: Callable[[], Awaitable[httpx.Response]],
    *,
    provider: str,
    request: VideoGenerationRequest | None = None,
    include_provider_reason: bool = True,
    log_response_body: bool = True,
) -> httpx.Response:
    """create/提交阶段（非幂等 POST）统一包装：按「请求是否确定送达」给失败分流。

    - 连接/代理建立失败（ConnectError/ConnectTimeout/PoolTimeout/ProxyError）：请求确定未送达
      → 原样抛出，交 ``should_retry_submit`` 重试。
    - 本地/协议错误（UnsupportedProtocol/LocalProtocolError）：请求发出前就确定失败、无计费
      风险 → 原样抛出，由 ``should_retry_submit`` 快速失败（非歧义态，不套「请求可能已送达」）。
    - 其余传输错误（ReadTimeout/WriteError/RemoteProtocolError 等）：请求可能已被服务端
      处理 → 抛 ``AmbiguousSubmitError`` 终态失败，不重试，避免重复建任务 + 重复计费。
    - 收到 >=400 响应：先落 body 日志（诊断 413 等），再 ``raise_for_status`` 抛
      HTTPStatusError，交 ``should_retry_submit`` 按 status_code 分流。

    与 ``with_retry_async(retry_if=should_retry_submit)`` 配套使用：装饰器负责重试，
    本包装负责把歧义态在重试前转成不可重试的终态异常。

    传了 ``request`` 就把收到的响应体留痕。建任务失败发生在轮询开始之前，不在这里记就永远
    记不到——而那正是最需要供应商原文的一类失败。
    ``log_response_body=False`` 时只记录 HTTP 状态，供禁止保留上游原文的调用通道使用。
    """
    try:
        resp = await post_fn()
    except httpx.RequestError as exc:
        # The request definitely wasn't delivered -- a connection establishment failure (transient, retryable) or a local/protocol error (deterministic, fail fast) --
        # neither risks duplicate tasks / double billing; raise as is for should_retry_submit to route; no ambiguous-state wrapper.
        if isinstance(exc, (*_NOT_SENT_TRANSPORT_ERRORS, *_NON_RETRYABLE_LOCAL_ERRORS)):
            raise
        raise AmbiguousSubmitError(provider=provider) from exc
    if request is not None:
        await notify_provider_response(request, "submit", _response_body_or_text(resp))
    if resp.status_code >= 400:
        if log_response_body:
            logger.warning("%s create returned %s: %s", provider, resp.status_code, redact_provider_text(resp.text)[:500])
        else:
            logger.warning("%s create returned %s", provider, resp.status_code)
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if resp.status_code in _AMBIGUOUS_SUBMIT_HTTP_STATUS_CODES:
                raise AmbiguousGatewaySubmitError(exc) from None
            if include_provider_reason and is_provider_rejection(resp.status_code):
                raise provider_rejected_error(exc, provider_reason=provider_reason_summary(resp)) from None
            raise redacted_status_error(exc) from None
    return resp


def _dig(payload: object, path: tuple[str | int, ...]) -> object | None:
    """Walk dict keys / list indices along path (int segments are list indices); returns None if any level is missing."""
    cur: object = payload
    for seg in path:
        if isinstance(seg, int):
            if not isinstance(cur, list) or seg >= len(cur):
                return None
            cur = cur[seg]
        else:
            if not isinstance(cur, dict) or seg not in cur:
                return None
            cur = cur[seg]
    return cur


def first_str_by_paths(payload: object, paths: tuple[tuple[str | int, ...], ...]) -> str | None:
    """Try each path in priority order and take the first non-empty string value (ints are tolerated and stringified).

    When vendors' response structures differ, a priority-ordered path table is used to take values tolerantly, rather than
    writing a branch for each shape.
    """
    for path in paths:
        val = _dig(payload, path)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, int) and not isinstance(val, bool):
            return str(val)
    return None


def first_mapping_by_paths(payload: object, paths: tuple[tuple[str | int, ...], ...]) -> dict | None:
    """Try each path in priority order and take the first dict value; returns None if none found.

    Like ``first_str_by_paths``, for grouped substructures in the response (e.g. metadata) -- when the shape varies by
    deployment it goes through the same priority table as status and video URL, rather than a separate set of shape branches.
    """
    for path in paths:
        val = _dig(payload, path)
        if isinstance(val, dict):
            return val
    return None


_ERROR_PATHS: tuple[tuple[str | int, ...], ...] = (("error",), ("data", "error"))


def extract_provider_error_message(state: object) -> str:
    """Best-effort extraction of the provider error description from the response (message/name from a dict, or a plain string); returns unknown if none."""
    for path in _ERROR_PATHS:
        err = _dig(state, path)
        if isinstance(err, dict):
            # The two fields are judged separately: when message is blank or not a string, still fall through to name; don't skip the fallback too.
            for value in (err.get("message"), err.get("name")):
                if isinstance(value, str) and value.strip():
                    return value.strip()
        elif isinstance(err, str) and err.strip():
            return err.strip()
    return "unknown"


async def poll_with_retry[T](
    *,
    poll_fn: Callable[[], Awaitable[T]],
    is_done: Callable[[T], bool],
    is_failed: Callable[[T], str | None],
    max_wait: float,
    poll_interval: float = VIDEO_POLL_INTERVAL_SECONDS,
    retryable_errors: tuple[type[Exception], ...] = BASE_RETRYABLE_ERRORS,
    retry_if: Callable[[Exception], bool] | None = None,
    label: str = "",
    on_progress: Callable[[T, float], None] | None = None,
    clock: AsyncClock | None = None,
) -> T:
    """Generic async polling helper with transient error retry and timeout control.

    After `VIDEO_POLL_MAX_CONSECUTIVE_FAILURES` consecutive retryable errors (with no successful response in between) it
    raises RuntimeError as a terminal failure; any successful response resets the count. Retry waits back off as
    `poll_interval × 2^k`, capped at `VIDEO_POLL_MAX_BACKOFF_SECONDS`; when the response carries an integer-seconds
    `Retry-After` not exceeding the cap it takes precedence. The failure budget governs "provider unreachable", `max_wait`
    governs "provider reachable but slow". Every wait is cut at the `max_wait` deadline, so the last poll is always sent
    within budget.

    The failure budget applies to all consumers, video and image backends alike: on the image side
    `lib/backends/image_backends/vidu.py` and `lib/backends/kling_backend_base.py` likewise stop when consecutive
    failures reach the limit, without using up their own `max_wait` windows.

    Args:
        poll_fn: async function called on each poll, returns the latest status.
        is_done: decides whether the poll result means the task is done.
        is_failed: decides whether the poll result means the task failed, returning an error message or None.
        max_wait: max wait time (seconds); raises TimeoutError on timeout.
        poll_interval: poll interval after a successful response, also the base of failure backoff; video backends all use the default 5 seconds.
        retryable_errors: tuple of retryable exception types (effective when retry_if is not given).
        retry_if: custom retry predicate; when given it replaces the default `should_retry`, letting the caller control
            precisely which exceptions should be retried (e.g. distinguishing deterministic 4xx from transient 5xx by HTTP status_code).
        label: log prefix (e.g. "Ark", "Gemini").
        on_progress: optional progress callback, called after each non-terminal poll.
        clock: seam for monotonic timing and async waits; when not passed, the clock bound to the current context is taken via
            ``resolve_clock``, the production default being the system clock.




    Args:
    """
    active_clock = resolve_clock(clock)
    start = active_clock.monotonic()
    prefix = f"{label} " if label else ""
    predicate = retry_if if retry_if is not None else (lambda e: should_retry(e, retryable_errors))
    consecutive_failures = 0

    # Query first, then wait: tasks already done / cache hits return immediately without wasting a poll_interval.
    while True:
        try:
            result = await poll_fn()
        except Exception as e:
            if not predicate(e):
                raise
            consecutive_failures += 1
            logger.warning("%spoll error (will retry): %s - %s", prefix, type(e).__name__, str(e)[:200])
            if consecutive_failures >= VIDEO_POLL_MAX_CONSECUTIVE_FAILURES:
                raise RuntimeError(
                    f"{prefix}polling failed {VIDEO_POLL_MAX_CONSECUTIVE_FAILURES} times in a row, last error: {e}"
                ) from e
            retry_after = _retry_after_seconds(e)
            wait_time = (
                retry_after
                if retry_after is not None
                else min(
                    poll_interval * 2 ** (consecutive_failures - 1),
                    VIDEO_POLL_MAX_BACKOFF_SECONDS,
                )
            )
        else:
            consecutive_failures = 0
            error_msg = is_failed(result)
            if error_msg is not None:
                raise RuntimeError(error_msg)
            if is_done(result):
                return result
            if on_progress is not None:
                on_progress(result, active_clock.monotonic() - start)
            wait_time = poll_interval

        remaining = max_wait - (active_clock.monotonic() - start)
        if remaining <= 0:
            raise TimeoutError(f"{prefix}task timed out ({max_wait:.0f}s)")
        # Waits don't exceed the remaining budget: the next poll is always sent at or before the max_wait deadline.
        await active_clock.sleep(min(wait_time, remaining))


def _retry_after_seconds(exc: Exception) -> int | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    raw = headers.get("Retry-After")
    if not isinstance(raw, str) or not raw.isdigit():
        return None
    seconds = int(raw)
    return seconds if 0 <= seconds <= VIDEO_POLL_MAX_BACKOFF_SECONDS else None


def url_origin(url: str) -> tuple[str, str, int | None]:
    """(scheme, host, port) triple; the port is filled with the scheme's default, for same-origin checks."""
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80 if parts.scheme == "http" else None)
    return parts.scheme.lower(), (parts.hostname or "").lower(), port


_MAX_REDIRECTS = 20


def _redirect_location(response: httpx.Response) -> str | None:
    return response.headers.get("location") if response.is_redirect else None


def _rewrites_to_get(status_code: int, method: str) -> bool:
    """Whether following a redirect should rewrite the method to GET and drop the request body (same rules as httpx / RFC 9110).

    303 rewrites every method except HEAD; 301 / 302 only rewrite POST -- methods like PUT keep their method and body on
    these two, and rewriting them would make the endpoint receive a request with completely different semantics. 307 / 308
    always resend as is.

    Only decides method rewriting; the request body for cross-origin hops is dropped separately by :func:`request_with_scoped_credentials`.
    """
    if status_code == 303:
        return method != "HEAD"
    if status_code in (301, 302):
        return method == "POST"
    return False


def _without_query(url: str) -> str:
    """URL with the query string and userinfo removed: credentials passed in the query, signatures and Basic-auth passwords are there,
    and they shouldn't go into error messages and logs.
    """
    return str(httpx.URL(url).copy_with(query=None, userinfo=b""))


#: Character limit of the rejection reason summary. Upstream error bodies can be thousands of characters long, while the summary goes into the task
#: failure envelope and is returned to the user with the task list, so it must be bounded; the excess is truncated and marked with :data:`_PROVIDER_REASON_ELLIPSIS`.
PROVIDER_REASON_MAX_CHARS = 300

_PROVIDER_REASON_ELLIPSIS = "…"

#: Field names in the error body carrying "why it was rejected", taking the first non-empty string in order.
_REASON_MESSAGE_KEYS = ("message", "msg", "error_msg", "detail", "description", "reason")

#: Common outer containers of error objects: the rejection reason is often wrapped under these keys. / 错误对象常见的外层容器：拒因往往裹在这些键下面。
_REASON_NESTED_KEYS = ("error", "errors", "output", "data", "detail", "result")

#: The machine code at the same level as the rejection reason. It points to the triggered rejection rule better than natural language, so when found it's prepended to the summary.
_REASON_CODE_KEYS = ("code", "error_code", "type")

#: Authentication status codes: 401 unauthenticated, 407 proxy unauthenticated. These response bodies produce no rejection reason summary.
_CREDENTIAL_STATUS_CODES = frozenset({401, 407})

_REASON_MAX_DEPTH = 3

#: URLs or any URL-like token with a query string. Providers occasionally omit the scheme; the query may still be a credential or signature parameter.
_REASON_URL_RE = re.compile(r"https?://[^\s\"'<>]+|[^\s\"'<>?]+\?[^\s\"'<>]+", re.IGNORECASE)


def _reason_code(body: Mapping[str, object]) -> str | None:
    """Take the machine code at the same level as the rejection reason; ``bool`` doesn't count as a code (in JSON ``True`` is a flag, not an error number)."""
    for key in _REASON_CODE_KEYS:
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
    return None


def _reason_text(payload: object, depth: int = 0) -> str | None:
    """Take the "why it was rejected" sentence from the parsed error body; returns ``None`` if not found.

    Only recognizes message fields and a few outer containers without serializing the whole thing: error bodies often echo
    the request back verbatim (including the full prompt), and serializing it all would carry that into the user-visible summary.
    """
    if isinstance(payload, str):
        return payload.strip() or None
    if isinstance(payload, list) and depth < _REASON_MAX_DEPTH:
        # a list of errors (Runware: {"errors": [{"code", "message"}]}, YouReel 2026-11-28): the first one says why
        return _reason_text(payload[0], depth + 1) if payload else None
    if not isinstance(payload, dict) or depth >= _REASON_MAX_DEPTH:
        return None
    body = cast(dict[str, object], payload)
    text: str | None = None
    for key in _REASON_MESSAGE_KEYS:
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            text = value.strip()
            break
    if text is None:
        for key in _REASON_NESTED_KEYS:
            if key in body:
                text = _reason_text(body[key], depth + 1)
                if text:
                    break
    if not text:
        return None
    code = _reason_code(body)
    return f"{code}: {text}" if code and code not in text else text


def _strip_url_queries(text: str) -> str:
    """Remove the query string, fragment and userinfo of every absolute URL in the text: pre-signed parameters and credentials passed in the
    query are in the query string, and the ``https://TOKEN@host`` style of stuffing a token into the authority can only be stopped by clearing
    the whole part -- the generic redaction that follows only recognizes the ``user:password@`` form and can't mask a bare token without a colon.
    """

    def _replace(match: re.Match[str]) -> str:
        raw = match.group(0).rstrip(".,;:!?)]}\"'")
        trailing = match.group(0)[len(raw) :]
        try:
            stripped = str(httpx.URL(raw).copy_with(query=None, fragment=None, userinfo=b""))
        except (httpx.InvalidURL, ValueError, UnicodeError):
            stripped = "<url>"
        return stripped + trailing

    return _REASON_URL_RE.sub(_replace, text)


def redact_provider_text(value: object) -> str:
    """Redacted form of provider original text: first strip the query string of each URL, then mask credentials.

    Both layers are needed: ``redact_diagnostic_text`` only recognizes common credential parameter names, so vendor-private
    parameters on pre-signed URLs must be caught by stripping the whole query string; while credential echoes outside query
    strings are only recognized by the former.
    """
    if not isinstance(value, str):
        # Non-strings only appear in the recording fallback branch: there's no URL text to strip, so let the generic masker stringify it
        return redact_diagnostic_text(value)
    return redact_diagnostic_text(_strip_url_queries(value))


def is_provider_rejection(status_code: int) -> bool:
    """Whether this status code counts as "submit rejected upstream": deterministic 4xx, excluding the few that are transient and retryable.

    Independent of whether there's a summary -- the rejection itself decides the read side's copy and follow-up action (fix the input rather than retry).
    """
    return 400 <= status_code < 500 and not is_retryable_http_status(status_code, retry_not_found=False)


def provider_reason_summary(response: httpx.Response) -> str | None:
    """Distill an upstream deterministic 4xx response body into a redacted, truncated rejection reason summary; returns ``None`` if nothing usable.

    Only produced for 4xx: 5xx and transport errors say "upstream is unavailable right now", their bodies have no actionable
    info for the user, and merging them into the error message would only make a transient fault look like a definite rejection.

    Redaction has two layers: first remove each URL's query string (pre-signed parameters and query-passed credentials are
    there, same rule as ``_without_query``), then ``redact_diagnostic_text`` masks Authorization / Bearer / quoted secret
    values etc., sharing one set of rules with the log side.
    """
    if not is_provider_rejection(response.status_code):
        return None
    if response.status_code in _CREDENTIAL_STATUS_CODES:
        # The response body of an auth failure is about the credential itself, and upstream often echoes the whole key in the sentence; such rejection reasons
        # carry no actionable info beyond "the credential wasn't accepted", and that is already conveyed by the status code in the localized copy.
        return None
    try:
        body_text = response.text
    except httpx.ResponseNotRead:
        # Streaming response not yet aread: on the error path there's no readable body, and we don't send another request for it.
        return None
    try:
        payload: object = response.json()
    except ValueError:
        reason = body_text
    else:
        reason = _reason_text(payload)
    return summarize_provider_reason(reason)


def summarize_provider_reason(reason: object) -> str | None:
    """Redact the upstream rejection reason text, collapse whitespace and truncate; returns ``None`` if nothing usable.

    HTTP response bodies (:func:`provider_reason_summary`) and gRPC status details share the same rules.
    """
    if not reason:
        return None
    summary = " ".join(redact_provider_text(reason).split())
    if not summary:
        return None
    if len(summary) <= PROVIDER_REASON_MAX_CHARS:
        return summary
    return summary[: PROVIDER_REASON_MAX_CHARS - len(_PROVIDER_REASON_ELLIPSIS)] + _PROVIDER_REASON_ELLIPSIS


@dataclass(frozen=True)
class _Hop:
    """The target of one request and its accompanying credentials. On cross-origin hops the credentials are dropped entirely."""

    url: str
    headers: Mapping[str, str] | None
    params: Mapping[str, str] | None = None
    #: Credentials passed in the query. ``Location`` replaces the query string wholesale, so they must be re-attached on same-origin hops.
    auth_query: Mapping[str, str] | None = None

    def redirected_to(self, location: str, credential_origin: tuple[str, str, int | None]) -> _Hop:
        target = httpx.URL(self.url).join(location)
        if url_origin(str(target)) != credential_origin:
            return _Hop(str(target), None, None, None)
        # Same origin: credentials are still in scope. The original request's params are not replayed (the redirect target carries its own query string), but
        # query-passed credentials must be re-added -- otherwise a `/jobs` → `/jobs/` normalizing redirect would lose the api_key.
        # Merge them into the target URL's query string rather than via params: the latter replaces the whole string, wiping the parameters Location brought.
        if self.auth_query:
            target = target.copy_merge_params(dict(self.auth_query))
        return _Hop(str(target), self.headers, None, self.auth_query)


@dataclass(frozen=True)
class _Body:
    """The body of one request. When a redirect rewrites to GET or hops cross-origin it's dropped entirely; the three fields are never half-dropped."""

    json: object | None = None
    files: Mapping[str, Any] | None = None
    data: Mapping[str, Any] | None = None


async def request_with_scoped_credentials(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None,
    json: object | None,
    auth_query: Mapping[str, str] | None = None,
    files: Mapping[str, Any] | None = None,
    data: Mapping[str, Any] | None = None,
) -> httpx.Response:
    """Send a request and follow redirects hop by hop ourselves, dropping the credentials in ``headers`` when leaving this request's origin.

    httpx's ``follow_redirects`` only strips ``Authorization`` cross-origin; custom header names (``X-API-Key`` and the
    like) would be sent as is to the redirect target. Every request carrying a rendered auth section must go through here
    rather than relying on the client's automatic following.

    The credential scope is ``url``'s own origin, not some external base: the address the caller specified is where the
    credential goes, and what must be prevented is the server using ``Location`` to lead it elsewhere.

    Besides dropping credentials, cross-origin hops don't forward the request body either: 307 / 308 keep the method, but
    the body likewise stays within the credential scope. Same-origin hops are handled per :func:`_rewrites_to_get`, with
    307 / 308 resent as is.

    ``files`` / ``data`` are multipart bodies, mutually exclusive with ``json``; they're resent as is on same-origin hops, so
    ``files`` content must be bytes rather than file handles -- after a handle is read to the end, the second hop would send an empty body.
    """
    credential_origin = url_origin(url)
    # The first hop's auth.query is already on the url, so params aren't added again; they're only re-added on same-origin hops.
    hop = _Hop(url, headers, None, auth_query)
    current_method = method.upper()
    body = _Body(json, files, data)
    for _ in range(_MAX_REDIRECTS + 1):
        response = await client.request(
            current_method,
            hop.url,
            headers=hop.headers,
            params=hop.params,
            json=body.json,
            files=body.files,
            data=body.data,
            follow_redirects=False,
        )
        location = _redirect_location(response)
        if location is None:
            return response
        if _rewrites_to_get(response.status_code, current_method):
            current_method = "GET"
            body = _Body()
        hop = hop.redirected_to(location, credential_origin)
        if url_origin(hop.url) != credential_origin:
            body = _Body()
    raise RuntimeError(f"request exceeded {_MAX_REDIRECTS} redirects: {_without_query(url)}")


async def stream_to_file(
    client: httpx.AsyncClient,
    url: str,
    output_path: Path,
    *,
    max_bytes: int,
    # passed to httpx as the I/O timeout config, not an async cancellation deadline
    timeout: int = 120,  # noqa: ASYNC109 -- 转交 httpx 的 I/O 超时配置，非 async 取消 deadline
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, str] | None = None,
    credential_origin: tuple[str, str, int | None] | None = None,
    auth_query: Mapping[str, str] | None = None,
) -> None:
    """Stream the URL content into a local file, without retries -- retries are handled uniformly by :func:`with_artifact_retry`.

    When the body exceeds ``max_bytes`` it aborts and raises :class:`ArtifactTooLargeError`, leaving no fragment at the
    artifact path; for error responses only the first ``ERROR_BODY_MAX_BYTES`` bytes of the body are read. The outbound
    destination is constrained by the ``client`` passed in by the caller (see
    :func:`lib.backends.artifact_download_guard.artifact_http_client`).

    ``credential_origin`` gives the only origin the credentials in ``headers`` may be sent to. When given, redirects are
    followed hop by hop here, and ``headers`` are dropped entirely when hopping to another origin: httpx only strips
    ``Authorization`` cross-origin, while an endpoint definition's auth section can use any header name like ``X-API-Key``,
    and leaving it to ``follow_redirects`` would send those credentials as is to the redirect target (object storage / CDN).

    Only raw bytes are written, no faststart: this function runs within :func:`with_artifact_retry`'s wall-clock budget; the
    caller remuxes the video via :func:`faststart_video_artifact` after the retry returns.
    """

    async def _write(resp: httpx.Response) -> None:
        if resp.status_code >= 400:
            # Swap in a copy with the (truncated) body already read, so HTTPStatusError.response.text is usable
            resp = await buffered_error_response(resp)
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # The artifact URL's query string may be a signature or a query-passed credential -- neither should go into logs or task records.
            raise redacted_status_error(exc) from None
        await stream_body_to_file(resp, output_path, max_bytes=max_bytes)

    if credential_origin is None:
        async with client.stream("GET", url, timeout=timeout, headers=headers, params=params) as resp:
            await _write(resp)
        return

    hop = _Hop(url, headers, params, auth_query)
    for _ in range(_MAX_REDIRECTS + 1):
        async with client.stream(
            "GET",
            hop.url,
            timeout=timeout,
            headers=hop.headers,
            params=hop.params,
            follow_redirects=False,
        ) as resp:
            location = _redirect_location(resp)
            if location is None:
                # A 3xx without Location has nowhere to go: raise_for_status lets 3xx through, and writing directly would store the redirect
                # response body as the artifact. Raise and leave it to the retry budget.
                if resp.is_redirect:
                    raise RuntimeError(f"redirect without a Location header: {_without_query(hop.url)}")
                await _write(resp)
                return
        hop = hop.redirected_to(location, credential_origin)
    raise RuntimeError(f"artifact download exceeded {_MAX_REDIRECTS} redirects: {_without_query(url)}")


#: Wall-clock cap for artifact downloads. Termination is mainly the failure budget's job (10 consecutive + backoff capped at 60s, about 435s total);
#: this value only covers the case "connects every time, just slow". Video backends override it with `poll_timeout_seconds`;
#: image / audio backends lack that dimension and use this default.
ARTIFACT_DOWNLOAD_MAX_WAIT_SECONDS = 1800


async def with_artifact_retry[T](
    attempt: Callable[[], Awaitable[T]],
    *,
    label: str,
    retry_if: Callable[[Exception], bool] | None = should_retry_download,
    retryable_errors: tuple[type[Exception], ...] = BASE_RETRYABLE_ERRORS,
    max_wait: float = ARTIFACT_DOWNLOAD_MAX_WAIT_SECONDS,
) -> T:
    """Retry one artifact fetch with the budget shared with polling.

    Artifact download and polling are both "idempotent fetches after the provider task has been created", so they use the
    same termination conditions: terminal failure after ``VIDEO_POLL_MAX_CONSECUTIVE_FAILURES`` consecutive failures,
    exponential backoff capped at ``VIDEO_POLL_MAX_BACKOFF_SECONDS``, and ``Retry-After`` taking precedence when present.
    All backends (built-in video / image / audio and the declarative runtime) share this entry and the same download retry constants.

    HTTP-style backends use the default ``should_retry_download`` gated by status_code; SDK-style backends' download
    exceptions are not ``HTTPStatusError``, so they pass ``retry_if=None`` to fall back to ``retryable_errors``.
    """

    # Wrap the fetch result in a one-element tuple: `poll_with_retry` decides terminal state via is_done, while a fetch is a success as long as it
    # didn't raise; the result itself (None, empty bytes, etc.) takes no part in the decision.
    async def once() -> tuple[T]:
        return (await attempt(),)

    # The wall-clock cap wraps the whole retry: `poll_with_retry` only compares against max_wait after each poll_fn returns,
    # while a single fetch can itself take a long time to return (connects, just slow) -- exactly the case this cap covers.
    async with asyncio.timeout(max_wait):
        fetched = await poll_with_retry(
            poll_fn=once,
            is_done=lambda _fetched: True,
            is_failed=lambda _fetched: None,
            max_wait=max_wait,
            retryable_errors=retryable_errors,
            retry_if=retry_if,
            label=label,
        )
    return fetched[0]


async def faststart_video_artifact(output_path: Path) -> None:
    """When the artifact on disk is mp4 / mov / m4v, best-effort faststart (move moov before mdat) so the browser can start playing
    without downloading to the end of the file; if the bundled ffmpeg is unavailable or remuxing fails or times out, the original bytes are kept.

    Called after :func:`with_artifact_retry` returns, outside the download's wall-clock budget: the video backend budget is
    ``poll_timeout_seconds``, as low as 60 seconds, and if remuxing were cancelled at budget expiry, an artifact already
    downloaded successfully would be voided along with it and generation would fail. Remuxing has its own deadline and
    atomically replaces the artifact via a temp file; on failure the original file is unchanged.
    """
    if output_path.suffix.lower() in FASTSTART_SUFFIXES:
        # A downloaded video must continue to be committed; remuxing is still bounded by its internal subprocess deadline.
        await run_noninterruptible_async(ensure_faststart(output_path))


async def download_video(
    url: str,
    output_path: Path,
    *,
    label: str = "",
    # passed to httpx as the I/O timeout config, not an async cancellation deadline
    timeout: int = 120,  # noqa: ASYNC109 -- 转交 httpx 的 I/O 超时配置，非 async 取消 deadline
    retry_if: Callable[[Exception], bool] | None = should_retry_download,
    retryable_errors: tuple[type[Exception], ...] = BASE_RETRYABLE_ERRORS,
    max_wait: float = ARTIFACT_DOWNLOAD_MAX_WAIT_SECONDS,
) -> None:
    """Stream a video from a URL into a local file, with retries via the shared artifact download budget; best-effort faststart after writing."""

    async def attempt() -> None:
        async with artifact_http_client(follow_redirects=True) as http_client:
            await stream_to_file(http_client, url, output_path, max_bytes=VIDEO_ARTIFACT_MAX_BYTES, timeout=timeout)

    await with_artifact_retry(
        attempt, label=label, retry_if=retry_if, retryable_errors=retryable_errors, max_wait=max_wait
    )
    await faststart_video_artifact(output_path)


async def download_resumable_video(url: str, output_path: Path, *, label: str) -> None:
    """Download the video of a resumable task; when the budget is exhausted, convert to a stable failure that allows retrying the download.

    ``NonRetryableError`` (destination not allowed, over size cap) is raised as is: re-fetching wouldn't change the result.
    """
    try:
        await download_video(url, output_path, label=label)
    except NonRetryableError:
        raise
    except Exception as exc:
        raise ArtifactDownloadError(detail=str(exc)) from exc


@dataclass(frozen=True)
class ReferenceImageData:
    path: Path
    content: bytes
    mime: str

    def base64(self) -> str:
        return base64.b64encode(self.content).decode("ascii")

    def data_uri(self) -> str:
        return f"data:{self.mime};base64,{self.base64()}"

    def multipart(self) -> tuple[str, bytes, str]:
        return self.path.name, self.content, self.mime


def _read_reference_image(path: Path) -> ReferenceImageData:
    if not path.is_file():
        raise ValueError("expected an image file")
    content = path.read_bytes()
    mime = image_mime_from_bytes(content)
    if mime in {"image/heic", "image/heif"}:
        frame = subprocess.run(
            [
                ffmpeg_executable(),
                "-v",
                "error",
                "-xerror",
                "-i",
                "pipe:0",
                "-map",
                "0:v:0",
                "-f",
                "framemd5",
                "pipe:1",
            ],
            input=content,
            capture_output=True,
            check=True,
            timeout=30,
        )
        if not any(line and not line.startswith(b"#") for line in frame.stdout.splitlines()):
            raise ValueError("image contains no frame")
    else:
        try:
            with Image.open(io.BytesIO(content)) as image:
                image.load()
                for frame_index in range(1, getattr(image, "n_frames", 1)):
                    image.seek(frame_index)
                    image.load()
                mime = Image.MIME.get(image.format or "") or mime
        except Exception as exc:
            raise ValueError("invalid reference image") from exc
    return ReferenceImageData(path, content, mime or "application/octet-stream")


def _read_image_slots(
    slots: Iterable[tuple[str, str | Path, int]],
    model: str,
) -> list[ReferenceImageData]:
    from arcreel_market_core.video_backend_contract import VideoCapabilityError

    images: list[ReferenceImageData] = []
    failed: dict[str, list[str]] = {}
    for code, raw, index in slots:
        path = Path(raw or "")
        try:
            images.append(_read_reference_image(path))
        except (
            OSError,
            ValueError,
            SyntaxError,
            Image.DecompressionBombError,
            FfmpegUnavailableError,
            subprocess.SubprocessError,
        ):
            failed.setdefault(code, []).append(reference_image_name(path) or f"#{index}")
    if failed:
        code = next(iter(failed))
        names = ", ".join(name for group in failed.values() for name in group)
        if code == "image_reference_images_unreadable":
            raise ImageCapabilityError("image_reference_images_unreadable", model=model, names=names)
        if code == "video_start_image_unreadable":
            raise VideoCapabilityError("video_start_image_unreadable", model=model, name=names)
        if code == "video_end_image_unreadable":
            raise VideoCapabilityError("video_end_image_unreadable", model=model, name=names)
        raise VideoCapabilityError("video_reference_images_unreadable", model=model, names=names)
    return images


def read_reference_images(paths: Iterable[str | Path], model: str) -> list[ReferenceImageData]:
    """读取请求的全部图片，任一张缺失或解码失败就一次报告全部文件名。"""
    return _read_image_slots(
        (("image_reference_images_unreadable", path, index) for index, path in enumerate(paths, 1)),
        model,
    )


def read_video_images(
    request: VideoGenerationRequest,
    model: str,
    *,
    remote_indices: frozenset[int] = frozenset(),
) -> dict[Path, ReferenceImageData]:
    """读取将以内联素材提交的首尾帧与参考图；远端素材 URI 的槽位不读本地路径。"""
    return read_video_image_slots(
        request.start_image, request.end_image, request.reference_images or [], model, remote_indices=remote_indices
    )


def read_video_image_slots(
    start: Path | None,
    end: Path | None,
    references: Iterable[Path],
    model: str,
    *,
    remote_indices: frozenset[int] = frozenset(),
) -> dict[Path, ReferenceImageData]:
    slots = []
    if start is not None:
        slots.append(("video_start_image_unreadable", start, 1))
    if end is not None:
        slots.append(("video_end_image_unreadable", end, 1))
    slots.extend(
        ("video_reference_images_unreadable", path, index)
        for index, path in enumerate(references, 1)
        if index not in remote_indices
    )
    return {image.path: image for image in _read_image_slots(slots, model)}


def reference_audio_to_data_uri(path: Path, *, model: str, mime_types: Mapping[str, str]) -> str:
    """参考音频 → base64 data URI；格式不受支持或文件不可读一律抛错。

    音频与参考图都必须按声明顺序完整发送：prompt 里的「音频N」按 content 数组中音频条目的
    出现顺序编号，跳过一段会让其后所有编号整体前移，把某个角色的音色安到另一个角色头上
    ——错得无声无息，且照常扣费。

    ``mime_types`` 由各 backend 传入：同一个扩展名各家接受的 MIME 写法不一致（mp3 有
    ``audio/mp3`` 与 ``audio/mpeg`` 两种口径），合表会让其中一家收到没验证过的 MIME。
    """
    # Only video backends reach here; the deferred import lets image and audio backends use runtime support without loading the video contract.
    from arcreel_market_core.video_backend_contract import VideoCapabilityError

    mime = mime_types.get(path.suffix.lower())
    if mime is None:
        raise VideoCapabilityError(
            "video_reference_audio_format_unsupported",
            model=model,
            name=path.name,
            supported=", ".join(sorted(mime_types)),
        )
    try:
        return file_to_data_uri(path, mime)
    except OSError as exc:
        raise VideoCapabilityError("video_reference_audio_unreadable", model=model, names=path.name) from exc


async def notify_provider_response(request: VideoGenerationRequest, stage: ProviderResponseStage, body: object) -> None:
    """Send the provider response of an HTTP-style backend and its phase to the optional diagnostic callback.

    Recording is diagnostic data and takes no part in business parsing: write failures are only logged, so a generation
    already accepted by the provider (most likely already billed) doesn't fail because the diagnostic column can't be written.

    The response text is redacted once here: recordings are persisted and read back via the API, and upstream bodies may
    carry signed URLs or echo credentials in fields. Doing it in this function rather than at each call site means all
    recording points share the same redaction. The per-string rule is ``redact_provider_text``, the same as the rejection
    reason summary and failure logs: the generic masker only recognizes common credential parameter names, and
    vendor-private query parameters must be caught by stripping the whole query string.
    """
    await notify_provider_response_to(request.on_provider_response, stage, body, label=request.task_id)


async def notify_provider_response_to(
    sink: Callable[[ProviderResponseStage, object], Awaitable[None]] | None,
    stage: ProviderResponseStage,
    body: object,
    *,
    label: str | None = None,
) -> None:
    """Same as above, but only takes the callback itself: image requests have no ``task_id``, so the identifier has to be supplied by the caller."""
    if sink is None:
        return
    try:
        await sink(stage, sanitize_diagnostic_payload(body, redact_text=redact_provider_text))
    except Exception:
        logger.warning("failed to write provider response trace task_id=%s", label, exc_info=True)


def recording_poll[T](
    poll_fn: Callable[[], Awaitable[T]],
    request: VideoGenerationRequest,
    *,
    stage: ProviderResponseStage = "poll",
) -> Callable[[], Awaitable[T]]:
    """Wrap a poll or secondary fetch: record each provider response received, before status and error interpretation.

    Terminal failures are raised by the ``is_failed`` predicate inside :func:`poll_with_retry`, and HTTP error responses are
    raised by ``poll_fn`` itself; both happen before ``poll_with_retry`` returns. If recording were placed after polling,
    it would end up only on successful calls, leaving the failed calls that most need diagnosis empty.
    """

    async def once() -> T:
        try:
            body = await poll_fn()
        except httpx.HTTPStatusError as exc:
            await notify_provider_response(request, stage, _response_body_or_text(exc.response))
            raise
        await notify_provider_response(request, stage, body)
        return body

    return once


def resume_expiry_gate[T](
    poll_fn: Callable[[], Awaitable[T]],
    *,
    resume_job_id: str | None,
    provider: str,
) -> Callable[[], Awaitable[T]]:
    """Expiry gate for resume polling: an HTTP 404 when querying by job id turns into ``ResumeExpiredError``.

    :func:`should_retry_poll` retries a polling 404 as "just submitted, query side not ready"; a resumed task was submitted
    long ago, so 404 means it no longer exists on the provider side, and retrying would only exhaust the failure budget and
    end as an ordinary failure. When ``resume_job_id`` is None (new submit path) ``poll_fn`` is returned as is, and 404 is
    still handled by the retry predicate.

    Recording must be wrapped inside the gate, i.e. pass the product of :func:`recording_poll` as ``poll_fn``: the gate
    turns 404 into ResumeExpiredError, and wrapped outside it wouldn't see that response.
    """
    if resume_job_id is None:
        return poll_fn
    from arcreel_market_core.video_backend_contract import ResumeExpiredError

    async def gated() -> T:
        try:
            return await poll_fn()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise ResumeExpiredError(job_id=resume_job_id, provider=provider) from exc
            raise

    return gated


def _response_body_or_text(response: httpx.Response) -> object:
    """Response body: store the structure if it parses as JSON, otherwise the original text (truncation is handled uniformly at the recording boundary)."""
    try:
        return response.json()
    except ValueError:
        return response.text
