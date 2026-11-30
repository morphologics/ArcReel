"""KlingBackendBase — shared scaffolding base class for Kling image/video backends.

Consolidates the assembly repeated verbatim in the two media backend classes: auth headers, ``__init__`` credential
dispatch + base_url normalization + common field assignment, and the HTTP retry skeleton of submit/poll. Per-medium
differences (endpoint paths, payload building, capability projection, image's decoupled ``api_model_name``, video's
subpaths/resume/download) are left to subclasses as overridable methods / constructor parameters.

The JWT crypto primitives are shared in ``lib.backends.kling_shared`` (``KlingJWTManager`` / ``kling_bearer_headers`` /
``resolve_kling_*`` / ``KLING_BASE_URL``); this base class only assembles them into backend scaffolding; the submit/poll
helpers reuse ``lib.backends.backend_runtime`` (``submit_post`` / ``poll_with_retry`` and retry predicates).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import ClassVar

import httpx

from arcreel_market_core.video_backend_contract import VideoGenerationRequest
from lib.backends.backend_runtime import (
    VIDEO_POLL_INTERVAL_SECONDS,
    poll_with_retry,
    should_retry_poll,
    should_retry_submit,
    submit_post,
)
from lib.backends.http_status_errors import raise_for_status_redacted
from lib.backends.kling_shared import (
    KLING_BASE_URL,
    KlingJWTManager,
    extract_kling_task_id,
    is_kling_task_terminal,
    kling_bearer_headers,
    kling_task_failure_reason,
    kling_task_status,
    resolve_kling_api_key,
    resolve_kling_jwt_credentials,
)
from lib.backends.providers import PROVIDER_KLING
from lib.backends.transport_layer import TransportLayer
from lib.config.url_utils import normalize_base_url
from lib.infra.retry import (
    DEFAULT_BACKOFF_SECONDS,
    DEFAULT_MAX_ATTEMPTS,
    with_retry_async,
)

logger = logging.getLogger(__name__)


class KlingBackendBase:
    """Shared base class for Kling backends (dual-mode JWT / Bearer auth, async submit-poll skeleton).

    Dual mode:
    - ``auth_mode="jwt"`` (built-in provider): takes access_key + secret_key, uses ``KlingJWTManager``, checks expiry
      before each HTTP call and re-signs on demand when <60s from expiry -- async rendering may outlive a single token.
    - ``auth_mode="bearer"`` (custom endpoint): takes a static api_key + base_url, bypassing the JWT manager.

    Subclasses pass ``model`` (already defaulted to their own ``DEFAULT_MODEL``) via ``super().__init__``, then do the
    per-medium tail assembly (image's ``api_model_name`` and static capability set, video's capability lookup).
    """

    # Media noun for progress logs (the Chinese words for "image" / "video"), declared by subclasses; only used in operator logs, no effect on behaviour.
    _media_label: ClassVar[str] = ""

    def __init__(
        self,
        *,
        auth_mode: str,
        access_key: str | None,
        secret_key: str | None,
        api_key: str | None,
        model: str,
        base_url: str | None,
        http_timeout: float,
        transport_layer: TransportLayer | None = None,
    ) -> None:
        self._auth_mode = auth_mode
        self._model = model
        self._base_url = (normalize_base_url(base_url) or KLING_BASE_URL).rstrip("/")
        self._http_timeout = http_timeout
        self._transport_layer = transport_layer

        if auth_mode == "jwt":
            ak, sk = resolve_kling_jwt_credentials(access_key, secret_key)
            self._jwt: KlingJWTManager | None = KlingJWTManager(ak, sk)
            self._static_api_key: str | None = None
        elif auth_mode == "bearer":
            self._jwt = None
            self._static_api_key = resolve_kling_api_key(api_key)
        else:
            raise ValueError(f"Unknown Kling auth_mode: {auth_mode}")

    @property
    def name(self) -> str:
        return PROVIDER_KLING

    @property
    def model(self) -> str:
        return self._model

    def _headers(self) -> dict[str, str]:
        """Auth headers: in jwt mode each call triggers an expiry check + on-demand re-signing; bearer mode uses the static key."""
        if self._jwt is not None:
            return self._jwt.auth_headers()
        assert self._static_api_key is not None
        return kling_bearer_headers(self._static_api_key)

    def _task_id_from(self, submit_payload: dict) -> str:
        return extract_kling_task_id(submit_payload)

    def _task_status(self, payload: dict) -> str | None:
        return kling_task_status(payload)

    def _is_terminal(self, payload: dict) -> bool:
        return is_kling_task_terminal(payload)

    def _failure_reason(self, payload: dict) -> str | None:
        return kling_task_failure_reason(payload)

    @with_retry_async(
        max_attempts=DEFAULT_MAX_ATTEMPTS,
        backoff_seconds=DEFAULT_BACKOFF_SECONDS,
        retry_if=should_retry_submit,
    )
    async def _submit_task(
        self,
        client: httpx.AsyncClient,
        endpoint_path: str,
        payload: dict,
        request: VideoGenerationRequest | None = None,
    ) -> str:
        # Non-idempotent "create task + bill" POST: submit_post turns ambiguous transport errors into a terminal AmbiguousSubmitError,
        # avoiding duplicate tasks + double billing on retry; >=400 raises HTTPStatusError for should_retry_submit to route by status code.
        # ``request`` is only passed by the video backend (the image backend doesn't record provider responses).
        resp = await submit_post(
            lambda: client.post(
                f"{self._base_url}/{endpoint_path}",
                json=payload,
                headers=self._headers(),
            ),
            provider=PROVIDER_KLING,
            request=request,
        )
        return self._task_id_from(resp.json())

    async def _poll_query(self, client: httpx.AsyncClient, endpoint_path: str, *, base_url: str | None = None) -> dict:
        """Query task status; ``base_url`` defaults to the currently configured domain, and is passed by the caller when resume replays the submit domain."""
        resp = await client.get(
            f"{(base_url or self._base_url).rstrip('/')}/{endpoint_path}",
            headers=self._headers(),
        )
        raise_for_status_redacted(resp)
        return resp.json()

    async def _poll_until_terminal(
        self,
        poll_fn: Callable[[], Awaitable[dict]],
        *,
        max_wait: float,
        poll_interval: float = VIDEO_POLL_INTERVAL_SECONDS,
    ) -> dict:
        """Poll to a terminal state (succeed/failed): reuses base.poll_with_retry, injecting the Kling terminal/failure/retry predicates."""
        return await poll_with_retry(
            poll_fn=poll_fn,
            is_done=self._is_terminal,
            is_failed=self._failure_reason,
            poll_interval=poll_interval,
            max_wait=max_wait,
            retry_if=should_retry_poll,
            label="Kling",
            on_progress=lambda v, elapsed: logger.info(
                "Kling %s generating... status=%s elapsed=%ds",
                self._media_label,
                self._task_status(v),
                int(elapsed),
            ),
        )
