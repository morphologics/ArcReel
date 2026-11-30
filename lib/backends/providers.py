"""Shared vocabulary of provider calls: provider name constants and call type / status / purpose.

Provider names are shared by image_backends / video_backends; call vocabulary (``CallType`` / ``CallStatus`` /
``CallPurpose``) is shared by the ledger layer, repositories and routes -- the status and purpose values of
``api_calls`` are defined only once here, and call sites no longer each write string literals.
"""

from enum import StrEnum
from typing import Literal

PROVIDER_GEMINI = "gemini"
PROVIDER_ARK = "ark"
PROVIDER_ARK_AGENT_PLAN = "ark-agent-plan"
PROVIDER_GROK = "grok"
PROVIDER_OPENAI = "openai"
PROVIDER_VIDU = "vidu"
PROVIDER_NEWAPI = "newapi"
PROVIDER_DASHSCOPE = "dashscope"
PROVIDER_MINIMAX = "minimax"
PROVIDER_KLING = "kling"
PROVIDER_AGNES = "agnes"
PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_OPENROUTER = "openrouter"
CUSTOM_PROVIDER_PREFIX = "custom-"


def is_custom_provider(provider_id: str) -> bool:
    """判断是否为自定义供应商的 provider_id。"""
    return provider_id.startswith(CUSTOM_PROVIDER_PREFIX)


def parse_provider_id(provider_id: str) -> int:
    """从 'custom-3' 格式的 provider_id 提取数据库 ID。

    Raises:
        ValueError: 如果格式不正确
    """
    return int(provider_id.removeprefix(CUSTOM_PROVIDER_PREFIX))


CallType = Literal["image", "video", "text", "audio"]
CALL_TYPE_IMAGE: CallType = "image"
CALL_TYPE_VIDEO: CallType = "video"
CALL_TYPE_TEXT: CallType = "text"
CALL_TYPE_AUDIO: CallType = "audio"


class CallStatus(StrEnum):
    """一次供应商调用的状态。与任务状态是两套词汇，互不取用。

    ``cancelled`` 是用户放弃的调用（零费用），与 ``failed`` 分开，免得取消污染失败率。
    """

    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    CANCELLED = "cancelled"


class CallPurpose(StrEnum):
    """一次供应商调用被发起的原因（GLOSSARY.md「来源（purpose）」词条的七个取值）。

    生成任务经 ``api_calls.task_id`` 回指它服务的任务，其余六个是无任务的调用各自的来源。
    """

    SCRIPT_GENERATION = "script_generation"
    EPISODE_PLANNING = "episode_planning"
    PROJECT_OVERVIEW = "project_overview"
    STYLE_ANALYSIS = "style_analysis"
    ASSISTANT_SESSION = "assistant_session"
    ENDPOINT_TRIAL = "endpoint_trial"
    GENERATION_TASK = "generation_task"


def require_provider_pair(kind: str, backend: object | None, provider_id: str | None) -> None:
    """Construction-time pairing invariant: a media/text backend and its resolution-layer registry provider_id must be both present or both absent.

    The ledger provider always comes from the resolution-layer provider_id (single source of truth); the backend only
    handles the generation call and log/error context. Missing either is an assembly error: backend present without
    provider_id → the ledger loses its identity source; provider_id present without backend → the lane is declared but has
    no usable backend. It is caught once here, with no per-call checks and no exemption list.
    """
    if (backend is None) != (provider_id is None):
        raise ValueError(
            f"{kind} backend and provider_id must be provided together: "
            f"backend={'set' if backend is not None else 'None'}, provider_id={provider_id!r}"
        )


_VIDEO_AUDIO_ALWAYS_BILLED_PROVIDERS = frozenset({"gemini-aistudio"})


def video_audio_always_billed(provider_id: str | None) -> bool:
    """该 provider 是否无视请求值恒按含音档出账。

    AI Studio 与 Vertex 共用 Veo 通道，但只有 AI Studio 恒按有声档计费。
    """
    return provider_id is not None and provider_id in _VIDEO_AUDIO_ALWAYS_BILLED_PROVIDERS
