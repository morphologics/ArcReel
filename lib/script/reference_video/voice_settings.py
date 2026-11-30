"""Voice capability profile of the reference-to-video render layer: a value object for model tier, episode switch,
clip limit and backend constraints.

The render layer (parse preview / three-part rendering / execution-time assembly) takes all its voice decisions
from the same set of inputs, which travel together layer by layer along the call chain and never change
individually. Gathered into a value object, adding a new voice-related capability flag only changes this module's
field definitions, without shotgun edits to every function signature and call site along the way.

The silent decision (:attr:`VoiceRenderSettings.is_silent`) also lives here: the two silent paths (model produces no
audio, audio turned off for this episode) are the same from the product's point of view, and writing the criterion
as a property keeps it from being written separately throughout the render layer and diverging later.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lib.generation.video_request_facts import VideoRequestFacts


@dataclass(frozen=True)
class VoiceRenderSettings:
    """一次渲染的声音输入档。

    ``voice_consistency`` 是服务端派生的三级模型档标识（``native`` / ``soft`` / ``none``）：
    只有 ``native``（A 类·原生音频参考）谈得上参考音频绑定，``none``（C 类·真无声）不产音。

    ``requested_generate_audio`` 是本集的无声开关（用户意图，非计价口径）。

    ``max_reference_audio`` 是每请求可携带的参考音频段数上限的生效值（``None`` 为未收录，不截断），
    ``provider_id`` 与 ``model_id`` 只用于降级 warning 的显示名查找。

    ``audio_ready`` 是「音频确实可用」的角色名集合：解析预览不碰文件系统、留 None 表示按角色
    资产的 ``reference_audio`` 字段非空判定；执行层传入已解析且确实存在的文件对应的角色名。

    ``requires_reference_image`` 为 True 时目标 backend 要求音频逐段挂在具体参考素材项上
    （如 wan2.7-r2v），纯画外 speaker 因此不绑定音频。
    """

    voice_consistency: str = "soft"
    requested_generate_audio: bool = True
    max_reference_audio: int | None = 0
    provider_id: str = ""
    model_id: str = ""
    audio_ready: Collection[str] | None = None
    requires_reference_image: bool = False

    @classmethod
    def from_caps(cls, caps: Mapping[str, Any], *, audio_ready: Collection[str] | None = None) -> VoiceRenderSettings:
        """Construct from values in the resolved video capability dict.

        When capability resolution fails the caller passes an empty dict, and fields fall back to this class's defaults
        (``soft`` tier, no reference audio) -- only a few voice-related hints are not emitted; rendering is not blocked. The
        episode silent switch defaults to ``True``, i.e. "render as audible unless an off signal was received": a capability
        resolution failure should not decide for the user that this episode is silent; the real off intent is resolved
        independently by the caller and written into the capability dict (see ``server/services/tasks/video_caps.py``). The
        mapping between capability dict keys and this class's field names exists only here,
        so multiple call sites (parse preview route, SDK split tool) don't each miss a flag and reach different voice conclusions.
        """
        return cls(
            voice_consistency=str(caps.get("voice_consistency") or "soft"),
            requested_generate_audio=bool(caps.get("requested_generate_audio", True)),
            max_reference_audio=_audio_count(caps.get("max_reference_audio_count", 0)),
            provider_id=str(caps.get("provider_id") or ""),
            model_id=str(caps.get("model") or ""),
            audio_ready=audio_ready,
            requires_reference_image=bool(caps.get("reference_audio_per_image") or False),
        )

    @classmethod
    def from_request_facts(
        cls, facts: VideoRequestFacts, *, audio_ready: Collection[str] | None = None
    ) -> VoiceRenderSettings:
        """Construct from one video request facts evaluation: the voice flags and the duration tiers come from the same evaluation."""
        return cls(
            voice_consistency=facts.voice_consistency,
            requested_generate_audio=facts.requested_generate_audio,
            max_reference_audio=facts.max_reference_audio_count,
            provider_id=facts.provider_id,
            model_id=facts.model_id,
            audio_ready=audio_ready,
            requires_reference_image=facts.reference_audio_per_image,
        )

    @property
    def is_silent(self) -> bool:
        """Whether this episode has no audible sound -- the model produces no audio (class C) or audio is turned off for this
        episode; both paths use the same convention.

        Voice trait descriptions are also not injected under this criterion: although they are prompt text rather than an
        audio payload, they describe an audible voice, and injecting them into a silent final cut only makes the model spend
        budget on constraints it can't use. Dialogue ignores this flag -- in silent video the dialogue text is still sent,
        and the provider can use it as a lip-sync reference.
        """
        return self.voice_consistency == "none" or not self.requested_generate_audio

    @property
    def planning_speaker_limit(self) -> int | None:
        """规划期单个视频单元的说话人数上限；None 为不约束。

        只在参考音频确实会随请求挂出时生效：``native`` 档（项目绑定为参考音频、模型直接接受参考音频、
        参考生视频模式，见 :func:`lib.config.resolver.derive_voice_consistency`）且本集有声。上限取
        参考音频段数上限，未收录（None）或不接受（0）时同样不约束——0 段时没有参考音频可绑，约束说话人数
        只会把所有台词拦下。与渲染层截断（:func:`lib.script.reference_video.script_preview
        .derive_voice_bindings`）同用这一档判定，规划约束不会在截断不发生的配置下生效。
        """
        if self.voice_consistency != "native" or self.is_silent or not self.max_reference_audio:
            return None
        return self.max_reference_audio


def _audio_count(value: object) -> int | None:
    """能力 dict 里的参考音频段数上限：``None`` 为未收录（不截断），其余按整数读，读不出时按 0。"""
    if value is None:
        return None
    return int(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0
