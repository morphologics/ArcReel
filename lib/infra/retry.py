"""Generic retry decorator with exponential backoff and random jitter.

Independent of any specific provider SDK, reusable by all backends.
Providers can inject their own retryable exception types via the retryable_errors parameter,
or implement fine-grained conditional retry via the retry_if predicate.
Exception types inheriting NonRetryableError are never retried, regardless of message text pattern matching.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import random
import time
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol

logger = logging.getLogger(__name__)

BASE_RETRYABLE_ERRORS: tuple[type[Exception], ...] = (
    ConnectionError,
    TimeoutError,
)


class NonRetryableError(RuntimeError):
    """Marker base class: exceptions of this type are never retried.

    should_retry's string pattern matching (RETRYABLE_STATUS_PATTERNS) compares substrings; if an exception message
    happens to carry a numeric detail (e.g. token count, line number) whose decimal text contains substrings like
    "429"/"500", it would be misjudged as transient and retried -- resending a request that will surely reproduce the
    same error is pointless. Exception types that need absolute non-retryable semantics should inherit this class,
    short-circuiting before pattern matching.
    """


# String pattern matching: covers transient errors whose exception type is not in the list (case-insensitive)
RETRYABLE_STATUS_PATTERNS = (
    "429",
    "resource_exhausted",
    "500",
    "502",
    "503",
    "504",
    "internalservererror",
    "internal server error",
    "serviceunavailable",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "timed out",
    "timeout",
)

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BACKOFF_SECONDS: tuple[int, ...] = (2, 4, 8)


class AsyncClock(Protocol):
    """Explicit seam for async waiting and monotonic timing."""

    def monotonic(self) -> float: ...

    async def sleep(self, delay: float) -> None: ...


class SystemClock:
    """Production default clock."""

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, delay: float) -> None:
        await asyncio.sleep(delay)


_SYSTEM_CLOCK = SystemClock()

# Clock used when ``clock`` is not passed explicitly. Per contextvars semantics it only applies to the binding context
# and tasks and ``to_thread`` threads derived from it afterwards; other contexts in the same process still use the system clock.
_bound_clock: ContextVar[AsyncClock | None] = ContextVar("lib_infra_retry_bound_clock", default=None)


def resolve_clock(clock: AsyncClock | None) -> AsyncClock:
    """Clock for waiters: explicit argument first, then the clock bound to the current context, finally the system clock."""
    if clock is not None:
        return clock
    bound = _bound_clock.get()
    return bound if bound is not None else _SYSTEM_CLOCK


@contextmanager
def bind_clock(clock: AsyncClock) -> Generator[None]:
    """Within the current context, route retry and polling waits that don't pass ``clock`` explicitly through ``clock``.

    For cases where the waiter is buried deep in the call chain and the ``clock`` parameter can't be passed down layer
    by layer. The binding only applies to the current context and tasks derived during the binding, and the original value
    is restored on exit; module-level state like ``time`` / ``asyncio`` is not touched.
    """
    token = _bound_clock.set(clock)
    try:
        yield
    finally:
        _bound_clock.reset(token)


def should_retry(exc: Exception, retryable_errors: tuple[type[Exception], ...]) -> bool:
    """Decide whether an exception should be retried."""
    if isinstance(exc, NonRetryableError):
        return False
    if isinstance(exc, retryable_errors):
        return True
    error_lower = str(exc).lower()
    return any(pattern in error_lower for pattern in RETRYABLE_STATUS_PATTERNS)


def with_retry_async(
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff_seconds: tuple[int, ...] = DEFAULT_BACKOFF_SECONDS,
    retryable_errors: tuple[type[Exception], ...] = BASE_RETRYABLE_ERRORS,
    retry_if: Callable[[Exception], bool] | None = None,
    clock: AsyncClock | None = None,
    jitter: Callable[[float, float], float] | None = None,
):
    """Compatibility shell of the async retry decorator; waiting logic is delegated to ``retry_async``.

    The equivalent explicit entry is ``retry_async(operation, clock=..., jitter=...)``: the decorator fixes clock and
    jitter at definition time, so callers can't replace them per call site; the explicit entry has no such limit.

    When retry_if is given, that predicate replaces the default should_retry for retry decisions,
    letting callers control precisely which exceptions are retried (e.g. only specific HTTP status codes).
    """

    predicate = retry_if if retry_if is not None else lambda e: should_retry(e, retryable_errors)

    def decorator(func):
        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            if max_attempts <= 0:
                raise RuntimeError(f"with_retry_async: max_attempts={max_attempts}; no attempt was made")
            return await retry_async(
                lambda: func(*args, **kwargs),
                max_attempts=max_attempts,
                backoff_seconds=backoff_seconds,
                retry_if=predicate,
                clock=clock,
                jitter=jitter,
            )

        return wrapper

    return decorator


async def retry_async[T](
    operation: Callable[[], Awaitable[T]],
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff_seconds: tuple[int, ...] = DEFAULT_BACKOFF_SECONDS,
    retryable_errors: tuple[type[Exception], ...] = BASE_RETRYABLE_ERRORS,
    retry_if: Callable[[Exception], bool] | None = None,
    clock: AsyncClock | None = None,
    jitter: Callable[[float, float], float] | None = None,
) -> T:
    """Run a retryable async operation, allowing explicit injection of clock and random jitter.

    Without ``clock``, the clock bound to the current context is taken via ``resolve_clock``, defaulting to the system clock.
    """
    active_clock = resolve_clock(clock)
    predicate = retry_if if retry_if is not None else lambda e: should_retry(e, retryable_errors)

    for attempt in range(max_attempts):
        try:
            return await operation()
        except Exception as exc:
            is_last = attempt >= max_attempts - 1
            if is_last or isinstance(exc, NonRetryableError) or not predicate(exc):
                raise
            wait_time = _compute_wait(attempt, backoff_seconds, jitter=jitter)
            logger.warning("API call error: %s - %s", type(exc).__name__, str(exc)[:200])
            logger.warning("Retry %d/%d in %.1f seconds...", attempt + 1, max_attempts - 1, wait_time)
            await active_clock.sleep(wait_time)

    raise RuntimeError(f"retry_async: max_attempts={max_attempts}; no attempt was made")


def _compute_wait(
    attempt: int,
    backoff_seconds: tuple[int, ...],
    *,
    jitter: Callable[[float, float], float] | None = None,
) -> float:
    """Compute the wait time of retry number attempt (with random jitter)."""
    backoff_idx = min(attempt, len(backoff_seconds) - 1)
    uniform = jitter if jitter is not None else random.uniform
    return backoff_seconds[backoff_idx] + uniform(0, 2)
