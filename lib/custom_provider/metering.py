"""自定义供应商调用按用量契约上报的计量（docs/adr/0100）。

自定义供应商的调用通道大多复用内置调用通道的实现，计量就取那条通道的声明：视频取 ``metered_usage``，图片的
预估取 ``estimate_usage``，结算时图片通道自己在结果里带 ``usage``。声明式视频端点按定义上报。其余通道（ComfyUI、
声明式图片）没有声明，按通用口径上报：视频报发出的时长、分辨率与是否有声，图片报一张输出与
参考图张数；图片通道有声明时也补上这两项张数。计量项的单价由对应条目的价目表决定，价目表不按它计价的计数类
计量项不计费。

结算与预估走同一组函数，两边口径一致。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol, cast

from arcreel_market_core.endpoint_definition import COMFYUI_KIND
from arcreel_market_core.video_backend_contract import VideoGenerationRequest, VideoGenerationResult
from lib.backends.image_backends.base import ImageRequestFacts, per_image_usage
from lib.backends.video_backends.metering import video_usage
from lib.billing.catalog_pricing import price_custom_call
from lib.billing.metering import Cost, Usage
from lib.custom_provider import is_custom_provider
from lib.db.repositories.custom_provider_repo import CustomModelPricing, CustomProviderRepository

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from arcreel_catalog_core import CatalogEntry
    from lib.custom_provider.endpoints import EndpointSpec

logger = logging.getLogger(__name__)


class VideoMetering(Protocol):
    """视频调用通道的计量声明：``(API 模型名, 请求, 结果, entry=模型对应的条目)``，见 :mod:`lib.backends.video_backends.metering`。"""

    def __call__(
        self,
        model: str,
        request: VideoGenerationRequest,
        result: VideoGenerationResult | None,
        /,
        *,
        entry: CatalogEntry | None = None,
    ) -> Usage: ...


def generic_video_usage(request: VideoGenerationRequest, result: VideoGenerationResult | None = None) -> Usage:
    """Video channels without declared metering report the generic way: sent duration, resolution tier and whether there is audio."""
    return video_usage(
        request,
        result,
        seconds=request.duration_seconds,
        resolution=request.resolution,
        audio=request.generate_audio,
    )


def generic_image_usage(reference_count: int | None) -> Usage:
    """Image channels without declared metering report the generic way: one output and the reference image count (not reported when unknown)."""
    return per_image_usage(output_images=1, input_images=reference_count)


def with_image_counts(usage: Usage | None, reference_count: int | None) -> Usage:
    """Add generic image counts to the image usage reported by the call channel: metered items the channel already reported are kept as is.

    Models on the same call channel may be priced per token (e.g. gpt-image-2) or per image (e.g. Seedream forwarded by a relay
    via the OpenAI Images protocol). With counts added, per-image entries find their usage; per-token entries have no count items
    like image count and are not billed for them.
    """
    counts = generic_image_usage(reference_count)
    if usage is None:
        return counts
    return Usage(
        quantities={**counts.quantities, **usage.quantities},
        dimensions=dict(usage.dimensions),
        text=usage.text,
    )


def video_metering_for(metering_backend: object | None, definition: object | None) -> VideoMetering | None:
    """The endpoint's video metering function: ``metered_usage`` on the built-in call channel class, or the declarative definition; ``None`` when neither."""
    if metering_backend is not None:
        metered = getattr(metering_backend, "metered_usage", None)
        if callable(metered):
            return cast("VideoMetering", metered)
    if isinstance(definition, Mapping) and definition.get("kind") != COMFYUI_KIND:
        from lib.custom_provider.declarative_backend import declarative_video_usage

        frozen = definition

        def _declarative(
            model: str,
            request: VideoGenerationRequest,
            result: VideoGenerationResult | None,
            /,
            *,
            entry: CatalogEntry | None = None,
        ) -> Usage:
            del model, entry
            return declarative_video_usage(frozen, request, result)

        return _declarative
    return None


def custom_video_usage(
    metering: VideoMetering | None,
    model: str,
    request: VideoGenerationRequest,
    result: VideoGenerationResult | None = None,
    *,
    entry: CatalogEntry | None = None,
) -> Usage:
    """一次自定义视频请求的计量：调用通道认得这个模型时取它的声明，认不得（抛 ``ValueError``）或没有声明时取通用口径。

    ``entry`` 是模型对应的条目（条目绑定优先，见 :func:`lib.custom_provider.model_facts.model_entry`），调用通道按它
    认定模型，与能力和请求构造同一个；请求里仍是 API 模型名 ``model``。
    """
    if metering is not None:
        try:
            usage = metering(model, request, result, entry=entry)
            return _with_video_audio(usage, request, result)
        except (ValueError, KeyError):
            logger.debug("The call channel does not know the metering of model %s, reporting with the generic basis", model, exc_info=True)
    return _with_video_audio(generic_video_usage(request, result), request, result)


def _with_video_audio(usage: Usage, request: VideoGenerationRequest, result: VideoGenerationResult | None) -> Usage:
    """模型确定无声时按无声，其余保留通道档位与实际回报；未携带能力时保留通道口径。"""
    if request.billed_audio is not None:
        return replace(usage, dimensions={**usage.dimensions, "audio": request.billed_audio})
    caps = request.video_capabilities
    if caps is None:
        return usage
    mode = caps.audio_track_for_route("r2v" if request.reference_images else "i2v")
    audio = mode.output_audio(request.generate_audio)
    channel_audio = usage.dimensions.get("audio")
    if mode.has_audio_track and mode.audio_switch_controllable and isinstance(channel_audio, bool):
        audio = channel_audio
    if mode.has_audio_track and result is not None and result.generate_audio is not None:
        audio = result.generate_audio
    return replace(usage, dimensions={**usage.dimensions, "audio": audio})


def custom_image_estimate(metering_backend: object | None, facts: ImageRequestFacts) -> Usage:
    """Estimated usage of one custom image request: the call channel's ``estimate_usage`` with counts added when it has one (see :func:`with_image_counts`),
    otherwise generic.
    """
    estimate = getattr(metering_backend, "estimate_usage", None) if metering_backend is not None else None
    usage: Usage | None = None
    if callable(estimate):
        try:
            estimated = estimate(facts)
        except (ValueError, KeyError):
            logger.debug("The call channel does not know the estimated usage of model %s, using the generic basis", facts.model, exc_info=True)
        else:
            usage = estimated if isinstance(estimated, Usage) else None
    return with_image_counts(usage, facts.reference_count)


@dataclass(frozen=True, slots=True)
class CustomPriceSource:
    """The two items custom provider model pricing must read from the DB: the model row's pricing basis (multiplier, entry binding) and the call endpoint's metering declaration.

    ``endpoint_spec`` being ``None`` means the model row or endpoint cannot be resolved; metering is generic.
    """

    pricing: CustomModelPricing
    endpoint_spec: EndpointSpec | None = None

    def video_usage(self, model: str, request: VideoGenerationRequest) -> Usage:
        """一次视频请求的预估用量，与结算同一组计量声明。

        请求没带能力时补上系统判定叠加用户覆盖后的能力，与执行时 ``CustomVideoBackend`` 注入的那份同源；
        系统判定不可得时按不带能力计量。调用通道按模型对应的条目（条目绑定优先）认定模型，与执行时工厂交给
        调用通道的条目同一个。
        """
        spec = self.endpoint_spec
        if spec is None:
            return custom_video_usage(None, model, request)
        from lib.custom_provider.model_facts import model_entry

        entry = model_entry(model, spec.media_type, self.pricing.entry_binding)
        if request.video_capabilities is None and self.pricing.endpoint:
            from lib.custom_provider.capabilities import synthesize_video_capabilities

            try:
                caps = synthesize_video_capabilities(
                    endpoint=self.pricing.endpoint,
                    model_id=model,
                    overrides=self.pricing.capability_overrides,
                    endpoint_spec=spec,
                    entry_binding=self.pricing.entry_binding,
                )
            except ValueError:
                logger.debug("Could not determine the video capabilities of custom model %s, estimating without capabilities", model, exc_info=True)
            else:
                request = replace(request, video_capabilities=caps)
        return custom_video_usage(
            video_metering_for(spec.metering_backend, spec.definition), model, request, entry=entry
        )

    def image_usage(self, facts: ImageRequestFacts) -> Usage:
        """一次图片请求的预估用量。调用通道按模型对应的条目（条目绑定优先）估算，与执行时工厂交给调用通道的条目同一个。"""
        from lib.custom_provider.model_facts import model_entry

        facts = replace(facts, entry=model_entry(facts.model, "image", self.pricing.entry_binding))
        return custom_image_estimate(self.endpoint_spec.metering_backend if self.endpoint_spec else None, facts)

    def price(
        self, *, model: str, media_type: str, requests: Sequence[Usage], provider_multiplier: float, estimate: bool
    ) -> Cost:
        """Price by the matching entry's price list and the two-level multipliers, see :func:`lib.billing.catalog_pricing.price_custom_call`."""
        return price_custom_call(
            model=model,
            media_type=media_type,
            entry_binding=self.pricing.entry_binding,
            requests=requests,
            provider_multiplier=provider_multiplier,
            model_multiplier=self.pricing.multiplier,
            estimate=estimate,
        )


async def load_custom_price_source(session: AsyncSession, provider_id: str, model_id: str) -> CustomPriceSource | None:
    """Read a custom provider model's pricing source, the same reads as settlement; ``None`` when not a custom provider."""
    if not is_custom_provider(provider_id):
        return None
    from lib.custom_provider.endpoint_resolution import resolve_endpoint_spec
    from lib.db.repositories.custom_endpoint_repo import CustomEndpointRepository

    pricing = await CustomProviderRepository(session).resolve_pricing(provider_id, model_id)
    spec: EndpointSpec | None = None
    if pricing.endpoint:
        try:
            spec = await resolve_endpoint_spec(pricing.endpoint, CustomEndpointRepository(session).get)
        except ValueError:
            logger.debug("Could not resolve the endpoint of custom model %s/%s, metering with the generic basis", provider_id, model_id, exc_info=True)
    return CustomPriceSource(pricing, spec)
