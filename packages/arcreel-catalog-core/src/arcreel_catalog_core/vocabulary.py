"""Closed sets of catalog data: media types, currencies, meters, and selection dimensions.

These sets are defined in code and catalog data cannot invent its own. When the instance side meets a meter,
selection dimension, or currency outside the sets, the price list containing it is treated as unpriced; the build
side rejects it outright.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal

MediaType = Literal["text", "image", "video", "audio"]
MEDIA_TYPES: Final[tuple[MediaType, ...]] = ("text", "image", "video", "audio")

Currency = Literal["USD", "CNY"]
CURRENCIES: Final[tuple[Currency, ...]] = ("USD", "CNY")

_PER_MILLION: Final = 1_000_000
_PER_TEN_THOUSAND: Final = 10_000

# Category of a meter; it decides what happens when usage is reported but the price list has no such meter:
#
# - ``token``: one token total is reported split into non-overlapping meters (such as uncached input and cache reads).
#   If the unit price of any one is missing, the cost of those tokens cannot be known and the whole charge is recorded as unpriced.
# - ``count``: measured by countable quantities such as calls, duration, image count, and character count, each an independent billing axis
#   (such as a video's seconds and its reference image count). If the price list lacks one, the vendor does not charge for it, and it is not billed.
#:
MeterKind = Literal["token", "count"]


@dataclass(frozen=True)
class MeterSpec:
    """Definition of one meter.

    ``quantity_per_price`` is the count that a unit price applies to: token meters are priced per million tokens,
    character counts per ten thousand characters, and the rest per image, per second, or per call. The free quota is
    counted in the counting unit itself and is unrelated to this conversion. ``kind`` is the meter's category, see
    :data:`MeterKind`.
    """

    media_types: frozenset[MediaType]
    quantity_per_price: int
    kind: MeterKind


def _token(media_types: tuple[MediaType, ...]) -> MeterSpec:
    return MeterSpec(frozenset(media_types), _PER_MILLION, "token")


def _count(media_types: tuple[MediaType, ...], quantity_per_price: int = 1) -> MeterSpec:
    return MeterSpec(frozenset(media_types), quantity_per_price, "count")


# Closed set of meters. Usage of the meters does not overlap: uncached input, cache reads, and the two cache-write tiers sum to total input.
METERS: Final[Mapping[str, MeterSpec]] = MappingProxyType(
    {
        # token: the main meter for text models; text input to image and audio models is also counted by it.
        "uncached_input_tokens": _token(("text", "image", "audio")),
        "cache_read_tokens": _token(("text", "image")),
        "cache_write_5m_tokens": _token(("text",)),
        "cache_write_1h_tokens": _token(("text",)),
        "output_tokens": _token(("text", "image")),
        "audio_input_tokens": _token(("text",)),
        "output_images": _count(("image",)),
        "input_images": _count(("image", "video")),
        "uncached_image_input_tokens": _token(("image",)),
        "image_cache_read_tokens": _token(("image",)),
        "image_output_tokens": _token(("image",)),
        # Video. Video tokens are converted from output seconds and frame size, and are two ways of measuring the same billing axis as seconds, so they are a count meter:
        # an entry priced per second does not take it, and an entry priced per token does not take seconds.
        "output_seconds": _count(("video",)),
        "video_tokens": _count(("video",), _PER_MILLION),
        "input_video_seconds": _count(("video",)),
        "characters": _count(("audio",), _PER_TEN_THOUSAND),
        "audio_output_tokens": _token(("audio",)),
        "requests": _count(MEDIA_TYPES),
    }
)

CJK_DOUBLE_METER: Final = "characters"

ServiceTier = Literal["standard", "flex", "fast"]
SERVICE_TIERS: Final[tuple[ServiceTier, ...]] = ("standard", "flex", "fast")

ReasoningEffort = Literal["off", "low", "medium", "high", "xhigh", "max"]
REASONING_EFFORTS: Final[tuple[ReasoningEffort, ...]] = ("off", "low", "medium", "high", "xhigh", "max")

DimensionKind = Literal["tier", "label", "flag", "seconds", "service_tier"]

# Closed set of selection dimensions and their value shapes. Values come from the request fields actually sent to the provider.
#
# - ``context_tier``: the value is the (exclusive) lower bound of the tier, a non-negative integer, with 0 for the first tier. A request falls into a tier when its
#   total input tokens (including cache reads and writes) exceed that value and do not exceed the next larger value in the price list,
#   and every meter of the whole request takes its unit price from that tier.
# - ``resolution``, ``quality``: non-empty strings.
# - ``audio`` (whether there is sound), ``input_video`` (input shape: whether it includes an input video), ``reference_to_video`` (input shape:
#   whether it is reference-to-video, i.e. reference images serve as the subject reference rather than first/last frames or plain text): booleans.
# - ``duration``: a positive integer number of seconds.
# - ``service_tier``: ``standard`` / ``flex`` / ``fast``.
#:
DIMENSIONS: Final[Mapping[str, DimensionKind]] = MappingProxyType(
    {
        "context_tier": "tier",
        "resolution": "label",
        "quality": "label",
        "audio": "flag",
        "service_tier": "service_tier",
        "duration": "seconds",
        "input_video": "flag",
        "reference_to_video": "flag",
    }
)

# Media types a selection dimension applies to: when editing a price list, "price by condition" only lists dimensions usable for the entry's media type. A dimension's values come from the request fields actually sent to
# the provider, so the dimension applies to whichever media types have that field. This is guidance for editing, not a format constraint: the build side
# and the instance side do not reject on it when reading.
DIMENSION_MEDIA_TYPES: Final[Mapping[str, frozenset[MediaType]]] = MappingProxyType(
    {
        "context_tier": frozenset({"text", "image", "audio"}),
        "resolution": frozenset({"image", "video"}),
        "quality": frozenset({"image"}),
        "audio": frozenset({"video"}),
        "service_tier": frozenset({"text", "image", "video"}),
        "duration": frozenset({"video"}),
        "input_video": frozenset({"video"}),
        "reference_to_video": frozenset({"video"}),
    }
)


def is_valid_dimension_value(dimension: str, value: object) -> bool:
    """Whether ``value`` is a valid value of the known selection dimension ``dimension``."""
    match DIMENSIONS.get(dimension):
        case "tier":
            return type(value) is int and value >= 0
        case "seconds":
            return type(value) is int and value > 0
        case "label":
            return isinstance(value, str) and value != ""
        case "flag":
            return type(value) is bool
        case "service_tier":
            return value in SERVICE_TIERS
        case None:
            return False
