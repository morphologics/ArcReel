"""Encode task execution exceptions into the persisted ``error_message``.

The two task execution paths, regular execution (``GenerationWorker._process_task``) and resume
(``VideoResumeRunner.run``), catch the same set of exceptions and share this encoding, so the same handling doesn't
drift into two copies. Encoding primitives and read-side rendering: see ``lib.generation.task_failure``.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from arcreel_market_core.video_backend_contract import VideoCapabilityError
from lib.asset_library.generation_inputs import ProviderAssetLinkUnavailableError
from lib.backends.grok_shared import grpc_rejection
from lib.backends.http_status_errors import (
    AmbiguousGatewaySubmitError,
    ArtifactDownloadError,
    ProviderRejectedError,
    TextWaitTimeout,
)
from lib.backends.image_backends.base import ImageCapabilityError, ImageOutputFormatError, ImageOutputMissingError
from lib.backends.provider_assets import ProviderInputImageRejectedError
from lib.backends.text_backends.reasoning import UnsupportedReasoningEffortError
from lib.billing.call_failure import CallErrorCode, classify_call_failure
from lib.catalog.errors import ModelNotInCatalogError
from lib.config.resolver import ImageBucketCapabilityError, NoAvailableProviderError, VideoBucketCapabilityError
from lib.custom_provider.comfyui.failures import ComfyuiError
from lib.custom_provider.declarative_backend import DeclarativeRuntimeError
from lib.generation.task_failure import encode_failure
from lib.generation.video_request_facts import VideoRequestFactsError
from lib.infra.api_errors import ApiError
from lib.references.reference_compression import ReferencePayloadFloorError
from lib.script.reference_video.execution_checkpoint import ReferenceExecutionIdentityError
from lib.script.reference_video.request_projection import ReferenceProjectionBlockedError
from lib.script.script_editor import ScriptEditError

logger = logging.getLogger(__name__)


def encode_task_failure_message(exc: Exception) -> str:
    """已知拒绝走 code/params；数据库异常隐去 SQL 与参数，其余异常沿用 str(exc)。

    落库只存机器码，本地化文案由读侧按 ``Accept-Language`` 渲染——worker 后台无 request
    上下文，在这里渲染会把任务的失败原因锁死成单一语言。
    """
    if is_database_failure(exc):
        return encode_failure("internal_server_error")
    if isinstance(exc, NoAvailableProviderError):
        return _try_encode_failure(f"{exc.media_type}_default_model_not_set", {"media_type": exc.media_type}) or str(
            exc
        )
    if isinstance(exc, ScriptEditError):
        # If it cannot be encoded fall back to the generic script_edit_error, keeping the "it was a script edit failure" level of information.
        return _try_encode_failure(exc.key, exc.params) or encode_failure("script_edit_error")
    if isinstance(exc, ApiError):
        return _try_encode_failure(exc.key, exc.params) or str(exc)
    if isinstance(exc, ProviderRejectedError):
        # Deterministic upstream 4xx: status code and redacted summary each take one parameter. The summary is upstream's
        # original text and does not go into the translation template -- the read side shows it as is from a separate field in
        # error_params, and only the outer wording changes with Accept-Language. When the summary is absent only the status code
        # is stored: the rejection itself must still be structured, so the read side has localised text and FIX_INPUT.
        params: dict[str, Any] = {"status": exc.response.status_code}
        if exc.provider_reason:
            params["provider_reason"] = exc.provider_reason
        return _try_encode_failure("provider_rejected", params) or str(exc)
    if (rejection := grpc_rejection(exc)) is not None:
        # Deterministic rejections on the gRPC channel (xAI) are encoded the same as HTTP 4xx: the debug representation of AioRpcError is not stored.
        status, reason = rejection
        grpc_params: dict[str, Any] = {"status": status}
        if reason:
            grpc_params["provider_reason"] = reason
        return _try_encode_failure("provider_rejected", grpc_params) or str(exc)
    if isinstance(
        exc,
        AmbiguousGatewaySubmitError
        | ArtifactDownloadError
        | TextWaitTimeout
        | ImageCapabilityError
        | ImageOutputMissingError
        | ImageOutputFormatError
        | VideoCapabilityError
        | ReferencePayloadFloorError
        | ImageBucketCapabilityError
        | UnsupportedReasoningEffortError
        | ModelNotInCatalogError
        | VideoBucketCapabilityError
        | ReferenceProjectionBlockedError
        | VideoRequestFactsError
        | ReferenceExecutionIdentityError
        | DeclarativeRuntimeError
        | ComfyuiError
        | ProviderAssetLinkUnavailableError
        | ProviderInputImageRejectedError,
    ):
        # Structured execution rejections have no generic fallback code to fall back to, so fall back to str(exc) (i.e. the code
        # itself) -- unstructured text is passed through as is on the read side, so the reason is not lost.
        return _try_encode_failure(exc.code, exc.params) or str(exc)
    return str(exc)


def is_database_failure(exc: BaseException) -> bool:
    """沿异常包装链识别数据库失败，避免 SQL 与绑定参数进入任务信息。"""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, SQLAlchemyError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def is_provider_refusal(exc: BaseException) -> bool:
    """Whether the provider truly rejected the content or inputs of this request: resending as is would only be rejected the same way; the input should change.

    Same criterion as :func:`encode_task_failure_message` storing ``provider_rejected`` (deterministic 4xx on the httpx
    channel, deterministic rejections on gRPC), plus content policy codes in the upstream error body (same criterion as the
    accounting layer's ``content_policy``). Judged layer by layer along the ``__cause__`` chain: callers often wrap the SDK
    exception before raising. All other exceptions don't count as rejection.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, ProviderRejectedError) or grpc_rejection(current) is not None:
            return True
        seen.add(id(current))
        current = current.__cause__
    return classify_call_failure(exc).error_code == CallErrorCode.CONTENT_POLICY


def _try_encode_failure(code: str, params: dict[str, Any]) -> str | None:
    """Structurally encode the failure reason; return None if it cannot be encoded, for the caller to degrade.

    An encoding exception must never interrupt mark_task_failed, otherwise the task would be stuck in running.
    """
    try:
        return encode_failure(code, **params)
    except KeyError:
        # code not registered in FAILURE_CODE_KEYS -- the two lists are kept in sync by convention, not runtime validation.
        logger.warning("Failure code not registered in FAILURE_CODE_KEYS, falling back to the generic failure reason: code=%s", code)
    except (TypeError, ValueError, RecursionError):
        # params cannot be JSON-serialised (TypeError: key types even default=str cannot convert;
        # ValueError: json.dumps's default check_circular detected a circular reference;
        # RecursionError: containers nested too deep, and default=str doesn't handle the container itself).
        logger.warning("Failure params could not be serialized, falling back to the generic failure reason: code=%s", code)
    return None
