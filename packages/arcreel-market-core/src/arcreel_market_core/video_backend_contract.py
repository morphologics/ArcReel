"""Contract for the video invocation channel: capability declarations, requests and results, provider task states, and the channel protocol.

This module depends only on the standard library, so any module can import it at no cost. It ships in this
package with the endpoint-definition validator: save-time validation and value resolution for declarative
definitions need the provider task states, the reference audio mode, and the audio capability checks. Runtime
support (submit and poll, retry decisions, download and persist, persisting the provider task id) lives on the
ArcReel application side in `lib.backends.backend_runtime`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol

# Default for ``VideoGenerationRequest.poll_timeout_seconds``, and also the default for the app-side user-configurable polling timeout.
DEFAULT_VIDEO_POLL_TIMEOUT_SECONDS = 3600

ProviderResponseStage = Literal["submit", "poll", "result"]


class ResumeExpiredError(RuntimeError):
    """The provider-side job has expired or was not found. Restart self-healing cannot resume it, so it must go through mark_failed.

    The worker `finally` block checks ``isinstance(exc, ResumeExpiredError)`` and prefixes error_message
    with ``[resume_expired]`` (agent-facing, exempt from i18n) so ops analysis can see it.
    """

    def __init__(self, *, job_id: str, provider: str, message: str = "") -> None:
        self.job_id = job_id
        self.provider = provider
        super().__init__(message or f"resume job {job_id} expired or not found on provider {provider}")


class ResumeEndpointChangedError(RuntimeError):
    """The endpoint at submit time differs from the model row's current endpoint, so resuming must fail explicitly.

    The endpoint determines the protocol, so changing it amounts to changing the backend. Polling a job created under
    the old protocol with a backend for the new one would misread the response and mark a remote job that is still
    running (and still billed) as failed. This is where ADR 0054 ("resuming under a changed identity must raise an
    explicit error") lands on the endpoint dimension: it only blocks resumes that were already submitted and hold a
    job_id; queued tasks that were never submitted are submitted to the new endpoint as usual. Only custom providers
    have this dimension.
    """

    def __init__(self, *, job_id: str, provider: str, submitted_endpoint: str, current_endpoint: str) -> None:
        self.job_id = job_id
        self.provider = provider
        self.submitted_endpoint = submitted_endpoint
        self.current_endpoint = current_endpoint
        super().__init__(
            f"resume job {job_id} was submitted via endpoint {submitted_endpoint} on provider {provider}, "
            f"but the model row now points to {current_endpoint}"
        )


IMAGE_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


class ProviderJobStatus(StrEnum):
    """Canonical buckets for provider async task states.

    ``EXPIRED`` is separate from ``FAILED``: the OpenAI / NewAPI paths use it to branch on the generate / resume
    context and raise ``RuntimeError`` / ``ResumeExpiredError``; the latter drives the worker's ``[resume_expired]``
    prefix and the "do not attempt restart self-healing again" decision. Folding it into failed would silently
    swallow that branch. Endpoints without expiry semantics (such as genre C ``/v2/video/generations``) fold it
    themselves on top of these buckets.
    """

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    EXPIRED = "expired"


TERMINAL_PROVIDER_STATUSES: frozenset[ProviderJobStatus] = frozenset(
    {ProviderJobStatus.SUCCEEDED, ProviderJobStatus.FAILED, ProviderJobStatus.EXPIRED}
)

# Cross-vendor status synonym table (looked up after lowercase + strip). When an OpenAI-compatible proxy gateway forwards
# a non-native model, it passes the underlying vendor's status string through unchanged. If a backend only recognizes the
# literals in its own vendor's docs, a task that is already ready is treated as "still running" and polled all the way to
# max_wait: the user sees a timeout failure, while the provider has already produced and billed the result.
_PROVIDER_STATUS_SYNONYMS: dict[str, ProviderJobStatus] = {
    "completed": ProviderJobStatus.SUCCEEDED,
    "succeeded": ProviderJobStatus.SUCCEEDED,
    "succeed": ProviderJobStatus.SUCCEEDED,
    "success": ProviderJobStatus.SUCCEEDED,
    "failed": ProviderJobStatus.FAILED,
    "fail": ProviderJobStatus.FAILED,
    "error": ProviderJobStatus.FAILED,
    "canceled": ProviderJobStatus.FAILED,
    "cancelled": ProviderJobStatus.FAILED,
    "expired": ProviderJobStatus.EXPIRED,
    "generating": ProviderJobStatus.RUNNING,
    "in_progress": ProviderJobStatus.RUNNING,
    "running": ProviderJobStatus.RUNNING,
    "processing": ProviderJobStatus.RUNNING,
    "queued": ProviderJobStatus.QUEUED,
    "queueing": ProviderJobStatus.QUEUED,
    "preparing": ProviderJobStatus.QUEUED,
    "submitted": ProviderJobStatus.QUEUED,
    "pending": ProviderJobStatus.QUEUED,
    "created": ProviderJobStatus.QUEUED,
}


def normalize_provider_status(raw: object) -> ProviderJobStatus:
    """Maps any provider status value to a canonical bucket (case and leading/trailing whitespace are ignored).

    An unregistered status string is always treated as ``RUNNING`` so polling continues: treating an unknown string
    as terminal would make a gateway that returns a non-standard in-progress status (such as ``NOT_START``)
    trigger "download of a task that is not ready". The same applies to non-strings (missing field / None).
    """
    if not isinstance(raw, str):
        return ProviderJobStatus.RUNNING
    return _PROVIDER_STATUS_SYNONYMS.get(raw.strip().lower(), ProviderJobStatus.RUNNING)


class VideoCapabilityError(RuntimeError):
    """Video backend capability mismatch (e.g. duration vs supported_durations).

    Symmetric with ImageCapabilityError: it carries no localized string, only a stable code plus context params.
    The routing layer renders it directly with _t(code, **params), while the worker stores code + params in
    task.error_message, and the text is rendered on the read side per Accept-Language.
    """

    def __init__(self, code: str, **params) -> None:
        self.code = code
        self.params = params
        super().__init__(code)


class ReferenceAudioMode(StrEnum):
    """Transport form in which a backend accepts reference audio.

    ``DIRECT`` means the audio file is sent directly with the generation request and the model clones the voice from
    it (Seedance 2.0's ``role: reference_audio`` content entry, Wan2.7 r2v's ``reference_voice`` attached to a
    reference material item). ``NONE`` means the backend has no voice input channel; a request with audio hard-fails
    at ``gate_video_request`` instead of being silently dropped.
    """

    NONE = "none"
    DIRECT = "direct"


class VideoAudioMode(StrEnum):
    """成片音轨与音轨开关的兼容三态视图。

    完整事实由 ``VideoAudioFacts`` 表达：无声模型可以挂在可下发开关的端点上，三态视图
    把这一组合显示为 ``ALWAYS_OFF``，不能据此反推端点没有开关。

    ``CONTROLLABLE`` 表示请求携带音轨开关，用户的开/关意图能抵达供应商；``ALWAYS_ON`` 表示
    成片按有声处理而请求里没有开关可下发（关闭意图无法下发）；``ALWAYS_OFF`` 表示该路径不产
    音轨、也没有开关（开启意图必然落空）。

    与 ``reference_audio_mode`` 是两回事：后者描述**输入**通道（能否给模型一段音色参考），本
    枚举描述**输出**音轨。取值与前端 ``VideoAudioControl`` 字面量一一对应，两侧不各自归并。
    """

    CONTROLLABLE = "controllable"
    ALWAYS_ON = "always_on"
    ALWAYS_OFF = "always_off"

    @property
    def has_audio_track(self) -> bool:
        """成片是否有声：确定的无声信号之外默认有声。"""
        return self is not VideoAudioMode.ALWAYS_OFF

    @property
    def audio_switch_controllable(self) -> bool:
        """调用端点是否能下发音轨开关，与模型是否有声分别求值。"""
        return self is VideoAudioMode.CONTROLLABLE

    def output_audio(self, requested: bool) -> bool:
        """用户意图与两项能力共同决定的成片音轨，供执行和计量共用。"""
        return VideoAudioFacts(self.has_audio_track, self.audio_switch_controllable).output_audio(requested)


@dataclass(frozen=True)
class VideoAudioFacts:
    """音轨的独立事实：模型是否产出音轨，以及调用端点是否下发开关。"""

    has_audio_track: bool
    audio_switch_controllable: bool

    @property
    def mode(self) -> VideoAudioMode:
        """兼容已有 API 的三态视图；无声模型不显示可用开关，但保留端点事实。"""
        if not self.has_audio_track:
            return VideoAudioMode.ALWAYS_OFF
        return VideoAudioMode.CONTROLLABLE if self.audio_switch_controllable else VideoAudioMode.ALWAYS_ON

    def output_audio(self, requested: bool) -> bool:
        return self.has_audio_track and (requested or not self.audio_switch_controllable)


def audio_capability_pair_is_coherent(*, mode: object, count: int | None) -> bool:
    """音频两维的合并后不变式：声明支持音色输入就必须给出正的段数上限。

    两维各自合法、合起来无意义的组合只有这一种（``direct`` ⊕ 上限 0）：自定义供应商的稀疏覆盖
    只写其中一维就能凑出——覆盖 ``reference_audio_mode=direct`` 而不动系统判定的 0，或反过来把
    ``max_reference_audio_count`` 压成 0 而模式仍是系统判定的 ``direct``；声明式定义则可以两维
    直接写成这个组合。反向组合（``none`` ⊕ 正上限）不算违约：模式为 ``none`` 时上限本就不参与
    判定，且"关掉音色输入"是正当意图，判违约反会把用户明确关掉的能力顶回开启。段数上限为 ``None``
    （两侧都没有声明段数，见 ``VideoCapabilities``）同样不算违约：不限段数，超出由上游拒绝。

    不修正这组的后果是 ``gate_video_request`` 先过模式判定、再撞上限 0，把"该模型不支持参考
    音频"报成"最多支持 0 段参考音频"——用户按提示去减角色数量，减到零段也过不了。

    三处消费方共用此判定，不得各写一份：自定义供应商的写入侧
    （``server/routers/custom_providers.py``）、能力合成侧
    （``lib/custom_provider/capabilities.py``）与声明式定义的保存期校验器
    （``arcreel_market_core/endpoint_definition/validator.py``）。
    """
    return mode in {ReferenceAudioMode.NONE, ReferenceAudioMode.NONE.value} or count is None or count > 0


# Video execution path (task type bucket): ``i2v`` covers text-to-video and first-frame image-to-video, ``r2v`` is reference-to-video.
# Same vocabulary as ``lib.config.resolver.VideoGenerationType``, declared once per layer because of the layered contract (config is the
# lowest layer and backends must not import it in reverse); the guard in
# ``tests/unit/lib/backends/video_backends/test_video_backend_capabilities.py`` locks the values to be identical.
VideoRoute = Literal["i2v", "r2v"]


@dataclass
class VideoCapabilities:
    """Declares what a video backend supports.

    ``text_to_video`` 表示不带任何图片素材的纯文生视频请求是否可用。默认 True 保持既有
    backend 的兼容语义；必须带图的 model 显式声明 False。

    ``first_frame`` / ``last_frame`` 描述图生视频路径的首帧与尾帧槽位。
    ``max_reference_images`` 描述参考生视频路径：后端接受 ``reference_images`` 请求字段
    的数量上限，``0`` 即不接受参考图（调用通道的声明里表示没有实现这条路径），``None`` 表示接受
    但没有声明数量上限（不另设布尔位——两份声明会漂移出「称支持但上限为 0」这类自相矛盾的状态）。
    调用通道只声明它实现了什么、一次能承载多少（通道事实）；模型接受什么输入、能接受多少记在模型
    条目上，生效能力是两侧共同约束的结果（ArcReel 的 ``lib.backends.video_capabilities``，
    docs/adr/0104），在生效能力里 ``None`` 即两侧都没有声明的「未收录」。两条路径是否可叠加（同一请求同时带首帧与参考图）因后端而异，
    不是统一契约：部分后端拒绝叠加（如 Agnes 抛 ``VideoCapabilityError``），部分静默叠加
    （如 v2 中转、Grok、Sora 首帧与参考共享单槽）。调用方不应假设某种统一行为，需按具体
    后端核实。

    ``audio_track`` / ``reference_route_audio_track`` 描述**成片音轨**（有无音轨、开关是否可
    控）的兼容视图：是否下发开关来自调用端点，是否有声来自模型覆盖或确定的端点无声信号，
    无声信号缺席时默认有声。完整的两项事实由 ``VideoAudioFacts`` 表达，枚举只供兼容读取。
    两条执行路径各声明一次，与 ``first_frame`` / ``max_reference_images`` 把两条
    路径摊平进同一个对象同构：``reference_route_audio_track`` 为 None 表示参考生视频路径与
    ``audio_track`` 同形（绝大多数 backend 如此），非 None 时表示该路径的请求形态另有一套音轨
    行为（可灵 v3-omni 的多图主体子路径原生 schema 不含音轨开关，故该路径恒无声）。默认取
    ``CONTROLLABLE``——未声明即「无信号不收紧」，不把能力不明的 model 谎报成开关失效。
    取值请走 :meth:`audio_track_for_route`，不要直接读字段，否则每个调用方都要重写一遍
    「参考生视频优先」的合并规则。

    ``reference_audio_mode`` / ``max_reference_audio_count`` 描述参考音频路径，与参考图
    同构：模式非 ``NONE`` 时后端接受 ``reference_audio_files`` 请求字段，段数受上限约束，
    上限为 ``None`` 表示没有声明段数。上限按 backend 各自的供应商约束声明，不取各家交集。

    ``reference_audio_per_image``：音频是否必须逐段挂在某个具体的参考素材项上（如 wan2.7-r2v
    的 ``reference_voice`` 字段），而非作为独立的音色输入通道（如 Seedance 2.0 的
    ``role: reference_audio`` content 条目）。为 True 时调用方须随 ``reference_audio_files``
    一并提供 ``VideoGenerationRequest.reference_audio_targets``，显式声明每段音频对应哪个
    参考素材项，不能假设两个列表天然同序——参考音频的编排顺序是台词 speaker 首现顺序，
    参考图的编排顺序是 mention 首现顺序，两者独立派生，位置对齐纯属巧合。

    ``max_reference_audio_total_seconds``：多段参考音频叠加的总时长上限（None = 该后端未声明
    聚合约束，仅按 ``max_reference_audio_count`` 卡段数）。段数上限推不出总时长——两段各处于
    单段合法区间的音频，合计仍可能超出供应商总时长上限，故需独立声明。判定需要读音频元数据，
    调用方在 :func:`lib.backends.video_frame_slots.gate_video_request` 前置探测好总时长再传入。

    ``max_prompt_chars``：提示词字符数上限（None = 该后端未声明约束）。声明的是**该 model 无论
    走哪条端点都成立**的上限——部分供应商按端点各设更窄的值（如 Vidu 的参考生视频端点），那层
    收窄留在 backend 组装期按实际端点 fail-loud，不塞进这个无端点上下文的静态声明里。计量口径
    为字符数（中英文同权），与各家文档一致。超限的典型失败模式是静默截断而非报错：供应商照常
    扣费、成片与意图不符、用户无从知情，正是 :func:`lib.backends.video_frame_slots.gate_video_request`
    要在付费前堵住的降级。

    ``first_frame_ratio_adaptive_only``：该模型的首帧（image-to-video）任务是否只接受
    "adaptive" 比例。声明为 True 时，:func:`lib.backends.video_frame_slots.resolve_first_frame_aspect_ratio`
    把带首帧的生成请求的 ``VideoGenerationRequest.aspect_ratio`` 改写为字面量 ``"adaptive"``；
    不带首帧的请求（纯文生 / 仅参考图）与续接已发起 job 的 resume 路径不受影响。该字面量是供应商
    侧的取值，只对认得它的 backend 有意义，故本位只由这类 backend 声明——别处（如
    :func:`arcreel_market_core.aspect_size.parse_aspect_ratio`）解析不了它，会按非法值回退默认比例。

    「首帧在场时用户比例不适用」这一情形另有 backend 各自的表达方式：dashscope 与 vidu 在
    payload 组装期直接不下发 ratio（上游忽略或拒收）。三者形状相近而取值策略不同（省略 vs 改写
    为 adaptive），未收敛到同一开关；本位表达的是"改写为 adaptive"这一支。

    用户的比例意图仍完整作用于分镜图生成——首帧图本就按该比例生成，"跟随首帧"与用户所选比例
    等价；改写只影响视频请求实际下发的值，不改调用方持有的原始 ``aspect_ratio``（记账、版本
    元数据沿用后者）。
    """

    text_to_video: bool = True
    first_frame: bool = True
    last_frame: bool = False
    max_reference_images: int | None = 0
    reference_audio_mode: ReferenceAudioMode = ReferenceAudioMode.NONE
    max_reference_audio_count: int | None = 0
    max_reference_audio_total_seconds: float | None = None
    reference_audio_per_image: bool = False
    max_prompt_chars: int | None = None
    first_frame_ratio_adaptive_only: bool = False
    audio_track: VideoAudioMode = VideoAudioMode.CONTROLLABLE
    reference_route_audio_track: VideoAudioMode | None = None

    def audio_track_for_route(self, route: VideoRoute) -> VideoAudioMode:
        """Actual shape of the final-cut audio track on this execution path.

        When the reference-to-video path is not declared separately it follows ``audio_track``. Two paths having the same
        shape is the norm, and repeating the declaration per backend would only add a copy that can drift.
        """
        if route == "r2v" and self.reference_route_audio_track is not None:
            return self.reference_route_audio_track
        return self.audio_track


@dataclass(kw_only=True)
class VideoGenerationRequest:
    """Generic video generation request. Each backend ignores fields it does not support."""

    prompt: str
    output_path: Path
    aspect_ratio: str = "9:16"
    duration_seconds: int = 5
    resolution: str | None = None
    start_image: Path | None = None
    end_image: Path | None = None  # For first_last mode
    reference_images: list[Path] | None = None  # For multi-reference mode
    reference_image_asset_uris: list[str | None] | None = None
    # Reference audio (voice cloning). List order is the contract for referring to "audio N" in the prompt: the orchestration layer builds the
    # reference text in this order and the backend sends in the same order, so neither side may reorder or skip. Which character
    # maps to which audio segment is not part of the request; the binding is expressed in the prompt text, since no provider API has a structured "character-audio" field.
    reference_audio_files: list[Path] | None = None
    # Read only by backends whose ``VideoCapabilities.reference_audio_per_image`` is True (such as wan2.7-r2v):
    # same length and order as ``reference_audio_files``; item i is the (0-based) index into
    # ``reference_images`` that this audio segment belongs to. When None, such backends fall back to positional alignment, used only for
    # callers that were not filled in by the orchestration layer (such as hand-written tests). Reference audio and reference images derive their order
    # independently, so positional alignment is not a contract, and the orchestration layer (the reference_video render pipeline) must provide it explicitly.
    reference_audio_targets: list[int] | None = None
    # A video edit's clip (YouReel): a provider-side media reference (media UUID or https URL), never a local file. It
    # is passed as is; only declarative definitions with an ``input_video`` input source send it.
    input_video: str | None = None
    generate_audio: bool = True
    poll_timeout_seconds: int = DEFAULT_VIDEO_POLL_TIMEOUT_SECONDS

    project_name: str | None = None

    # Passed in from task["task_id"] on the worker path, so that after submit the backend persists the job_id via
    # `ProviderJobIdPersistenceMixin._persist_provider_job_id`.
    # On non-worker paths (grid / direct generation / tests) it stays None, and the common point skips persistence accordingly.
    task_id: str | None = None

    # MediaGenerator uses this one-way signal to close its compression-retry window. Resumable backends signal
    # after the provider job handle is durable; an opaque submit-and-wait backend must signal before entering a
    # call whose failure cannot prove that the provider rejected the request before accepting a paid job.
    on_provider_resubmit_unsafe: Callable[[], None] | None = None

    # Carries a stage-tagged diagnostic trace when a provider JSON response is received. Stays None for non-ledger calls.
    on_provider_response: Callable[[ProviderResponseStage, object], Awaitable[None]] | None = None

    # Protocol identifier injected by the custom provider wrapper (`CustomVideoBackend`) before forwarding to the protocol backend; it is persisted
    # together with the job_id in `tasks.provider_endpoint`, recording which protocol this provider task belongs to. Built-in providers have no such dimension
    # and keep None. Resume compares protocols using the checkpoint's endpoint_guard, not this column.
    execution_endpoint: str | None = None

    # Resume path only: the request domain actually used when this job was submitted, replayed by resume_executor from `tasks.submitted_base_url`.
    # When polling, the backend prefers it over the domain resolved from the current config: the domain is a connection dimension, not a protocol dimension,
    # and if the user changes the config in flight, polling an old job on the new domain returns not found (404) and is misjudged as expired. Always None on the submit path.
    submitted_base_url: str | None = None

    # The capabilities the execution gate used for its decision (tier-aware base with user capability overrides already applied), filled in by the caller that runs the execution gate (MediaGenerator, connection test).
    # Backends that decide which inputs may be sent from the model profile read this instead of their own profile, so dimensions the user relaxed are actually sent and the upstream makes the call;
    # when None (callers that construct the request directly) it falls back to the backend's own profile.
    video_capabilities: VideoCapabilities | None = None

    service_tier: str = "default"
    seed: int | None = None
    billed_audio: bool | None = None


@dataclass
class VideoGenerationResult:
    """Generic video generation result."""

    video_path: Path
    provider: str
    model: str
    duration_seconds: int

    video_uri: str | None = None
    seed: int | None = None
    usage_tokens: int | None = None
    task_id: str | None = None
    generate_audio: bool | None = None

    # Facts that are only determined by this generation and must be archived with the final cut (such as the workflow fingerprint ComfyUI actually sent). The caller
    # merges them into the artifact version metadata: the request-side metadata is finalized before submit and cannot hold values known only after one execution.
    # Key names are chosen by each backend; the content must be JSON-serializable, since it is written into the version record as is.
    provenance: Mapping[str, Any] | None = None

    # Non-blocking notices produced at execution time, with the same shape as the task ``result.warnings`` (``{"key", "params"}``): this
    # generation succeeded, but there is something the user should know (e.g. ComfyUI produced several files in one run and only the first was taken). The caller
    # merges them into the task result and the read endpoint renders them in the current language; ``key`` must have an entry in every language table of ``lib/i18n``.
    warnings: tuple[Mapping[str, Any], ...] = ()


class VideoBackend(Protocol):
    """Video generation backend protocol."""

    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    @property
    def video_capabilities(self) -> VideoCapabilities: ...

    async def generate(self, request: VideoGenerationRequest) -> VideoGenerationResult: ...

    async def resume_video(self, job_id: str, request: VideoGenerationRequest) -> VideoGenerationResult:
        """Resume a job already submitted on the provider: poll and download, without submitting again (ADR 0007).

        A backend that does not implement it raises ``NotImplementedError``, and the orphan handler takes the
        ``[resume_unsupported]`` path based on that. A provider-side job that has expired or was not found raises
        ``ResumeExpiredError``, taking the ``[resume_expired]`` path.
        """
        raise NotImplementedError
