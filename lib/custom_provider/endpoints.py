"""ENDPOINT_REGISTRY — 自定义供应商可用 endpoint 单一真相源。

每条 endpoint 是一个 EndpointSpec，绑定 media_type、family、HTTP 调用形态与 build_backend 闭包。
实现形态有两种：Python backend，或随版声明式定义（``builtin_endpoints/*.json``，import 期经
builtin_definitions 装入本注册表，用 EndpointSpec.definition 与前者区分）。两者共用同一键域。
运行时通过 endpoint 字符串查表派发；
server.routers.custom_providers 通过 GET /custom-providers/endpoints 把目录暴露给前端，
让前端的下拉选项、路径展示完全派生自此真相源。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, is_dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol
from urllib.parse import urlsplit

from arcreel_market_core.aspect_size import IMAGE_TIER_SHORT_EDGE, VIDEO_TIER_SHORT_EDGE, short_edge_to_resolution
from arcreel_market_core.endpoint_definition.kinds import COMFYUI_KIND
from arcreel_market_core.endpoint_definition.media_type import definition_media_type
from arcreel_market_core.video_backend_contract import VideoCapabilities
from lib.backends.audio_backends.dashscope import DashScopeAudioBackend
from lib.backends.audio_backends.dashscope_speech_synthesizer import (
    SPEECH_SYNTHESIZER_PATH,
    DashScopeSpeechSynthesizerBackend,
)
from lib.backends.audio_backends.elevenlabs import ElevenLabsAudioBackend, elevenlabs_base_url
from lib.backends.audio_backends.gemini import GeminiAudioBackend
from lib.backends.audio_backends.minimax import MiniMaxAudioBackend
from lib.backends.audio_backends.openai import OpenAIAudioBackend
from lib.backends.dashscope_shared import dashscope_native_base_url
from lib.backends.endpoint_prefill import infer_endpoint as infer_endpoint
from lib.backends.endpoint_prefill import infer_media_type as infer_media_type
from lib.backends.image_backends.ark import SEEDREAM_BACKENDS
from lib.backends.image_backends.base import ImageCapability
from lib.backends.image_backends.dashscope import DASHSCOPE_IMAGE_BACKENDS
from lib.backends.image_backends.gemini import GeminiImageBackend
from lib.backends.image_backends.kling import KLING_IMAGE_BACKENDS
from lib.backends.image_backends.kling_model_path import KlingModelPathImageBackend
from lib.backends.image_backends.minimax import H3_EDITS_PATH as MINIMAX_H3_EDITS_PATH
from lib.backends.image_backends.minimax import H3_GENERATIONS_PATH as MINIMAX_H3_GENERATIONS_PATH
from lib.backends.image_backends.minimax import MiniMaxH3ImageBackend, MiniMaxImageBackend
from lib.backends.image_backends.openai import OpenAIImageBackend
from lib.backends.image_backends.openai_chat import OpenAIChatImageBackend
from lib.backends.image_backends.openrouter import IMAGES_PATH as OPENROUTER_IMAGES_PATH
from lib.backends.image_backends.openrouter import MODELS_PATH as OPENROUTER_MODELS_PATH
from lib.backends.image_backends.openrouter import OpenRouterImageBackend
from lib.backends.image_backends.registry import (
    describe_image_backend_class,
)
from lib.backends.kling_shared import kling_model_path_base_url
from lib.backends.minimax_shared import minimax_text_base_url
from lib.backends.provider_assets import InferenceCredentialRef
from lib.backends.text_backends.anthropic import AnthropicTextBackend
from lib.backends.text_backends.gemini import GeminiTextBackend
from lib.backends.text_backends.openai import OpenAITextBackend
from lib.backends.text_backends.openai_responses import OpenAIResponsesTextBackend
from lib.backends.text_backends.reasoning import text_endpoint
from lib.backends.video_backends.ark import SEEDANCE_BACKENDS
from lib.backends.video_backends.dashscope import DASHSCOPE_VIDEO_BACKENDS
from lib.backends.video_backends.gemini import GeminiVideoBackend
from lib.backends.video_backends.gemini_interactions import GeminiInteractionsVideoBackend
from lib.backends.video_backends.kling import KLING_BACKENDS
from lib.backends.video_backends.kling_model_path import KlingModelPathVideoBackend
from lib.backends.video_backends.openai import OpenAIVideoBackend
from lib.backends.video_backends.vidu import VIDU_BACKENDS
from lib.backends.video_capabilities import channel_projection, video_endpoint
from lib.capabilities.kernel import Endpoint, EndpointDurations, FixedDuration
from lib.config.url_utils import (
    ANTHROPIC_MESSAGES_PATH,
    ensure_google_base_url,
    ensure_openai_base_url,
    normalize_anthropic_base_url,
)
from lib.custom_provider import is_custom_endpoint
from lib.custom_provider.backends import (
    CustomAudioBackend,
    CustomImageBackend,
    CustomTextBackend,
    CustomVideoBackend,
)
from lib.custom_provider.builtin_definitions import (
    BuiltinDefinitionError,
    builtin_definitions,
    declarative_display_name,
    declarative_family,
    declarative_request_path,
    load_builtin_definitions,
)
from lib.custom_provider.comfyui.capabilities import (
    duration_is_fixed,
    native_short_edge,
    size_is_fixed,
)
from lib.custom_provider.comfyui.comfyui_backend import ComfyuiVideoBackend
from lib.custom_provider.comfyui.comfyui_image_backend import (
    ComfyuiImageBackend,
    binding_image_capabilities,
)
from lib.custom_provider.comfyui.failures import ComfyuiError
from lib.custom_provider.declarative_backend import (
    REQUEST_SECTIONS,
    DeclarativeVideoBackend,
    request_urls,
    strips_base_url_version,
)
from lib.custom_provider.declarative_image_backend import (
    DeclarativeImageBackend,
    image_capabilities_from_definition,
)
from lib.custom_provider.definition_capabilities import decode_definition
from lib.custom_provider.path_overrides import (
    NO_PATH_OVERRIDES,
    BaseUrlRule,
    EndpointRequest,
    PathOverrideLayer,
    PathOverrides,
    path_override_layer,
    placeholder_names,
)

if TYPE_CHECKING:
    from arcreel_catalog_core import CatalogEntry


#: Family identifier of user-defined endpoints in the catalog. Built-in endpoints' family points to the protocol origin (openai / kling …);
#: a user endpoint's protocol is described by the definition itself, and there is no external family to attribute it to.
CUSTOM_ENDPOINT_FAMILY = "custom"


class ProviderConnection(Protocol):
    @property
    def provider_id(self) -> str: ...
    @property
    def base_url(self) -> str: ...
    @property
    def api_key(self) -> str: ...


@dataclass(frozen=True)
class ProviderConnectionSnapshot:
    id: int | None
    provider_id: str
    base_url: str
    api_key: str = field(repr=False)


class BackendBuilder(Protocol):
    """The endpoint's backend construction closure.

    ``path_overrides`` are the path overrides in effect for this model (``docs/adr/0101``), all keys in
    :attr:`EndpointSpec.requests`; endpoints that declare no requests always receive an empty mapping.
    """

    def __call__(
        self, provider: ProviderConnection, model_id: str, path_overrides: PathOverrides = ..., /
    ) -> CustomTextBackend | CustomImageBackend | CustomVideoBackend | CustomAudioBackend: ...


@dataclass(frozen=True)
class EndpointSpec:
    """Metadata of a single endpoint + backend construction closure."""

    key: str  # "openai-chat"
    media_type: str  # "text" | "image" | "video" | "audio"
    family: str  # "openai" | "google" | "newapi"
    # Frontend i18n key (dashboard ns). Display names of declarative endpoints (bundled and user-defined) are in the definition's
    # meta.name and not in the i18n catalog; this key is set to an empty string and the name comes from display_name.
    display_name_key: str
    request_method: str  # "POST"
    request_path_template: str
    build_backend: BackendBuilder
    # Endpoint source: built-in (shipped with the release, cannot be edited or deleted) or user-defined (stored in the custom_endpoint table).
    source: Literal["builtin", "custom"] = "builtin"
    # only filled for image endpoints; omitted for others
    image_capabilities: frozenset[ImageCapability] | None = None
    describe_text: Endpoint | None = None
    describe_image: Endpoint | None = None
    # Reference image limit for a single reference-to-video call; only meaningful for video endpoints.
    # Explicit int: passed down as is as a hard constraint (0 means no reference images; the executor trims references to 0 accordingly).
    # None: undeclared: when one endpoint has several models with different capacities the endpoint level can't give an exact
    # number, and the resolver calls video_caps_for_model to read that model's real limit by model_id.
    video_max_reference_images: int | None = None
    describe_video: Callable[[str, CatalogEntry | None], Endpoint] | None = None
    # The whole JSON of a declarative definition: bundled definitions are read from builtin_endpoints/, user definitions from the custom_endpoint table.
    # None for Python-implemented endpoints. Non-None means this endpoint's call form is described by this definition; the fields
    # above are all mirrors derived from it, and this field always wins.
    definition: Mapping[str, Any] | None = None
    # Requests with overridable paths (docs/adr/0101): path overrides only accept request names listed here. Empty tuple = this
    # endpoint does not open path overrides (ComfyUI endpoints, and Python endpoints that declare no requests).
    requests: tuple[EndpointRequest, ...] = ()
    # The wrapped built-in call channel class (filled only for Python-implemented video and image endpoints): pricing reads the metering
    # declaration on its class, ``metered_usage`` for video and ``estimate_usage`` for image estimates (see :mod:`lib.custom_provider.metering`).
    # Must be the same class as the delegate ``build_backend`` builds; guarded by the endpoint registry tests. None = metered per definition or generically.
    metering_backend: type | None = None

    def text_description(self) -> Endpoint:
        if self.media_type != "text":
            raise ValueError(f"endpoint {self.key!r} is {self.media_type}, not text")
        if self.describe_text is not None:
            return self.describe_text
        return text_endpoint(self.key)

    def image_description(self) -> Endpoint:
        if self.media_type != "image":
            raise ValueError(f"endpoint {self.key!r} is {self.media_type}, not image")
        if self.describe_image is not None:
            return self.describe_image
        if self.definition is not None:
            return decode_definition(self.definition)
        if self.metering_backend is not None:
            return describe_image_backend_class(self.metering_backend, capabilities=self.image_capabilities)
        if self.image_capabilities is None:
            raise ValueError(f"invalid image capability declaration for {self.key!r}")
        return Endpoint("image", frozenset(cap.value for cap in self.image_capabilities))

    def video_description(self, model_id: str, entry: CatalogEntry | None = None) -> Endpoint:
        if self.media_type != "video":
            raise ValueError(f"endpoint {self.key!r} is {self.media_type}, not video")
        if self.describe_video is not None:
            return self.describe_video(model_id, entry)
        if self.video_max_reference_images is None or self.video_max_reference_images < 0:
            raise ValueError(f"invalid video capability declaration for {self.key!r}")
        return video_endpoint(VideoCapabilities(max_reference_images=self.video_max_reference_images))

    @property
    def video_caps_for_model(self) -> Callable[[str, CatalogEntry | None], VideoCapabilities] | None:
        if self.describe_video is None:
            return None
        return lambda model, entry=None: channel_projection(self.video_description(model, entry))

    @property
    def end_image_capable(self) -> bool:
        return self.media_type == "video" and "last_frame" in self.video_description("").slots

    @property
    def reference_audio_capable(self) -> bool:
        return self.media_type == "video" and "reference_audio" in self.video_description("").slots

    @property
    def kind(self) -> str:
        """Implementation form: the definition's ``kind`` when there is a definition, ``python`` for endpoints implemented by a Python backend.

        ``python`` is not a definition container kind: there is no definition to read; it is the name of "having no definition" itself.
        """
        return "python" if self.definition is None else str(self.definition["kind"])

    @property
    def duration_tier_optional(self) -> bool:
        """该端点的 ``supported_durations`` 允不允许是空集。

        ComfyUI 端点的时长可以整维不由 ArcReel 驱动（``docs/adr/0082``）：``frames`` 未绑定或读不到
        帧率来源时，这份 workflow 出它自己那一档，档位空集是如实的声明而非缺失。其余端点照 ADR 0086
        办——空集即配置缺陷，解析期 fail loud 把用户引回配置页。

        判据挂在 spec 上而不是留给各消费方比 ``kind``：能力解析在 ``lib.config`` 层，那一层按分层
        契约够不到 ``kind`` 常量所在的模块，取一个已解析好的 spec 上的属性则无需 import。
        """
        return self.kind == COMFYUI_KIND

    @property
    def size_fixed(self) -> bool:
        """Whether the size dimension is fixed by the endpoint, so aspect ratio and resolution choices have no effect on it.

        True only for ComfyUI endpoints: when width and height are not both bound to nodes ArcReel can't drive size; the UI then
        disables the resolution selector and says so, instead of accepting the user's choice and dropping it at fill time. Other
        endpoints' size is always decided by request parameters; there is no "fixed" form.
        """
        return self.definition is not None and self.kind == COMFYUI_KIND and size_is_fixed(self.definition["bindings"])

    @property
    def duration_fixed(self) -> bool:
        """Whether the duration dimension is fixed by the endpoint: true on ComfyUI endpoints when ``frames`` is unbound.

        A different thing from :attr:`duration_tier_optional`: that one says "whether tiers may be an empty set", this one says
        "whether the user can edit tiers". With ``frames`` bound but no frame rate source the tiers are also empty, but that is a
        fixable definition (add an ``fps`` binding or enter a frame rate), not a workflow whose duration is inherently fixed.
        """
        if self.media_type == "video" and self.kind == COMFYUI_KIND:
            return self.video_description("").duration == FixedDuration("no_frames")
        return (
            self.definition is not None and self.kind == COMFYUI_KIND and duration_is_fixed(self.definition["bindings"])
        )

    @property
    def duration_frame_rate_missing(self) -> bool:
        """Whether the empty tiers are caused by "no frame rate source": ``frames`` is bound but there is neither an ``fps`` binding nor a manually entered frame rate.

        Like :attr:`duration_fixed` it only picks the message and is not part of the read-only / disabled criterion (that always
        uses :attr:`duration_tier_empty`). Both false while tiers are still empty means the third branch: frames bound and frame rate
        readable, but no whole-second duration that can be written back as is comes out of the conversion; that branch is neither
        "inherently fixed" nor fixable by adding a frame rate.
        """
        return (
            self.kind == COMFYUI_KIND
            and self.media_type == "video"
            and self.video_description("").duration == FixedDuration("missing_fps")
        )

    @property
    def endpoint_durations(self) -> list[int] | None:
        """The endpoint's own duration tiers; ``None`` when tiers are not up to the endpoint.

        Only ComfyUI video endpoints can give them: derived from the binding table, the same for every model row on this endpoint.
        Other endpoints' tiers are declared on the model row / registry, and this property does not overstep.

        An empty list and ``None`` are two things: an empty list says "this endpoint did answer, and the answer is it can't drive this
        dimension"; ``None`` says "this question should not be asked of the endpoint".
        """
        if self.definition is None or self.kind != COMFYUI_KIND or self.media_type != "video":
            return None
        mode = self.video_description("").duration
        return list(mode.seconds) if isinstance(mode, EndpointDurations) else []

    @property
    def duration_tier_empty(self) -> bool:
        """The duration dimension cannot give any tiers at all: true on ComfyUI endpoints when the native duration cannot be derived.

        All three branches land here: ``frames`` unbound (no literal frame count), ``frames`` bound but no frame rate source (neither
        an ``fps`` read-only binding nor a manually entered fps on the entry), and frame rate readable but no whole-second tier from
        the conversion. The UI's read-only and disabled criterion is this property, not :attr:`duration_fixed`: what the user can't
        edit is "tiers are empty"; which sentence is told to the user is picked by :attr:`duration_fixed` and
        :attr:`duration_frame_rate_missing`: "duration is inherently fixed", "no frame rate provided", and when both are false
        "frame count and frame rate are present, but no whole-second tier comes out of the conversion".
        """
        return self.endpoint_durations == []

    @property
    def native_resolution(self) -> str | None:
        """The tier this workflow actually outputs when no resolution tier is chosen; None for non-ComfyUI endpoints or when the literal size can't be read."""
        if self.definition is None or self.kind != COMFYUI_KIND:
            return None
        short_edge = native_short_edge(self.definition)
        if short_edge is None:
            return None
        tier_map = IMAGE_TIER_SHORT_EDGE if self.media_type == "image" else VIDEO_TIER_SHORT_EDGE
        return short_edge_to_resolution(short_edge, tier_map=tier_map)

    @property
    def display_name(self) -> str | None:
        """Display name of declarative endpoints (from ``meta.name``); None for Python built-ins, whose text comes from display_name_key."""
        return None if self.definition is None else declarative_display_name(self.definition)


def _build_openai_chat(provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES) -> CustomTextBackend:
    base_url = ensure_openai_base_url(provider.base_url)
    delegate = OpenAITextBackend(
        provider_name=provider.provider_id,
        endpoint="openai-chat",
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        transport_layer=path_override_layer(
            _OPENAI_CHAT_REQUESTS, path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomTextBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_dashscope_chat(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomTextBackend:
    base_url = ensure_openai_base_url(provider.base_url)
    delegate = OpenAITextBackend(
        provider_name=provider.provider_id,
        endpoint="dashscope-chat",
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        transport_layer=path_override_layer(
            _OPENAI_CHAT_REQUESTS, path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomTextBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_openai_responses(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomTextBackend:
    base_url = ensure_openai_base_url(provider.base_url)
    delegate = OpenAIResponsesTextBackend(
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        transport_layer=path_override_layer(
            _OPENAI_RESPONSES_REQUESTS, path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomTextBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_gemini_generate(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomTextBackend:
    base_url = ensure_google_base_url(provider.base_url) or None
    delegate = GeminiTextBackend(
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        transport_layer=_google_path_layer(_GEMINI_STREAM_REQUESTS, provider.base_url, model_id, path_overrides),
    )
    return CustomTextBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_anthropic_messages(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomTextBackend:
    # The SDK appends /v1/messages after base_url itself; here we only strip an endpoint suffix the user copied in whole, neither adding nor stripping /vN
    base_url = normalize_anthropic_base_url(provider.base_url or "") or None
    delegate = AnthropicTextBackend(
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        transport_layer=path_override_layer(
            _ANTHROPIC_MESSAGES_REQUESTS, path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomTextBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_openai_images(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomImageBackend:
    base_url = ensure_openai_base_url(provider.base_url)
    delegate = OpenAIImageBackend(
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        transport_layer=path_override_layer(
            (_OPENAI_IMAGES_GENERATE, _OPENAI_IMAGES_EDIT), path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomImageBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_openai_images_generations(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomImageBackend:
    base_url = ensure_openai_base_url(provider.base_url)
    delegate = OpenAIImageBackend(
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        mode="generations_only",
        transport_layer=path_override_layer(
            (_OPENAI_IMAGES_GENERATE,), path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomImageBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_openai_images_edits(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomImageBackend:
    base_url = ensure_openai_base_url(provider.base_url)
    delegate = OpenAIImageBackend(
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        mode="edits_only",
        transport_layer=path_override_layer(
            (_OPENAI_IMAGES_EDIT,), path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomImageBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_openai_chat_image(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomImageBackend:
    base_url = ensure_openai_base_url(provider.base_url)
    delegate = OpenAIChatImageBackend(
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        provider_name=provider.provider_id,
        transport_layer=path_override_layer(
            _OPENAI_CHAT_REQUESTS, path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomImageBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_openrouter_images(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomImageBackend:
    """OpenRouter unified /images endpoint (T2I + I2I).

    OpenRouter provides no /images/edits; I2I and T2I go through the same JSON endpoint; base_url already contains /api/v1, so
    ensure_openai_base_url's /v1 append is not done.
    """
    base_url = (provider.base_url or "").strip().rstrip("/") or None
    delegate = OpenRouterImageBackend(
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        transport_layer=path_override_layer(
            _OPENROUTER_IMAGES_REQUESTS, path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomImageBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_gemini_image(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomImageBackend:
    base_url = ensure_google_base_url(provider.base_url) or None
    delegate = GeminiImageBackend(
        api_key=provider.api_key,
        base_url=base_url,
        image_model=model_id,
        transport_layer=_google_path_layer(_GEMINI_GENERATE_REQUESTS, provider.base_url, model_id, path_overrides),
    )
    return CustomImageBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_openai_tts(provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES) -> CustomAudioBackend:
    base_url = ensure_openai_base_url(provider.base_url)
    # provider_name makes delegate logs and AudioSynthesisResult.provider attribute to the real provider,
    # consistent with the wrapper's .name accounting identity, rather than the built-in openai.
    delegate = OpenAIAudioBackend(
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        provider_name=provider.provider_id,
        transport_layer=path_override_layer(
            _OPENAI_TTS_REQUESTS, path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomAudioBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_dashscope_tts(
    provider,
    model_id: str,
    path_overrides: PathOverrides = NO_PATH_OVERRIDES,
    *,
    backend_class: type[DashScopeAudioBackend] = DashScopeAudioBackend,
    requests: tuple[EndpointRequest, ...] | None = None,
) -> CustomAudioBackend:
    # The backend derives /api/v1 from the host internally (tolerating with/without suffix); pass the raw base_url here, no duplicate normalization
    layer = path_override_layer(
        _DASHSCOPE_GENERATION_REQUESTS if requests is None else requests,
        path_overrides,
        provider.base_url,
        dashscope_native_base_url(provider.base_url),
        model_id,
    )
    delegate = backend_class(
        api_key=provider.api_key, base_url=provider.base_url, model=model_id, transport_layer=layer
    )
    return CustomAudioBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_minimax_tts(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomAudioBackend:
    # The backend normalizes base_url to {host}/v1 internally (tolerating host or a /v1 suffix); pass the raw base_url here
    delegate = MiniMaxAudioBackend(
        api_key=provider.api_key,
        base_url=provider.base_url,
        model=model_id,
        provider_name=provider.provider_id,
        transport_layer=path_override_layer(
            _MINIMAX_TTS_REQUESTS,
            path_overrides,
            provider.base_url,
            minimax_text_base_url(provider.base_url),
            model_id,
        ),
    )
    return CustomAudioBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_elevenlabs_tts(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomAudioBackend:
    # YouReel: the backend tolerates the host with or without /v1; pass the raw base_url
    delegate = ElevenLabsAudioBackend(
        api_key=provider.api_key,
        base_url=provider.base_url,
        model=model_id,
        provider_name=provider.provider_id,
        transport_layer=path_override_layer(
            _ELEVENLABS_TTS_REQUESTS,
            path_overrides,
            provider.base_url,
            elevenlabs_base_url(provider.base_url),
            model_id,
        ),
    )
    return CustomAudioBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_gemini_tts(provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES) -> CustomAudioBackend:
    base_url = ensure_google_base_url(provider.base_url) or None
    delegate = GeminiAudioBackend(
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        provider_name=provider.provider_id,
        transport_layer=_google_path_layer(_GEMINI_GENERATE_REQUESTS, provider.base_url, model_id, path_overrides),
    )
    return CustomAudioBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_openai_video(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomVideoBackend:
    base_url = ensure_openai_base_url(provider.base_url)
    delegate = OpenAIVideoBackend(
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        transport_layer=path_override_layer(
            _OPENAI_VIDEO_REQUESTS, path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomVideoBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_gemini_video(
    provider,
    model_id: str,
    path_overrides: PathOverrides = NO_PATH_OVERRIDES,
    *,
    backend_class: type[GeminiVideoBackend] = GeminiVideoBackend,
    requests: tuple[EndpointRequest, ...] | None = None,
) -> CustomVideoBackend:
    # Custom providers only use AI Studio mode (Vertex credentials don't go via base_url); the SDK appends api_version itself
    base_url = ensure_google_base_url(provider.base_url) or None
    delegate = backend_class(
        backend_type="aistudio",
        api_key=provider.api_key,
        base_url=base_url,
        video_model=model_id,
        transport_layer=_google_path_layer(
            requests or _GEMINI_VIDEO_REQUESTS, provider.base_url, model_id, path_overrides
        ),
    )
    return CustomVideoBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _python_requests(rule: BaseUrlRule, *requests: tuple[str, str, str]) -> tuple[EndpointRequest, ...]:
    """Request declarations of Python endpoints, each item (request name, display name key, default path); placeholders allowed are the model name and those already in the default path."""
    return tuple(
        EndpointRequest(
            name=name,
            display_name_key=display_name_key,
            default_path=path,
            placeholders=tuple(sorted({"model", *placeholder_names(path)})),
            base_url_rule=rule,
        )
        for name, display_name_key, path in requests
    )


# Requests sent by endpoints using direct httpx and the Ark SDK; download URLs taken from responses get no request name (docs/adr/0101).
_ARK_SEEDANCE_REQUESTS = _python_requests(
    "ensure_api_v3",
    ("submit", "cp_request_submit", "/contents/generations/tasks"),
    ("poll", "cp_request_poll", "/contents/generations/tasks/{{ task_id }}"),
)
# Ark Seedream text-to-image and multi-reference generation share one JSON interface (reference images in the image field); there is no /images/edits
_ARK_SEEDREAM_REQUESTS = _python_requests("ensure_api_v3", ("generate", "cp_request_generate", "/images/generations"))
_VIDU_VIDEO_REQUESTS = _python_requests(
    "ensure_ent_v2",
    ("submit_text2video", "cp_request_submit_text2video", "/text2video"),
    ("submit_img2video", "cp_request_submit_img2video", "/img2video"),
    ("submit_start_end2video", "cp_request_submit_start_end2video", "/start-end2video"),
    ("submit_reference2video", "cp_request_submit_reference2video", "/reference2video"),
    ("poll", "cp_request_poll", "/tasks/{{ task_id }}/creations"),
)
_KLING_IMAGE_REQUESTS = _python_requests(
    "ensure_v1",
    ("submit", "cp_request_submit", "/images/generations"),
    ("poll", "cp_request_poll", "/images/generations/{{ task_id }}"),
)
_KLING_MODEL_PATH_IMAGE_REQUESTS = _python_requests(
    "strip_version",
    ("submit", "cp_request_submit", "/image-generation/{{ model }}"),
    ("poll", "cp_request_poll", "/tasks"),
)
_KLING_VIDEO_REQUESTS = _python_requests(
    "ensure_v1",
    ("submit_text2video", "cp_request_submit_text2video", "/videos/text2video"),
    ("poll_text2video", "cp_request_poll_text2video", "/videos/text2video/{{ task_id }}"),
    ("submit_image2video", "cp_request_submit_img2video", "/videos/image2video"),
    ("poll_image2video", "cp_request_poll_img2video", "/videos/image2video/{{ task_id }}"),
    ("submit_multi_image2video", "cp_request_submit_multi_image2video", "/videos/multi-image2video"),
    ("poll_multi_image2video", "cp_request_poll_multi_image2video", "/videos/multi-image2video/{{ task_id }}"),
)
_KLING_MODEL_PATH_VIDEO_REQUESTS = _python_requests(
    "strip_version",
    ("submit_text2video", "cp_request_submit_text2video", "/text-to-video/{{ model }}"),
    ("submit_image2video", "cp_request_submit_img2video", "/image-to-video/{{ model }}"),
    ("poll", "cp_request_poll", "/tasks"),
)
_DASHSCOPE_GENERATION_REQUESTS = _python_requests(
    "dashscope_api_v1", ("generate", "cp_request_generate", "/services/aigc/multimodal-generation/generation")
)
_DASHSCOPE_SPEECH_SYNTHESIZER_REQUESTS = _python_requests(
    "dashscope_api_v1", ("generate", "cp_request_generate", SPEECH_SYNTHESIZER_PATH)
)
_DASHSCOPE_ASYNC_VIDEO_REQUESTS = _python_requests(
    "dashscope_api_v1",
    ("submit", "cp_request_submit", "/services/aigc/video-generation/video-synthesis"),
    ("poll", "cp_request_poll", "/tasks/{{ task_id }}"),
)
_MINIMAX_IMAGE_REQUESTS = _python_requests("ensure_v1", ("generate", "cp_request_generate", "/image_generation"))
_MINIMAX_H3_IMAGE_REQUESTS = _python_requests(
    "ensure_v1",
    ("generate", "cp_request_generate", MINIMAX_H3_GENERATIONS_PATH),
    ("edit", "cp_request_edit", MINIMAX_H3_EDITS_PATH),
)
# The model catalog query reads parameter declarations per model on every generation and sits under base_url like generation,
# so when a relay changes paths both change together; it is not provider-level model discovery (the kind in docs/adr/0101 that
# is not overridden), so it is open to overrides too.
_OPENROUTER_IMAGES_REQUESTS = _python_requests(
    "as_is",
    ("generate", "cp_request_generate", OPENROUTER_IMAGES_PATH),
    ("model_catalog", "cp_request_model_catalog", OPENROUTER_MODELS_PATH),
)
_MINIMAX_TTS_REQUESTS = _python_requests("ensure_v1", ("generate", "cp_request_generate", "/t2a_v2"))
# YouReel: ElevenLabs puts the voice in the path; the backend adds the host, so the path is relative to it
_ELEVENLABS_TTS_REQUESTS = _python_requests(
    "strip_version", ("generate", "cp_request_generate", "/v1/text-to-speech/{{ voice }}")
)
# The SDK appends /v1beta itself after the base_url with /vN stripped / SDK 在剥去 /vN 的 base_url 后自己拼 /v1beta
_GEMINI_GENERATE_REQUESTS = _python_requests(
    "strip_version", ("generate", "cp_request_generate", "/v1beta/models/{{ model }}:generateContent")
)
_GEMINI_STREAM_REQUESTS = _python_requests(
    "strip_version", ("generate", "cp_request_generate", "/v1beta/models/{{ model }}:streamGenerateContent")
)
_GEMINI_VIDEO_REQUESTS = _python_requests(
    "strip_version",
    ("submit", "cp_request_submit", "/v1beta/models/{{ model }}:predictLongRunning"),
    # operation names look like models/<model>/operations/<id>, containing /, expanded as is into a multi-level path
    ("poll", "cp_request_poll", "/v1beta/{{ task_id }}"),
    # The SDK takes the file id from the artifact uri and builds the download URL from base_url, so downloads are also relative to base_url
    ("download", "cp_request_download", "/v1beta/files/{{ file_id }}:download"),
)


_GEMINI_INTERACTIONS_VIDEO_REQUESTS = _python_requests(
    "strip_version",
    ("submit", "cp_request_submit", "/v1beta/interactions"),
    ("poll", "cp_request_poll", "/v1beta/interactions/{{ task_id }}"),
)


def _google_path_layer(
    requests: tuple[EndpointRequest, ...], base_url: str | None, model_id: str, path_overrides: PathOverrides
) -> PathOverrideLayer | None:
    # Placeholders don't cross ``:``: operation names containing / are captured whole, and the SDK's method suffixes (:predictLongRunning, :download) remain distinguishable
    return path_override_layer(
        requests, path_overrides, base_url, ensure_google_base_url(base_url), model_id, placeholder="[^:]+"
    )


# OpenAI SDK side: default paths are relative to the base_url with /v1 added by ensure_openai_base_url
_OPENAI_CHAT_REQUESTS = _python_requests("append_v1", ("generate", "cp_request_generate", "/chat/completions"))
_OPENAI_RESPONSES_REQUESTS = _python_requests("append_v1", ("generate", "cp_request_generate", "/responses"))
_OPENAI_IMAGES_GENERATE, _OPENAI_IMAGES_EDIT = _python_requests(
    "append_v1",
    ("generate", "cp_request_generate", "/images/generations"),
    ("edit", "cp_request_edit", "/images/edits"),
)
_OPENAI_TTS_REQUESTS = _python_requests("append_v1", ("generate", "cp_request_generate", "/audio/speech"))
_OPENAI_VIDEO_REQUESTS = _python_requests(
    "append_v1",
    ("submit", "cp_request_submit", "/videos"),
    ("poll", "cp_request_poll", "/videos/{{ task_id }}"),
    ("download", "cp_request_download", "/videos/{{ task_id }}/content"),
)
# The anthropic SDK appends /v1/messages after base_url itself; base_url only has its trailing slash (and a whole copied-in /v1/messages) removed
_ANTHROPIC_MESSAGES_REQUESTS = _python_requests(
    "strip_messages", ("generate", "cp_request_generate", ANTHROPIC_MESSAGES_PATH)
)


def _ensure_url_path_suffix(base_url: str | None, suffix: str) -> str | None:
    """Complete the protocol's known mount path (ark /api/v3, vidu /ent/v2, kling /v1);
    trust it as is when the protocol path is already present, avoiding duplicate stacking. Reused by the ark/vidu/kling closures.

    A bare domain (no scheme, e.g. ``relay.example.com``) would be taken wholly as path by urlsplit, so ``https://`` is added
    before checking; otherwise a host-only config would get neither the scheme nor the path.
    """
    s = (base_url or "").strip().rstrip("/")
    if not s:
        return None
    normalized = s if "://" in s else f"https://{s}"
    if urlsplit(normalized).path.rstrip("/").endswith(suffix):
        return normalized
    return normalized + suffix


def _custom_inference_credential(provider) -> InferenceCredentialRef | None:
    """自定义供应商作为推理凭证的引用；尚未入库（没有记录 ID）的供应商没有可绑定的记录。

    素材库绑定按自定义供应商记录与它配置里的原始 Base URL 确认（见 ``lib.asset_library.bindings``），
    不按补全 ``/api/v3`` 后的请求地址。
    """
    credential_id = getattr(provider, "id", None)
    if not isinstance(credential_id, int) or isinstance(credential_id, bool):
        return None
    return InferenceCredentialRef(
        credential_type="custom",
        credential_id=credential_id,
        api_key=provider.api_key or "",
        base_url=provider.base_url,
    )


def _build_ark_seedance(
    provider,
    model_id: str,
    path_overrides: PathOverrides = NO_PATH_OVERRIDES,
    *,
    endpoint: str,
) -> CustomVideoBackend:
    """Seedance 各代端点共用的构造：``endpoint`` 选实现这一代请求结构与计量的调用通道。"""
    base_url = _ensure_url_path_suffix(provider.base_url, "/api/v3")
    layer = path_override_layer(_ARK_SEEDANCE_REQUESTS, path_overrides, provider.base_url, base_url, model_id)
    delegate = SEEDANCE_BACKENDS[endpoint](
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        transport_layer=layer,
        inference_credential=_custom_inference_credential(provider),
    )
    return CustomVideoBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_ark_seedream(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES, *, endpoint: str
) -> CustomImageBackend:
    # Wrap the built-in ArkImageBackend directly: size derivation, reference image limit and encoding, and metering are the same as the preset Ark provider
    base_url = _ensure_url_path_suffix(provider.base_url, "/api/v3")
    layer = path_override_layer(_ARK_SEEDREAM_REQUESTS, path_overrides, provider.base_url, base_url, model_id)
    delegate = SEEDREAM_BACKENDS[endpoint](
        api_key=provider.api_key, base_url=base_url, model=model_id, transport_layer=layer
    )
    return CustomImageBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_vidu_video(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES, *, endpoint: str
) -> CustomVideoBackend:
    base_url = _ensure_url_path_suffix(provider.base_url, "/ent/v2")
    layer = path_override_layer(_VIDU_VIDEO_REQUESTS, path_overrides, provider.base_url, base_url, model_id)
    delegate = VIDU_BACKENDS[endpoint](
        api_key=provider.api_key, base_url=base_url, model=model_id, transport_layer=layer
    )
    return CustomVideoBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_dashscope_image(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES, *, endpoint: str
) -> CustomImageBackend:
    # The backend derives /api/v1 from the host internally (tolerating with/without suffix); pass the raw base_url here, no duplicate normalization
    layer = path_override_layer(
        _DASHSCOPE_GENERATION_REQUESTS,
        path_overrides,
        provider.base_url,
        dashscope_native_base_url(provider.base_url),
        model_id,
    )
    delegate = DASHSCOPE_IMAGE_BACKENDS[endpoint](
        api_key=provider.api_key, base_url=provider.base_url, model=model_id, transport_layer=layer
    )
    return CustomImageBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_dashscope_async_video(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES, *, endpoint: str
) -> CustomVideoBackend:
    layer = path_override_layer(
        _DASHSCOPE_ASYNC_VIDEO_REQUESTS,
        path_overrides,
        provider.base_url,
        dashscope_native_base_url(provider.base_url),
        model_id,
    )
    delegate = DASHSCOPE_VIDEO_BACKENDS[endpoint](
        api_key=provider.api_key, base_url=provider.base_url, model=model_id, transport_layer=layer
    )
    return CustomVideoBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_minimax_image(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomImageBackend:
    # The backend normalizes base_url to {host}/v1 internally (tolerating host or a /v1 suffix); pass the raw base_url here
    layer = path_override_layer(
        _MINIMAX_IMAGE_REQUESTS,
        path_overrides,
        provider.base_url,
        minimax_text_base_url(provider.base_url),
        model_id,
    )
    delegate = MiniMaxImageBackend(
        api_key=provider.api_key, base_url=provider.base_url, model=model_id, transport_layer=layer
    )
    return CustomImageBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_minimax_h3_image(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomImageBackend:
    layer = path_override_layer(
        _MINIMAX_H3_IMAGE_REQUESTS,
        path_overrides,
        provider.base_url,
        minimax_text_base_url(provider.base_url),
        model_id,
    )
    delegate = MiniMaxH3ImageBackend(
        api_key=provider.api_key, base_url=provider.base_url, model=model_id, transport_layer=layer
    )
    return CustomImageBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_kling_image(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES, *, endpoint: str
) -> CustomImageBackend:
    # Relay "proxying Kling as is": bearer mode bypasses the JWT manager and sends directly to Kling's native async image endpoint with the static api_key.
    # Only for a bare host is Kling's protocol mount path /v1 added (explicit paths are trusted as is); the native model_name is passed through, aliases not decoupled.
    base_url = _ensure_url_path_suffix(provider.base_url, "/v1")
    delegate = KLING_IMAGE_BACKENDS[endpoint](
        auth_mode="bearer",
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        transport_layer=path_override_layer(
            _KLING_IMAGE_REQUESTS, path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomImageBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_kling_model_path_image(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomImageBackend:
    base_url = kling_model_path_base_url(provider.base_url)
    delegate = KlingModelPathImageBackend(
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        transport_layer=path_override_layer(
            _KLING_MODEL_PATH_IMAGE_REQUESTS, path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomImageBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_kling_video(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES, *, endpoint: str
) -> CustomVideoBackend:
    # Relay "proxying Kling as is": bearer mode bypasses the JWT manager and sends directly to Kling's native async video endpoint with the static api_key.
    base_url = _ensure_url_path_suffix(provider.base_url, "/v1")
    delegate = KLING_BACKENDS[endpoint](
        auth_mode="bearer",
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        transport_layer=path_override_layer(
            _KLING_VIDEO_REQUESTS, path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomVideoBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


def _build_kling_model_path_video(
    provider, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
) -> CustomVideoBackend:
    base_url = kling_model_path_base_url(provider.base_url)
    delegate = KlingModelPathVideoBackend(
        api_key=provider.api_key,
        base_url=base_url,
        model=model_id,
        transport_layer=path_override_layer(
            _KLING_MODEL_PATH_VIDEO_REQUESTS, path_overrides, provider.base_url, base_url, model_id
        ),
    )
    return CustomVideoBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)


ENDPOINT_REGISTRY: dict[str, EndpointSpec] = {
    "openai-chat": EndpointSpec(
        key="openai-chat",
        media_type="text",
        family="openai",
        display_name_key="endpoint_openai_chat_display",
        request_method="POST",
        request_path_template="/v1/chat/completions",
        build_backend=_build_openai_chat,
        requests=_OPENAI_CHAT_REQUESTS,
    ),
    "dashscope-chat": EndpointSpec(
        key="dashscope-chat",
        media_type="text",
        family="dashscope",
        display_name_key="endpoint_dashscope_chat_display",
        request_method="POST",
        request_path_template="/v1/chat/completions",
        build_backend=_build_dashscope_chat,
        requests=_OPENAI_CHAT_REQUESTS,
    ),
    "openai-responses": EndpointSpec(
        key="openai-responses",
        media_type="text",
        family="openai",
        display_name_key="endpoint_openai_responses_display",
        request_method="POST",
        request_path_template="/v1/responses",
        build_backend=_build_openai_responses,
        requests=_OPENAI_RESPONSES_REQUESTS,
    ),
    "gemini-generate": EndpointSpec(
        key="gemini-generate",
        media_type="text",
        family="google",
        display_name_key="endpoint_gemini_generate_display",
        request_method="POST",
        request_path_template="/v1beta/models/{model}:streamGenerateContent",
        build_backend=_build_gemini_generate,
        requests=_GEMINI_STREAM_REQUESTS,
    ),
    "anthropic-messages": EndpointSpec(
        key="anthropic-messages",
        media_type="text",
        family="anthropic",
        display_name_key="endpoint_anthropic_messages_display",
        request_method="POST",
        request_path_template=ANTHROPIC_MESSAGES_PATH,
        build_backend=_build_anthropic_messages,
        requests=_ANTHROPIC_MESSAGES_REQUESTS,
    ),
    "openai-images": EndpointSpec(
        key="openai-images",
        media_type="image",
        family="openai",
        display_name_key="endpoint_openai_images_display",
        request_method="POST",
        # /generations and /edits are dispatched automatically by whether reference images are passed; the braces express both paths
        request_path_template="/v1/images/{generations,edits}",
        image_capabilities=frozenset({ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE}),
        build_backend=_build_openai_images,
        requests=(_OPENAI_IMAGES_GENERATE, _OPENAI_IMAGES_EDIT),
        metering_backend=OpenAIImageBackend,
    ),
    "openai-images-generations": EndpointSpec(
        key="openai-images-generations",
        media_type="image",
        family="openai",
        display_name_key="endpoint_openai_images_generations_display",
        request_method="POST",
        request_path_template="/v1/images/generations",
        image_capabilities=frozenset({ImageCapability.TEXT_TO_IMAGE}),
        build_backend=_build_openai_images_generations,
        requests=(_OPENAI_IMAGES_GENERATE,),
        metering_backend=OpenAIImageBackend,
    ),
    "openai-images-edits": EndpointSpec(
        key="openai-images-edits",
        media_type="image",
        family="openai",
        display_name_key="endpoint_openai_images_edits_display",
        request_method="POST",
        request_path_template="/v1/images/edits",
        image_capabilities=frozenset({ImageCapability.IMAGE_TO_IMAGE}),
        build_backend=_build_openai_images_edits,
        requests=(_OPENAI_IMAGES_EDIT,),
        metering_backend=OpenAIImageBackend,
    ),
    "openai-chat-image": EndpointSpec(
        key="openai-chat-image",
        media_type="image",
        family="openai",
        display_name_key="endpoint_openai_chat_image_display",
        request_method="POST",
        # Same API as the text openai-chat, keyed separately by media type; not part of infer_endpoint auto-inference
        request_path_template="/v1/chat/completions",
        image_capabilities=frozenset({ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE}),
        build_backend=_build_openai_chat_image,
        requests=_OPENAI_CHAT_REQUESTS,
        metering_backend=OpenAIChatImageBackend,
    ),
    "openrouter-images": EndpointSpec(
        key="openrouter-images",
        media_type="image",
        family="openrouter",
        display_name_key="endpoint_openrouter_images_display",
        request_method="POST",
        # OpenRouter unified image endpoint: T2I and I2I both hit /images (no /images/edits)
        request_path_template="/images",
        image_capabilities=frozenset({ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE}),
        build_backend=_build_openrouter_images,
        requests=_OPENROUTER_IMAGES_REQUESTS,
        metering_backend=OpenRouterImageBackend,
    ),
    "gemini-image": EndpointSpec(
        key="gemini-image",
        media_type="image",
        family="google",
        display_name_key="endpoint_gemini_image_display",
        request_method="POST",
        request_path_template="/v1beta/models/{model}:generateContent",
        image_capabilities=frozenset({ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE}),
        build_backend=_build_gemini_image,
        requests=_GEMINI_GENERATE_REQUESTS,
        metering_backend=GeminiImageBackend,
    ),
    "openai-video": EndpointSpec(
        key="openai-video",
        media_type="video",
        family="openai",
        display_name_key="endpoint_openai_video_display",
        request_method="POST",
        request_path_template="/v1/videos",
        build_backend=_build_openai_video,
        requests=_OPENAI_VIDEO_REQUESTS,
        metering_backend=OpenAIVideoBackend,
        describe_video=OpenAIVideoBackend.describe_video_endpoint,
    ),
    **{
        key: EndpointSpec(
            key=key,
            media_type="video",
            family="ark",
            display_name_key=f"endpoint_{key.replace('-', '_')}_display",
            request_method="POST",
            request_path_template="/api/v3/contents/generations/tasks",
            build_backend=partial(_build_ark_seedance, endpoint=key),
            requests=_ARK_SEEDANCE_REQUESTS,
            metering_backend=backend_class,
            describe_video=backend_class.describe_video_endpoint,
        )
        for key, backend_class in SEEDANCE_BACKENDS.items()
    },
    **{
        key: EndpointSpec(
            key=key,
            media_type="image",
            family="ark",
            display_name_key=f"endpoint_{key.replace('-', '_')}_display",
            request_method="POST",
            # Text-to-image and generation with reference images both go via /images/generations; reference images go into the JSON image field in Ark format
            request_path_template="/api/v3/images/generations",
            image_capabilities=frozenset({ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE}),
            build_backend=partial(_build_ark_seedream, endpoint=key),
            requests=_ARK_SEEDREAM_REQUESTS,
            metering_backend=backend_class,
        )
        for key, backend_class in SEEDREAM_BACKENDS.items()
    },
    **{
        key: EndpointSpec(
            key=key,
            media_type="video",
            family="vidu",
            display_name_key="endpoint_" + key.replace("-", "_") + "_display",
            request_method="POST",
            request_path_template="/ent/v2/img2video",
            build_backend=partial(_build_vidu_video, endpoint=key),
            requests=_VIDU_VIDEO_REQUESTS,
            metering_backend=backend,
            describe_video=backend.describe_video_endpoint,
        )
        for key, backend in VIDU_BACKENDS.items()
    },
    **{
        key: EndpointSpec(
            key=key,
            media_type="image",
            family="dashscope",
            display_name_key=f"endpoint_{key.replace('-', '_')}_display",
            request_method="POST",
            request_path_template="/api/v1/services/aigc/multimodal-generation/generation",
            image_capabilities=frozenset({ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE}),
            build_backend=partial(_build_dashscope_image, endpoint=key),
            requests=_DASHSCOPE_GENERATION_REQUESTS,
            metering_backend=backend_class,
        )
        for key, backend_class in DASHSCOPE_IMAGE_BACKENDS.items()
    },
    "openai-tts": EndpointSpec(
        key="openai-tts",
        media_type="audio",
        family="openai",
        display_name_key="endpoint_openai_tts_display",
        request_method="POST",
        request_path_template="/v1/audio/speech",
        build_backend=_build_openai_tts,
        requests=_OPENAI_TTS_REQUESTS,
    ),
    "dashscope-tts": EndpointSpec(
        key="dashscope-tts",
        media_type="audio",
        family="dashscope",
        display_name_key="endpoint_dashscope_tts_display",
        request_method="POST",
        request_path_template="/api/v1/services/aigc/multimodal-generation/generation",
        build_backend=_build_dashscope_tts,
        requests=_DASHSCOPE_GENERATION_REQUESTS,
    ),
    "dashscope-speech-synthesizer": EndpointSpec(
        key="dashscope-speech-synthesizer",
        media_type="audio",
        family="dashscope",
        display_name_key="endpoint_dashscope_speech_synthesizer_display",
        request_method="POST",
        request_path_template=f"/api/v1{SPEECH_SYNTHESIZER_PATH}",
        build_backend=partial(
            _build_dashscope_tts,
            backend_class=DashScopeSpeechSynthesizerBackend,
            requests=_DASHSCOPE_SPEECH_SYNTHESIZER_REQUESTS,
        ),
        requests=_DASHSCOPE_SPEECH_SYNTHESIZER_REQUESTS,
    ),
    "gemini-video": EndpointSpec(
        key="gemini-video",
        media_type="video",
        family="google",
        display_name_key="endpoint_gemini_video_display",
        request_method="POST",
        request_path_template="/v1beta/models/{model}:predictLongRunning",
        build_backend=_build_gemini_video,
        requests=_GEMINI_VIDEO_REQUESTS,
        metering_backend=GeminiVideoBackend,
        describe_video=GeminiVideoBackend.describe_video_endpoint,
    ),
    "gemini-interactions-video": EndpointSpec(
        key="gemini-interactions-video",
        media_type="video",
        family="google",
        display_name_key="endpoint_gemini_interactions_video_display",
        request_method="POST",
        request_path_template="/v1beta/interactions",
        build_backend=partial(
            _build_gemini_video,
            backend_class=GeminiInteractionsVideoBackend,
            requests=_GEMINI_INTERACTIONS_VIDEO_REQUESTS,
        ),
        requests=_GEMINI_INTERACTIONS_VIDEO_REQUESTS,
        metering_backend=GeminiInteractionsVideoBackend,
        describe_video=GeminiInteractionsVideoBackend.describe_video_endpoint,
    ),
    "minimax-tts": EndpointSpec(
        key="minimax-tts",
        media_type="audio",
        family="minimax",
        display_name_key="endpoint_minimax_tts_display",
        request_method="POST",
        request_path_template="/v1/t2a_v2",
        build_backend=_build_minimax_tts,
        requests=_MINIMAX_TTS_REQUESTS,
    ),
    # YouReel (owner 2026-11-17): ElevenLabs speech, base URL https://api.elevenlabs.io, key from the account
    "elevenlabs-tts": EndpointSpec(
        key="elevenlabs-tts",
        media_type="audio",
        family="elevenlabs",
        display_name_key="endpoint_elevenlabs_tts_display",
        request_method="POST",
        request_path_template="/v1/text-to-speech/{voice}",
        build_backend=_build_elevenlabs_tts,
        requests=_ELEVENLABS_TTS_REQUESTS,
    ),
    "gemini-tts": EndpointSpec(
        key="gemini-tts",
        media_type="audio",
        family="google",
        display_name_key="endpoint_gemini_tts_display",
        request_method="POST",
        request_path_template="/v1beta/models/{model}:generateContent",
        build_backend=_build_gemini_tts,
        requests=_GEMINI_GENERATE_REQUESTS,
    ),
    **{
        endpoint: EndpointSpec(
            key=endpoint,
            media_type="video",
            family="dashscope",
            display_name_key="endpoint_" + endpoint.replace("-", "_") + "_display",
            request_method="POST",
            request_path_template="/api/v1/services/aigc/video-generation/video-synthesis",
            build_backend=partial(_build_dashscope_async_video, endpoint=endpoint),
            requests=_DASHSCOPE_ASYNC_VIDEO_REQUESTS,
            metering_backend=backend,
            describe_video=backend.describe_video_endpoint,
        )
        for endpoint, backend in DASHSCOPE_VIDEO_BACKENDS.items()
    },
    "minimax-image": EndpointSpec(
        key="minimax-image",
        media_type="image",
        family="minimax",
        display_name_key="endpoint_minimax_image_display",
        request_method="POST",
        request_path_template="/image_generation",
        image_capabilities=frozenset({ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE}),
        build_backend=_build_minimax_image,
        requests=_MINIMAX_IMAGE_REQUESTS,
        metering_backend=MiniMaxImageBackend,
    ),
    "minimax-h3-image": EndpointSpec(
        key="minimax-h3-image",
        media_type="image",
        family="minimax",
        display_name_key="endpoint_minimax_h3_image_display",
        request_method="POST",
        request_path_template=MINIMAX_H3_GENERATIONS_PATH,
        image_capabilities=frozenset({ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE}),
        build_backend=_build_minimax_h3_image,
        requests=_MINIMAX_H3_IMAGE_REQUESTS,
        metering_backend=MiniMaxH3ImageBackend,
    ),
    **{
        key: EndpointSpec(
            key=key,
            media_type="image",
            family="kling",
            display_name_key="endpoint_" + key.replace("-", "_") + "_display",
            request_method="POST",
            request_path_template="/v1/images/generations",
            image_capabilities=backend.CHANNEL_CAPABILITIES,
            build_backend=partial(_build_kling_image, endpoint=key),
            requests=_KLING_IMAGE_REQUESTS,
            metering_backend=backend,
        )
        for key, backend in KLING_IMAGE_BACKENDS.items()
    },
    "kling-image-model-path": EndpointSpec(
        key="kling-image-model-path",
        media_type="image",
        family="kling",
        display_name_key="endpoint_kling_image_model_path_display",
        request_method="POST",
        request_path_template="/image-generation/{model}",
        image_capabilities=KlingModelPathImageBackend.CHANNEL_CAPABILITIES,
        build_backend=_build_kling_model_path_image,
        requests=_KLING_MODEL_PATH_IMAGE_REQUESTS,
        metering_backend=KlingModelPathImageBackend,
    ),
    **{
        key: EndpointSpec(
            key=key,
            media_type="video",
            family="kling",
            display_name_key="endpoint_" + key.replace("-", "_") + "_display",
            request_method="POST",
            # No first frame → text2video, first frame → image2video (with optional end frame), multi-image subjects → multi-image2video (R2V)
            request_path_template="/v1/videos/{text2video,image2video,multi-image2video}",
            build_backend=partial(_build_kling_video, endpoint=key),
            requests=_KLING_VIDEO_REQUESTS,
            metering_backend=backend,
            describe_video=backend.describe_video_endpoint,
        )
        for key, backend in KLING_BACKENDS.items()
    },
    "kling-video-model-path": EndpointSpec(
        key="kling-video-model-path",
        media_type="video",
        family="kling",
        display_name_key="endpoint_kling_video_model_path_display",
        request_method="POST",
        request_path_template="/{text-to-video,image-to-video}/{model}",
        build_backend=_build_kling_model_path_video,
        requests=_KLING_MODEL_PATH_VIDEO_REQUESTS,
        metering_backend=KlingModelPathVideoBackend,
        describe_video=KlingModelPathVideoBackend.describe_video_endpoint,
    ),
}


def validate_video_caps_declaration(spec: EndpointSpec) -> None:
    """Validate a single spec's reference image limit source: caps_fn, if declared, must be callable; a video endpoint must have
    exactly one of "int cap" XOR "caps_fn not None", with a non-negative int cap; non-video endpoints have both None.
    Misconfigurations (caps_fn set to a non-callable, a multi-model shared endpoint missing caps_fn, both declared, or a negative
    cap declared) fail fast at construction rather than waiting for the resolver to raise at request time.

    The built-in registry passes this check entry by entry at import time; declarative endpoints pass it right after being built
    in declarative_endpoint_spec; specs from every source go through the same invariant, so the capability layer need not care where a spec came from.
    """
    key = spec.key
    cap = spec.video_max_reference_images
    caps_fn = spec.describe_video
    has_int = cap is not None
    # The resolver runs it as caps_fn(model_id), so it must be callable. Non-empty non-callable values like strings/integers must be
    # blocked at import time rather than let through to blow up in the resolver at request time, in line with this function's fail-fast intent.
    if caps_fn is not None and not callable(caps_fn):
        raise ValueError(f"endpoint {key!r} declares non-callable video_caps_for_model: {caps_fn!r}")
    has_fn = callable(caps_fn)
    if spec.media_type == "video":
        if has_int == has_fn:
            raise ValueError(
                f"video endpoint {key!r} must declare exactly one of video_max_reference_images "
                f"(int) or video_caps_for_model (callable), got "
                f"video_max_reference_images={cap!r}, "
                f"describe_video={caps_fn!r}"
            )
        if cap is not None and cap < 0:
            # The int cap is a hard limit on reference image count; a negative number downstream would act as a negative slice references[:-1],
            # wrongly dropping the last image instead of trimming to 0 → blocked at construction, so the resolver's int branch always gets a valid non-negative number.
            raise ValueError(f"video endpoint {key!r} declares negative video_max_reference_images: {cap}")
    elif has_int or has_fn:
        raise ValueError(
            f"non-video endpoint {key!r} must not declare video caps, got "
            f"video_max_reference_images={cap!r}, "
            f"describe_video={caps_fn!r}"
        )


#: Match only the placeholder itself: a hard-coded address that happens to contain the text "base_url" (e.g. https://api.test/base_url/video)
#: does not require the provider to fill in an address.
_BASE_URL_PLACEHOLDER = re.compile(r"\{\{\s*base_url\s*\}\}")


def declarative_requires_base_url(definition: Mapping[str, Any]) -> bool:
    """Whether this definition requires the provider to have filled in base_url.

    All three request section URLs are checked, not just submit: a definition whose submit hard-codes an absolute address while
    only poll references base_url is valid, and checking only submit would let such endpoints run until after the paid submit
    succeeded, only to fail when poll renders a relative address without a scheme.

    The assembly closure and callers (e.g. input validation of the test-connection route) share this one check: the assembly
    layer raises a ValueError without an i18n key, so the user-facing path must give a translatable rejection by this check before assembly.
    """
    return any(_BASE_URL_PLACEHOLDER.search(url) for url in request_urls(definition))


def declarative_requires_api_key(definition: Mapping[str, Any]) -> bool:
    """Whether this definition requires the caller to provide api_key.

    The validator guarantees a non-empty ``auth`` references the api_key placeholder at least once and api_key appears only in
    the auth section, so checking whether the auth section is empty suffices. Together with :func:`declarative_requires_base_url`
    it is the seam for credential necessity: a definition where both are false (empty auth and all three section URLs hard-coded
    absolute addresses) can be called without any credentials.
    """
    return bool(definition.get("auth"))


def _require_declarative_base_url(definition: Mapping[str, Any], provider: ProviderConnection) -> None:
    if declarative_requires_base_url(definition) and not provider.base_url:
        raise ValueError("Declarative call endpoint requires base_url")


def _build_declarative_video(
    definition: Mapping[str, Any],
) -> BackendBuilder:
    """Backend construction closure of declarative video endpoints."""

    def build(
        provider: ProviderConnection, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
    ) -> CustomVideoBackend:
        _require_declarative_base_url(definition, provider)
        delegate = DeclarativeVideoBackend(
            api_key=provider.api_key,
            base_url=provider.base_url,
            model=model_id,
            definition=definition,
            provider=provider.provider_id,
            path_overrides=path_overrides,
        )
        return CustomVideoBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)

    return build


def _build_declarative_image(
    definition: Mapping[str, Any],
) -> BackendBuilder:
    """Backend construction closure of declarative image endpoints."""

    def build(
        provider: ProviderConnection, model_id: str, path_overrides: PathOverrides = NO_PATH_OVERRIDES
    ) -> CustomImageBackend:
        _require_declarative_base_url(definition, provider)
        delegate = DeclarativeImageBackend(
            api_key=provider.api_key,
            base_url=provider.base_url,
            model=model_id,
            definition=definition,
            provider=provider.provider_id,
            path_overrides=path_overrides,
        )
        return CustomImageBackend(provider_id=provider.provider_id, delegate=delegate, model=model_id)

    return build


#: Display names (frontend i18n keys) of the three request sections of declarative definitions, and the placeholders usable in
#: override paths: only values the request itself already has; submit has only the model name, poll adds a task id, second fetch adds a result id.
_DECLARATIVE_REQUESTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "submit": ("cp_request_submit", ("model",)),
    "poll": ("cp_request_poll", ("model", "task_id")),
    "result": ("cp_request_result", ("model", "result_id", "task_id")),
}
_BASE_URL_PREFIX = re.compile(r"^\s*\{\{\s*base_url\s*\}\}")


def declarative_requests(definition: Mapping[str, Any]) -> tuple[EndpointRequest, ...]:
    """Requests with overridable paths in a declarative definition: the sections whose URL starts with ``{{ base_url }}``.

    Sections with hard-coded absolute addresses have no path to replace and get no request name (``docs/adr/0101``); artifact
    URLs taken from responses are not request sections of the definition and are not included anyway. Placeholders already used
    in the default path are allowed as well.
    """
    rule = "strip_version" if strips_base_url_version(definition) else "as_is"
    requests: list[EndpointRequest] = []
    for section in REQUEST_SECTIONS:
        node = definition.get(section)
        if not isinstance(node, Mapping):
            continue
        url = str(node.get("url", ""))
        prefix = _BASE_URL_PREFIX.match(url)
        if prefix is None:
            continue
        default_path = url[prefix.end() :]
        display_name_key, placeholders = _DECLARATIVE_REQUESTS[section]
        requests.append(
            EndpointRequest(
                name=section,
                display_name_key=display_name_key,
                default_path=default_path,
                placeholders=tuple(sorted({*placeholders, *placeholder_names(default_path)})),
                base_url_rule=rule,
            )
        )
    return tuple(requests)


def declarative_endpoint_spec(
    key: str,
    definition: Mapping[str, Any],
    *,
    source: Literal["builtin", "custom"] = "builtin",
) -> EndpointSpec:
    """Derive an EndpointSpec from a declarative definition. Pure function: no DB reads, no requests.

    Bundled definitions (``builtin_endpoints/*.json``) and user definitions (``custom_endpoint`` table) go through the same
    projection: the definitions are equally expressive, and two implementations would only quietly diverge in places like
    capability defaults. The only difference is the family attribution decided by ``source``: bundled endpoints' family is the
    first key segment (protocol origin); user endpoints' protocol is described by the definition itself, with no external family to attribute.

    The media type is read via :func:`definition_media_type`, the same reading as the market index and mirror columns, and
    decides whether the backend goes through the image or video channel.

    Capabilities are declared explicitly and fully by the definition, independent of model. Video goes through the
    video_caps_for_model "all four fields declared" path (returning the same constant), rather than video_max_reference_images,
    which can only express the reference image limit; image capabilities are read together with the backend via
    :func:`image_capabilities_from_definition`, so the pre-generation gate and the projection here cannot diverge.
    """
    media_type = definition_media_type(definition)
    is_video = media_type == "video"
    description = decode_definition(definition) if media_type in ("image", "video") else None
    spec = EndpointSpec(
        key=key,
        media_type=media_type,
        family=CUSTOM_ENDPOINT_FAMILY if source == "custom" else declarative_family(key),
        # Display names of declarative endpoints come from meta.name, not the i18n catalog (see EndpointSpec.display_name).
        display_name_key="",
        source=source,
        request_method=definition["submit"]["method"],
        request_path_template=declarative_request_path(definition),
        build_backend=_build_declarative_video(definition) if is_video else _build_declarative_image(definition),
        image_capabilities=None if is_video else image_capabilities_from_definition(definition),
        describe_image=description if media_type == "image" else None,
        describe_video=(lambda _model_id, _entry: description) if is_video and description is not None else None,
        definition=definition,
        requests=declarative_requests(definition),
    )
    # The built-in registry passes the same invariant entry by entry at import time (see _validate_registry); user definitions are
    # built on the fly with no import time to rely on, so they pass it at construction; specs from both sources thus need no
    # different treatment by the capability layer.
    validate_video_caps_declaration(spec)
    return spec


def _build_comfyui_runtime(
    definition: Mapping[str, Any],
) -> BackendBuilder:
    """Backend construction closure of ComfyUI endpoints, branching on the ``media_type`` the definition declares.

    The same thing for both kinds: whether a workflow produces images or video only the definition itself knows (the key prefix
    can't tell), and the two channels each have their own backend protocol and wrapper class. A media type other than these two
    raises a ``ComfyuiError`` with a failure code: the schema only lets these two values through, so reaching here means the DB was
    edited by hand; the worker then records the task as a structured failure, with the message rendered per language on the read
    side; storing raw text would show non-Chinese users a Chinese sentence in the task list. It borrows
    ``provider_unsupported_media`` instead of a new code: it says exactly "this provider cannot do this kind of generation", and
    the read side's ``CONFIGURE_PROVIDER`` pointer fits too.

    It does not raise ``ValueError``: that already means "unknown endpoint" at this layer, and several ``except ValueError``
    along the way would downgrade it to "endpoint no longer exists", when actually the endpoint is valid and only its media type
    is not one of the two this layer knows.

    The image path's wrapper stays a pure forwarder (``CustomImageBackend`` only overrides name / model anyway): capability
    injection is a video-specific form (system judgement ⊕ user override), while ``capability_overrides`` is closed entirely for
    the ComfyUI protocol (``docs/adr/0081``); image capabilities are derived only from the binding table, with no second source to layer on.
    """

    def build(
        provider: ProviderConnection, model_id: str, _path_overrides: PathOverrides = NO_PATH_OVERRIDES
    ) -> CustomImageBackend | CustomVideoBackend:
        media_type = str(definition.get("media_type"))
        if media_type not in ("image", "video"):
            raise ComfyuiError("provider_unsupported_media", provider_id=provider.provider_id, media_type=media_type)
        if not provider.base_url:
            raise ValueError("ComfyUI call endpoint requires base_url")
        if media_type == "image":
            image_delegate = ComfyuiImageBackend(
                provider_id=provider.provider_id,
                model=model_id,
                base_url=provider.base_url,
                api_key=provider.api_key,
                definition=definition,
            )
            return CustomImageBackend(provider_id=provider.provider_id, delegate=image_delegate, model=model_id)
        video_delegate = ComfyuiVideoBackend(
            provider_id=provider.provider_id,
            model=model_id,
            base_url=provider.base_url,
            api_key=provider.api_key,
            definition=definition,
        )
        return CustomVideoBackend(provider_id=provider.provider_id, delegate=video_delegate, model=model_id)

    return build


def comfyui_endpoint_spec(key: str, definition: Mapping[str, Any]) -> EndpointSpec:
    """Derive an EndpointSpec from a ComfyUI definition. Pure function: no DB reads, no requests.

    The media type is read via :func:`definition_media_type` from the ``media_type`` the definition itself declares: only the
    workflow knows whether it produces images or video. Capabilities are all derived from node bindings (``docs/adr/0082``),
    neither looking at the model name nor reading capability declarations in the definition (there is no such section): the
    capabilities are the same for every model, because there is only one workflow, and renaming a model row doesn't change what it can do.

    Implemented in this module rather than the ``comfyui`` subpackage: the subpackage is bound by an import contract of "not
    depending on the declarative runtime", while ``EndpointSpec`` and its invariants are here, and a subpackage reaching this
    module would indirectly reach the declarative backend. The derivation itself is in the subpackage's ``comfyui.capabilities``:
    it depends only on the binding table and the workflow, unrelated to ``EndpointSpec``; boxing for each of the two media types
    borrows the one in the corresponding backend module, which the backend's own capability declaration also uses.
    """
    media_type = definition_media_type(definition)
    is_video = media_type == "video"
    description = decode_definition(definition) if media_type in ("image", "video") else None
    spec = EndpointSpec(
        key=key,
        media_type=media_type,
        family=CUSTOM_ENDPOINT_FAMILY,
        # Display name comes from meta.name, handled the same as declarative endpoints (see EndpointSpec.display_name).
        display_name_key="",
        source="custom",
        # The submit form is fixed: a whole workflow is POSTed to /prompt, with no path segment varying by model and no configurable
        # method; neither is a value in the definition, so they are written at the projection rather than read from the definition.
        request_method="POST",
        request_path_template="/prompt",
        build_backend=_build_comfyui_runtime(definition),
        image_capabilities=None if is_video else binding_image_capabilities(definition),
        describe_image=description if media_type == "image" else None,
        describe_video=(lambda _model_id, _entry: description) if is_video and description is not None else None,
        definition=definition,
    )
    validate_video_caps_declaration(spec)
    return spec


def merge_builtin_definitions(registry: dict[str, EndpointSpec], directory: Path | None = None) -> None:
    """Merge bundled declarative definitions into the registry. Keys share a namespace with Python built-ins; duplicates are rejected.

    Invalid definitions, a missing directory and key conflicts all raise at import time: a load failure that keeps the process
    from starting is better than running with an endpoint that can't build a backend until the moment a user starts a generation.
    """
    definitions = builtin_definitions() if directory is None else load_builtin_definitions(directory)
    for key, definition in definitions.items():
        if key in registry:
            raise BuiltinDefinitionError(f"Bundled definition {key}.json has a built-in key that duplicates an existing endpoint")
        registry[key] = declarative_endpoint_spec(key, definition)


merge_builtin_definitions(ENDPOINT_REGISTRY)


ENDPOINT_KEYS_BY_MEDIA_TYPE: dict[str, tuple[str, ...]] = {
    media_type: tuple(k for k, s in ENDPOINT_REGISTRY.items() if s.media_type == media_type)
    for media_type in {s.media_type for s in ENDPOINT_REGISTRY.values()}
}


def _validate_registry() -> None:
    """Validate the built-in registry's invariants at import time."""
    for key, spec in ENDPOINT_REGISTRY.items():
        # ce- is the key prefix of custom call endpoints, allocated from the DB auto-increment id. A built-in key using that prefix would
        # break the uniqueness of resolve's prefix split; the two namespaces share a domain but never overlap precisely because of this invariant.
        if is_custom_endpoint(key):
            raise ValueError(f"builtin endpoint key {key!r} must not use the custom endpoint prefix")
        validate_video_caps_declaration(spec)
        if spec.media_type == "text":
            spec.text_description()
        if spec.media_type == "image":
            spec.image_description()


_validate_registry()


def get_endpoint_spec(endpoint: str) -> EndpointSpec:
    spec = ENDPOINT_REGISTRY.get(endpoint)
    if spec is None:
        raise ValueError(f"unknown endpoint: {endpoint!r}")
    return spec


def endpoint_to_media_type(endpoint: str) -> str:
    return get_endpoint_spec(endpoint).media_type


def static_media_type(endpoint: str) -> str:
    """Decide a built-in endpoint's media type without reading the DB; ``ce-`` keys are rejected here.

    A custom endpoint's media type is decided by its definition (read differently per ``kind``); the key prefix implies no media
    type. The endpoint column of a model row may hold either kind of key; places that split media type by endpoint always first
    get the spec via ``endpoint_resolution.resolve_endpoint_spec``, then read ``EndpointSpec.media_type``.

    Raises:
        ValueError: a ``ce-`` key was passed (the definition must be read), or the built-in registry has no such key.



    Raises:
    """
    # Lazy import: builtin_definitions consumes this module's registry; a module-level import would form a cycle.
    from lib.custom_provider import is_custom_endpoint

    if is_custom_endpoint(endpoint):
        raise ValueError(f"custom endpoint media type comes from its definition: {endpoint!r}")
    return endpoint_to_media_type(endpoint)


def endpoint_to_image_capabilities(endpoint: str) -> frozenset[ImageCapability]:
    """Return the capability set of an image endpoint. Raises ValueError for non-image endpoints."""
    spec = get_endpoint_spec(endpoint)
    if spec.image_capabilities is None:
        raise ValueError(f"endpoint {endpoint!r} is not an image endpoint")
    return spec.image_capabilities


def endpoint_reference_image_limit(spec: EndpointSpec) -> int | None:
    """图片端点静态声明的参考图上限（通道事实），与端点单一能力描述同源。"""
    if spec.media_type != "image":
        return None
    description = spec.image_description()
    limit = description.limits.get("max_reference_images")
    if limit is None:
        limit = description.defaults.get("max_reference_images")
    return int(limit) if isinstance(limit, int) and limit > 0 else None


def endpoint_accepts_explicit_quality(spec: EndpointSpec) -> bool:
    """图片端点是否接受显式画质（通道事实），与端点单一能力描述同源。"""
    return spec.media_type == "image" and "explicit_quality" in spec.image_description().slots


def list_endpoints_by_media_type(media_type: str) -> list[EndpointSpec]:
    return [ENDPOINT_REGISTRY[k] for k in ENDPOINT_KEYS_BY_MEDIA_TYPE.get(media_type, ())]


_ENDPOINT_SPEC_EXCLUDED_FIELDS = frozenset(
    {"build_backend", "describe_text", "describe_image", "describe_video", "metering_backend", "definition"}
)


def endpoint_spec_to_dict(spec: EndpointSpec) -> dict:
    """把 EndpointSpec 转成可序列化的纯数据 dict（剥掉不可 JSON 化的 build_backend 闭包与内部描述）。"""
    from dataclasses import fields

    data = {
        f.name: asdict(value) if is_dataclass(value) and not isinstance(value, type) else value
        for f in fields(spec)
        if f.name not in _ENDPOINT_SPEC_EXCLUDED_FIELDS
        for value in (getattr(spec, f.name),)
    }
    data["requests"] = tuple(asdict(request) for request in spec.requests)
    data["end_image_capable"] = spec.end_image_capable
    data["reference_audio_capable"] = spec.reference_audio_capable
    data["kind"] = spec.kind
    data["display_name"] = spec.display_name
    # Projection of parameter constraints: the UI uses it to disable resolution / duration controls and write empty placeholders, with criteria from the same source as the execution layer.
    data["size_fixed"] = spec.size_fixed
    data["duration_fixed"] = spec.duration_fixed
    data["duration_frame_rate_missing"] = spec.duration_frame_rate_missing
    data["duration_tier_empty"] = spec.duration_tier_empty
    data["native_resolution"] = spec.native_resolution
    if spec.image_capabilities is not None:
        data["image_capabilities"] = sorted(c.value for c in spec.image_capabilities)
    else:
        data["image_capabilities"] = None
    return data
