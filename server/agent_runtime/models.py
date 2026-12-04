"""Agent runtime data models."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from arcreel_catalog_core import REASONING_EFFORTS, ReasoningEffort

SessionStatus = Literal["idle", "running", "completed", "error", "interrupted", "closed"]
ContextUsageSource = Literal["sdk_context_usage", "main_turn_fallback"]


class ContextUsageSnapshot(BaseModel):
    """单一原子口径采集的会话上下文窗口用量快照。

    - ``sdk_context_usage``：会话空闲时整组取自 SDK ``get_context_usage()``。
    - ``main_turn_fallback``：运行中或 SDK 无返回时整组取自最近一次主对话 API 调用输入
      与同一模型上下文窗口（SDK ``contextWindow`` 优先，兜底目录条目 ``context_length``）。
      上限未知时 ``max_tokens`` 与 ``percentage`` 均为 ``None``，绝不伪造默认窗口。
    """

    source: ContextUsageSource
    model: str | None = None
    used_tokens: int = Field(ge=0)
    max_tokens: int | None = Field(default=None, gt=0)
    percentage: float | None = Field(default=None, ge=0.0, le=100.0)
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SubscriptionReady:
    """First event of the session message stream: a barrier marker that the subscription has been established
    atomically.

    After consuming this event the consumer can be sure the live broadcasts after it have no gap: the entry stream
    uses it as the boundary, first back-filling existing entries from the DB and then consuming live messages, with
    duplicates filtered by the seq threshold (identity comparison).
    """


@dataclass(frozen=True, slots=True)
class LiveMessage:
    """Live event of the session message stream: messages broadcast one by one after the subscription barrier."""

    message: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Heartbeat:
    """会话消息流的心跳事件：idle_timeout 内无消息时产出。

    消费方在其上执行存活自检（SSE 查断线、同步收集方查 deadline/会话状态），
    保证空闲期也有确定性的醒来时机（见 ADR-0046）。
    """


QueuedMessageState = Literal["queued", "unsent"]
"""排队消息的状态。``queued``：已交给 CLI，在 CLI 的队列里等待被并入一轮。``unsent``：CLI 退出时
仍在排队，没有被处理；只有用户点发送才重新交给 CLI，从不自动重发。"""

WithdrawalIntent = Literal["edit", "delete"]
"""用户撤回排队消息的意图：``edit`` 把内容退回输入框，``delete`` 直接丢弃。"""


@dataclass(slots=True)
class QueuedMessage:
    """Queued message: a user message handed to the CLI but not yet accepted into the conversation by the Agent (server
    in-memory state, cleaned up with the session).

    ``id`` is the uuid of the user entry after acceptance and does not change over the message's lifetime;
    ``cli_uuid`` is the message uuid carried when sent to the CLI, by which the CLI's ``command_lifecycle`` frames
    and user message replay identify this message.
    """

    entry: dict[str, Any]
    """被接纳时写入会话事件日志的用户条目。"""
    cli_uuid: str
    content: str | list[dict[str, Any]] = ""
    """送入 CLI 的消息内容。「未发送」消息重发、立即发送或被 CLI 丢弃后重排时，原样再送一次。"""
    client_key: str | None = None
    state: QueuedMessageState = "queued"
    withdrawal: WithdrawalIntent | Literal["send_now"] | None = None
    """用户要求撤回时的意图，``send_now`` 是立即发送：撤回后以 ``now`` 优先级重新送入。CLI 答复撤回失败后
    仍保留：CLI 随后若报 cancelled，按这个意图收尾。"""
    withdrawing: bool = False
    """撤回请求正在等待 CLI 答复。"""
    withdrawn: bool = False
    """已按用户撤回离开排队。"""
    id: str = field(init=False)

    def __post_init__(self) -> None:
        self.id = str(self.entry["uuid"])

    def to_payload(self) -> dict[str, Any]:
        """External shape: shared by the send response and the queued message event of the entry stream."""
        return {
            "id": self.id,
            "content": self.entry.get("content", []),
            "timestamp": self.entry.get("timestamp"),
            "state": self.state,
        }


SessionStreamEvent = SubscriptionReady | LiveMessage | Heartbeat
"""``SessionManager.stream_messages`` 产出的语义化事件。

订阅建立后先发 SubscriptionReady，再交错发送 LiveMessage / Heartbeat。
队列溢出或服务停机时以流结束通知重连，停机期间的新订阅直接结束。
"""


class SessionMeta(BaseModel):
    """Session metadata stored in database."""

    id: str
    project_name: str
    title: str = ""
    status: SessionStatus = "idle"
    superseded_by: str | None = None
    """非空表示本会话已被分支会话取代，值为新会话的 sdk_session_id。"""
    fork_parent_session_id: str | None = None
    """非空表示本会话由分叉产生，值为被分叉会话的 sdk_session_id。"""
    fork_anchor_uuid: str | None = None
    """分叉锚点在 transcript 域的 entry uuid，与 fork_parent_session_id 同时写入。"""
    credential_id: int | None = None
    """会话绑定的 Agent 凭证 ID；为空表示尚未初始化的旧会话或无保存凭证回退。"""
    model: str | None = None
    """会话当前主对话模型；为空表示沿用所绑凭证默认模型（或 CLI 默认）。"""
    reasoning_effort: ReasoningEffort | None = None
    """会话当前推理强度；为空表示默认（不传参）。"""
    credential_missing: bool = False
    """所引 ``credential_id`` 已从凭证表删除时为真，界面据此阻止发送并引导重选。"""
    reasoning_efforts_known: bool = False
    """当前会话主对话模型的推理强度支持集合在目录中是否已知。"""
    allowed_reasoning_efforts: list[ReasoningEffort] = Field(default_factory=lambda: list(REASONING_EFFORTS))
    """当前模型允许选择的显式推理强度档位；未知模型返回全部 6 档，明确不支持时为空。"""
    hide_reasoning_effort: bool = False
    """已知模型明确不支持显式推理强度（空集合）时为真，对话栏隐藏选择器。"""
    context_usage: ContextUsageSnapshot | None = None
    """会话最近一次采集并持久化的上下文窗口用量快照；未采集或切换/重置/分叉后为空。"""
    created_at: datetime
    updated_at: datetime
