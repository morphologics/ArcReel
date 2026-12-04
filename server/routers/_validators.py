"""Shared validation functions, reused by several routers."""

from __future__ import annotations

from collections.abc import Mapping

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from lib.backends.text_backends.reasoning import UnsupportedReasoningEffortError, validate_reasoning_effort
from lib.catalog import query as catalog
from lib.catalog.errors import ModelNotInCatalogError
from lib.config.model_setting_keys import MODEL_SETTING_MEDIA_TYPES
from lib.config.registry import PROVIDER_REGISTRY
from lib.config.resolver import (
    ConfigResolver,
    ProviderModel,
    TextTierKey,
    VideoBucketCapabilityError,
    VideoGenerationType,
    resolve_text_reasoning_effort_value,
    split_provider_model_pair,
)
from lib.infra.api_errors import BadRequestError, UnprocessableError


def split_video_backend_query(video_backend: str) -> tuple[str, str]:
    """把能力查询的 ``video_backend`` 查询参数拆成 ``(provider_id, model_id)``。

    只接受 ``provider/model``：裸 provider 不按目录推荐补模型（docs/adr/0099），与解析链同口径。拆不出两段时抛
    ``BadRequestError``（``video_backend_malformed``）。
    """
    provider_id, _, model_id = video_backend.partition("/")
    if not provider_id or not model_id:
        raise BadRequestError("video_backend_malformed", value=video_backend)
    return provider_id, model_id


def reject_retired_query_params(request: Request, *names: str) -> None:
    """Removed query parameters are rejected as unknown fields (422), the same shape as rejection by ``extra="forbid"``
    on the request body.
    """

    errors = [
        {
            "type": "extra_forbidden",
            "loc": ("query", name),
            "msg": "Extra inputs are not permitted",
            "input": request.query_params[name],
        }
        for name in names
        if name in request.query_params
    ]
    if errors:
        raise RequestValidationError(errors)


async def require_video_bucket_capability(
    project: dict, generation_type: VideoGenerationType, payload: dict | None = None
) -> None:
    """Pre-check for video generation entry points: resolve the global + project config by task type bucket and pass
    the resolution gate (``docs/adr/0054``).

    When the resolved model lacks the capability the bucket needs, or the config references something no longer
    available (model deleted / capability changed / provider deleted), raises ``BadRequestError`` (localized to 400
    by the app-level handler), so the user sees the repair guidance at the submit entry point instead of an async
    failure in the task panel. A referenced model not in the provider's list (``ModelNotInCatalogError``) is in the
    same category and is raised as is, with its app-level handler returning a 400 asking to reselect the model. At
    execution time the worker still checks independently through the same resolution gate, so a stale pre-check does
    not let execution through. Other resolution failures (such as no provider configured) keep the existing behavior
    and are left for the worker to surface in the task panel.
    """
    from lib.db import async_session_factory
    from lib.video_runtime.resolution import VideoRuntime

    try:
        # ``payload`` may carry a model chosen for this request, checked by the same gate
        await VideoRuntime(ConfigResolver(async_session_factory)).read_bucket(project, generation_type, payload=payload)
    except VideoBucketCapabilityError as exc:
        raise BadRequestError(exc.code, **exc.params) from exc
    except ModelNotInCatalogError:
        raise
    except ValueError:
        # Other resolution failures such as no provider configured: let it be enqueued and the worker surfaces it in
        # the task panel (consistent with the existing behavior of the image / video generation entry points;
        # non-capability failures are not upgraded to submit-time rejections)
        return


async def require_audio_switch_supported(project: dict, generation_type: VideoGenerationType) -> None:
    """Pre-check for video generation entry points: a model whose final cut always has sound does not accept a "turn
    off audio" config.

    Such a model has no audio track switch to send on this execution path (audio track shape ``always_on``), so the
    turn-off intent cannot reach the provider, yet it would make the orchestration layer drop all voice constraints
    along the silent path -- the user would get a final cut with sound that lost its voice constraints. Rejecting
    explicitly at the submit entry point and explaining the repair path is more useful than letting the request run
    with an intent that cannot be fulfilled.

    The settings UI already disables the switch by the same criterion; this covers projects whose existing config
    already stores "off". The criterion comes from
    :func:`server.services.tasks.video_caps.resolve_audio_switch_conflict`, the same source as the Agent enqueue
    path; resolution failures are always let through (same rule as :func:`require_video_bucket_capability`), not
    upgrading config resolution problems to submit-time rejections.
    """
    from server.services.tasks.video_caps import resolve_audio_switch_conflict

    conflict = await resolve_audio_switch_conflict(project, generation_type)
    if conflict is None:
        return
    provider_id, model_id = conflict
    raise BadRequestError("video_audio_switch_not_supported", provider=provider_id, model=model_id)


def validate_backend_value(value: str, field_name: str) -> None:
    """校验 ``provider/model`` 格式的 backend 字段值。

    只接受 ``provider/model`` 完整形态，provider 部分须是规范 provider id（``PROVIDER_REGISTRY`` 的 key 或 ``custom-`` 前缀）。legacy provider 名
    （``gemini``/``aistudio``/``vertex``/``seedance``）一律拒绝——它们是待清除的历史数据，由一次性项目迁移
    转为规范 id 后即不再被接受（见 ``docs/adr/0001``）。

    额外校验模型目录内登记模型的 ``media_type`` 与 ``field_name``（经 ``MODEL_SETTING_MEDIA_TYPES``）期望的
    一致（如 text 档位字段不接受 video 模型）；只对模型目录内登记的内置模型判定，目录外
    （自定义供应商等）无逐模型能力事实，放行交由供应商 API 把关，不做猜测。

    Raises:
        BadRequestError: 格式不合法、provider 不在注册表中、为 legacy 名、或 media_type 不匹配。
            字段名只进诊断信息，不进面向使用者的摘要。
    """
    if "/" not in value:
        raise BadRequestError("invalid_backend_format").with_diagnostic(f"field: {field_name}")
    provider_id, model_id = value.split("/", 1)
    if provider_id not in PROVIDER_REGISTRY and not provider_id.startswith("custom-"):
        raise BadRequestError("unknown_provider", value=provider_id).with_diagnostic(f"field: {field_name}")
    expected_media_type = MODEL_SETTING_MEDIA_TYPES.get(field_name)
    if expected_media_type is not None:
        model_info = catalog.get_model(provider_id, model_id)
        if model_info is not None and model_info.media_type != expected_media_type:
            raise BadRequestError(
                "backend_media_type_mismatch",
                provider=provider_id,
                model=model_id,
                expected=expected_media_type,
                actual=model_info.media_type,
            ).with_diagnostic(f"field: {field_name}")


def _effective_text_pair(
    settings: Mapping[str, str],
    project: Mapping[str, object] | None,
    tier: TextTierKey,
) -> ProviderModel | None:
    tier_key = f"text_backend_{tier}"
    candidates: list[object] = []
    if project is not None:
        candidates.extend([project.get(tier_key), project.get("default_text_backend")])
    candidates.extend([settings.get(tier_key), settings.get("default_text_backend")])
    for raw in candidates:
        pair = split_provider_model_pair(raw)
        if pair is not None:
            return ProviderModel(*pair)
    return None


async def validate_text_tier_reasoning_efforts(
    session: AsyncSession,
    *,
    settings: Mapping[str, str],
    project: Mapping[str, object] | None = None,
    tiers: tuple[TextTierKey, ...] = ("simple", "complex"),
) -> None:
    """Validate the effective reasoning effort of global / project text-task levels by the unified capability evaluation; refused with 422 when known unsupported or not expressible by the endpoint."""
    from lib.db import async_session_factory
    from lib.video_runtime.text import inspect_text_model_capabilities

    resolver = ConfigResolver(async_session_factory, _bound_session=session)
    for tier in tiers:
        try:
            effort = resolve_text_reasoning_effort_value(project, settings, tier)
        except ValueError as exc:
            key = f"text_reasoning_effort_{tier}"
            value = (project or {}).get(key) or settings.get(key)
            raise UnprocessableError("reasoning_effort_invalid", value=value) from exc
        if effort is None:
            continue
        selected = _effective_text_pair(settings, project, tier)
        try:
            caps = await inspect_text_model_capabilities(resolver, selected, allow_default_fallback=True)
            validate_reasoning_effort(
                effort,
                endpoint=caps.endpoint,
                snapshot=caps.snapshot,
                provider=caps.provider_id,
                model=caps.model_id,
            )
        except UnsupportedReasoningEffortError as exc:
            raise UnprocessableError(exc.code, **exc.params) from exc
        except ModelNotInCatalogError:
            raise
        except ValueError:
            continue
