"""
Gemini shared utility module

Non-GeminiClient utilities extracted from gemini_client.py, reused by image_backends / video_backends / providers /
media_generator and other modules to avoid circular dependencies.

Contains:
- VERTEX_SCOPES — Vertex AI OAuth scopes
- RETRYABLE_ERRORS — Gemini-specific retryable error types (extending BASE_RETRYABLE_ERRORS)
- RateLimiter — multi-model sliding-window rate limiter
- _rate_limiter_limits_from_env / get_shared_rate_limiter / refresh_shared_rate_limiter
- with_retry_async — generic retry decorator re-exported from lib.infra.retry
- gemini_http_options — http_options for the AI Studio client (base_url and transport injection)



- VERTEX_SCOPES — Vertex AI OAuth scopes
- _rate_limiter_limits_from_env / get_shared_rate_limiter / refresh_shared_rate_limiter
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from typing import TYPE_CHECKING

import httpx

from lib.backends.transport_layer import TransportLayer, layer_async_client, layer_sync_client
from lib.infra.retry import BASE_RETRYABLE_ERRORS, with_retry_async

if TYPE_CHECKING:
    from google.genai.types import HttpOptions, HttpOptionsDict

__all__ = [
    "BASE_RETRYABLE_ERRORS",
    "GEMINI_DEFAULT_IMAGE_MODEL",
    "GEMINI_DEFAULT_VIDEO_MODEL",
    "RETRYABLE_ERRORS",
    "VERTEX_SCOPES",
    "RateLimiter",
    "get_shared_rate_limiter",
    "refresh_shared_rate_limiter",
    "with_retry_async",
]

logger = logging.getLogger(__name__)

# OAuth scopes required by the Vertex AI service account (shared constant, reused by gemini_client / video_backends / providers)
VERTEX_SCOPES = [
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/generative-language",
]

RETRYABLE_ERRORS: tuple[type[Exception], ...] = BASE_RETRYABLE_ERRORS

try:
    from google import genai

    RETRYABLE_ERRORS = (
        *RETRYABLE_ERRORS,
        genai.errors.ClientError,
        genai.errors.ServerError,
    )
except ImportError:
    logger.debug("google.genai is not installed, skipping its retryable errors and keeping the base set")


class RateLimiter:
    """
    Multi-model sliding-window rate limiter
    """

    def __init__(self, limits_dict: dict[str, int] | None = None, *, request_gap: float = 3.1):
        """
        Args:
            limits_dict: {model_name: rpm} dict. E.g. {"gemini-3-pro-image": 20}
            request_gap: minimum request interval (seconds), default 3.1

        Args:
        """
        self.limits = limits_dict or {}
        self.request_gap = request_gap
        # Stores request timestamps: {model_name: deque([timestamp1, timestamp2, ...])}
        self.request_logs: dict[str, deque] = {}
        self.lock = threading.Lock()

    def acquire(self, model_name: str):
        """
        Block until a token is obtained
        """
        if model_name not in self.limits:
            return

        limit = self.limits[model_name]
        if limit <= 0:
            return

        with self.lock:
            if model_name not in self.request_logs:
                self.request_logs[model_name] = deque()

            log = self.request_logs[model_name]

            while True:
                now = time.time()

                while log and now - log[0] > 60:
                    log.popleft()

                # Enforce a request interval (user requires > 3s)
                # Even after getting a token, ensure at least 3s since the last request
                # Get the latest request time (possibly just written by another thread)
                min_gap = self.request_gap
                if log:
                    last_request = log[-1]
                    gap = time.time() - last_request
                    if gap < min_gap:
                        time.sleep(min_gap - gap)
                        continue

                if len(log) < limit:
                    log.append(time.time())
                    return

                # Limit reached, compute the wait time
                # Wait until the earliest record expires
                wait_time = 60 - (now - log[0]) + 0.1
                if wait_time > 0:
                    time.sleep(wait_time)

    async def acquire_async(self, model_name: str):
        """
        Asynchronously block until a token is obtained
        """
        if model_name not in self.limits:
            return

        limit = self.limits[model_name]
        if limit <= 0:
            return

        while True:
            with self.lock:
                now = time.time()

                if model_name not in self.request_logs:
                    self.request_logs[model_name] = deque()

                log = self.request_logs[model_name]

                while log and now - log[0] > 60:
                    log.popleft()

                min_gap = self.request_gap
                wait_needed = 0
                if log:
                    last_request = log[-1]
                    gap = now - last_request
                    if gap < min_gap:
                        wait_needed = min_gap - gap

                if len(log) >= limit:
                    wait_needed = max(wait_needed, 60 - (now - log[0]) + 0.1)

                if wait_needed == 0 and len(log) < limit:
                    log.append(now)
                    return

            if wait_needed > 0:
                await asyncio.sleep(wait_needed)
            else:
                await asyncio.sleep(0.1)


GEMINI_DEFAULT_IMAGE_MODEL = "gemini-nano-banana-2.1"
GEMINI_DEFAULT_VIDEO_MODEL = "veo-3.1-fast-generate-001"


def resolve_gemini_api_key(api_key: str | None = None) -> str:
    if api_key is None or not api_key.strip():
        raise ValueError("Enter the Gemini API Key on the settings page")
    return api_key.strip()


def gemini_http_options(
    base_url: str | None, transport_layer: TransportLayer | None
) -> HttpOptions | HttpOptionsDict | None:
    """http_options for the AI Studio client; when nothing is injected it only carries a non-empty ``base_url``.

    The injected ``transport_layer`` is layered on both the sync and async httpx channels. The async channel must be passed
    to the SDK explicitly: without ``httpx_async_client``, in environments with aiohttp installed async requests go through
    aiohttp and the injected layer can't see them. The SDK does not close externally passed clients.
    """
    if transport_layer is None:
        return {"base_url": base_url} if base_url else None
    from google.genai.types import HttpOptions

    return HttpOptions(
        base_url=base_url or None,
        httpx_client=layer_sync_client(httpx.Client(follow_redirects=True), transport_layer),
        httpx_async_client=layer_async_client(httpx.AsyncClient(follow_redirects=True), transport_layer),
    )


_shared_rate_limiter: RateLimiter | None = None
_shared_rate_limiter_lock = threading.Lock()


def _rate_limiter_limits_from_env(
    *,
    image_rpm: int | None = None,
    video_rpm: int | None = None,
    image_model: str | None = None,
    video_model: str | None = None,
) -> dict[str, int]:
    if image_rpm is None:
        image_rpm = 15
    if video_rpm is None:
        video_rpm = 10
    image_models = (GEMINI_DEFAULT_IMAGE_MODEL, "gemini-3.1-flash-image") if image_model is None else (image_model,)
    if video_model is None:
        video_model = GEMINI_DEFAULT_VIDEO_MODEL

    limits: dict[str, int] = {}
    if image_rpm > 0:
        limits.update(dict.fromkeys(image_models, image_rpm))
    if video_rpm > 0:
        limits[video_model] = video_rpm
    return limits


def get_shared_rate_limiter(
    *,
    image_rpm: int | None = None,
    video_rpm: int | None = None,
    image_model: str | None = None,
    video_model: str | None = None,
    request_gap: float | None = None,
) -> RateLimiter:
    """
    Get the in-process shared RateLimiter

    On the first call an instance is created from the arguments or environment variables; later calls return the same instance.

    - image_rpm / video_rpm: requests-per-minute limits (read from environment variables when None)
    - request_gap: minimum request interval (read from env var GEMINI_REQUEST_GAP when None, default 3.1)
    """
    global _shared_rate_limiter
    with _shared_rate_limiter_lock:
        if _shared_rate_limiter is not None:
            return _shared_rate_limiter

        limits = _rate_limiter_limits_from_env(
            image_rpm=image_rpm,
            video_rpm=video_rpm,
            image_model=image_model,
            video_model=video_model,
        )
        if request_gap is None:
            request_gap = 3.1
        _shared_rate_limiter = RateLimiter(limits, request_gap=request_gap)
        return _shared_rate_limiter


def refresh_shared_rate_limiter(
    *,
    image_rpm: int | None = None,
    video_rpm: int | None = None,
    image_model: str | None = None,
    video_model: str | None = None,
    request_gap: float | None = None,
) -> RateLimiter:
    """
    Refresh the process-wide shared RateLimiter in-place.

    Updates model keys and request_gap. Parameters default to env vars when None.
    """
    limiter = get_shared_rate_limiter()
    new_limits = _rate_limiter_limits_from_env(
        image_rpm=image_rpm,
        video_rpm=video_rpm,
        image_model=image_model,
        video_model=video_model,
    )

    with limiter.lock:
        limiter.limits = new_limits
        if request_gap is not None:
            limiter.request_gap = request_gap

    return limiter
