"""
Grok (xAI) shared utility module

Reused by text_backends / image_backends / video_backends.

Contains:
- create_grok_client — xAI AsyncClient factory (created lazily, see LazyGrokClient)
- grok_should_retry — gRPC-aware retry predicate
- grpc_rejection — converts gRPC deterministic rejections into an HTTP status code and rejection reason summary
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from lib.infra.retry import BASE_RETRYABLE_ERRORS, should_retry

_GRPC_RETRYABLE_CODES: set | None = None
# gRPC deterministic rejection → equivalent HTTP status code (per gRPC's official HTTP mapping). Retrying is useless until the input or credential changes.
_GRPC_REJECTION_STATUS: dict | None = None

try:
    import grpc

    _GRPC_RETRYABLE_CODES = {
        grpc.StatusCode.UNAVAILABLE,
        grpc.StatusCode.DEADLINE_EXCEEDED,
        grpc.StatusCode.RESOURCE_EXHAUSTED,
        grpc.StatusCode.ABORTED,
    }
    _GRPC_REJECTION_STATUS = {
        grpc.StatusCode.INVALID_ARGUMENT: 400,
        grpc.StatusCode.FAILED_PRECONDITION: 400,
        grpc.StatusCode.OUT_OF_RANGE: 400,
        grpc.StatusCode.UNAUTHENTICATED: 401,
        grpc.StatusCode.PERMISSION_DENIED: 403,
        grpc.StatusCode.NOT_FOUND: 404,
    }
except ImportError:
    pass  # grpc is optional; fall back to pattern-based retry below

if TYPE_CHECKING:
    import xai_sdk
    from xai_sdk.aio import chat, image, video


def grok_should_retry(exc: Exception) -> bool:
    """Grok-specific retry predicate: exact match on gRPC transient status codes, otherwise fall back to default pattern matching."""
    if _GRPC_RETRYABLE_CODES is not None:
        try:
            from grpc.aio import AioRpcError

            if isinstance(exc, AioRpcError):
                return exc.code() in _GRPC_RETRYABLE_CODES
        except ImportError:
            pass  # grpc available at module level but aio submodule missing; fall through
    return should_retry(exc, BASE_RETRYABLE_ERRORS)


def grpc_rejection(exc: BaseException) -> tuple[int, str | None] | None:
    """Equivalent HTTP status code and redacted rejection reason summary of a gRPC deterministic rejection; ``None`` if it's not such a rejection.

    ``str()`` of ``AioRpcError`` is the whole debug representation (``<AioRpcError of RPC that terminated with …>``),
    unreadable to users if put directly into the task failure reason. After conversion the persisting side encodes it in
    structured form as ``provider_rejected``. Details of authentication failures are about the credential itself and, as
    with HTTP 401, are not passed through.
    """
    if _GRPC_REJECTION_STATUS is None:
        return None
    try:
        from grpc.aio import AioRpcError
    except ImportError:
        return None
    if not isinstance(exc, AioRpcError):
        return None
    status = _GRPC_REJECTION_STATUS.get(exc.code())
    if status is None:
        return None
    if status == 401:
        return status, None
    from lib.backends.backend_runtime import summarize_provider_reason

    return status, summarize_provider_reason(exc.details())


def resolve_grok_api_key(api_key: str | None = None) -> str:
    if api_key is None or not api_key.strip():
        raise ValueError("Enter the xAI API Key on the settings page")
    return api_key.strip()


class LazyGrokClient:
    """Lazy wrapper of xAI AsyncClient: the SDK client is only created on first access to chat / image / video.

    ``xai_sdk.AsyncClient`` creates the grpc.aio channel at construction, requiring an event loop in the current thread;
    but built-in backends are constructed in an ``asyncio.to_thread`` worker thread (see
    ``lib.backends.backend_assembly.assembler``). Backends only access these three sub-clients in async generation methods,
    which run on the event loop thread, so the channel is bound to the event loop actually using it. The API Key is
    validated at construction, so a missing key still errors immediately.
    """

    def __init__(self, *, api_key: str | None, disable_retries: bool = False) -> None:
        self._disable_retries = disable_retries
        self._api_key = resolve_grok_api_key(api_key)
        self._sdk_client: xai_sdk.AsyncClient | None = None

    def _sdk(self) -> xai_sdk.AsyncClient:
        if self._sdk_client is None:
            import xai_sdk

            self._sdk_client = xai_sdk.AsyncClient(
                api_key=self._api_key, channel_options=[("grpc.enable_retries", 0)] if self._disable_retries else None
            )
        return self._sdk_client

    async def wait_connected(self) -> None:
        await self._sdk()._api_channel.channel_ready()

    @property
    def chat(self) -> chat.Client:
        return self._sdk().chat

    @property
    def image(self) -> image.Client:
        return self._sdk().image

    @property
    def video(self) -> video.Client:
        return self._sdk().video


def create_grok_client(*, api_key: str | None = None, disable_retries: bool = False) -> LazyGrokClient:
    """Create the xAI client with unified validation and construction; the SDK client is deferred to first use, so backends can be constructed in any thread."""
    return LazyGrokClient(api_key=api_key, disable_retries=disable_retries)
