"""Types after catalog data is read in.

A catalog dataset contains the dataset version, model entries and the built-in provider manifest. A model
entry describes facts about the model itself; its identity is "model vendor/official model name", and the two
entries of an amphibious model are further distinguished by media type; the built-in provider manifest lists,
for each built-in provider, the provider models it officially carries, and the default model per media type.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date

from .vocabulary import CURRENCIES, DIMENSIONS, METERS, MediaType


@dataclass(frozen=True)
class TextFacts:
    image_input: bool = False
    structured_output: bool = False
    max_output_tokens: int | None = None
    reasoning_efforts: tuple[str, ...] | None = None


@dataclass(frozen=True)
class ScaledOutputTokenBase:
    """一个质量档的带系数估算规则：先按 ``base`` 算出整数 token，再乘 ``multiplier`` 取整。"""

    base: int
    multiplier: float


@dataclass(frozen=True)
class ImageFacts:
    text_to_image: bool = False
    image_to_image: bool = False
    resolutions: tuple[str, ...] = ()
    max_reference_images: int | None = None
    output_token_bases: Mapping[str, int] = field(default_factory=dict)
    output_token_scaled_bases: Mapping[str, ScaledOutputTokenBase] = field(default_factory=dict)
    qualities: tuple[str, ...] = ()


@dataclass(frozen=True)
class DurationConstraints:
    """Narrow the selectable durations by condition: the durations allowed when a resolution is specified and when reference images are used."""

    by_resolution: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    with_reference_images: tuple[int, ...] = ()
    with_end_frame: tuple[int, ...] = ()


@dataclass(frozen=True)
class VideoFacts:
    durations: tuple[int, ...] = ()
    resolutions: tuple[str, ...] = ()
    duration_constraints: DurationConstraints = field(default_factory=DurationConstraints)
    max_reference_images: int | None = None
    text_to_video: bool | None = None
    first_frame: bool | None = None
    last_frame: bool | None = None
    reference_audio: bool | None = None
    max_reference_audio_count: int | None = None
    max_reference_audio_total_seconds: float | None = None


@dataclass(frozen=True)
class AudioFacts:
    pass


ModelFacts = TextFacts | ImageFacts | VideoFacts | AudioFacts


@dataclass(frozen=True)
class PriceRow:
    """One row "condition -> unit price". A selection dimension omitted from ``when`` means any value."""

    when: Mapping[str, object]
    price: float


@dataclass(frozen=True)
class Meter:
    """One meter in the price table: unit prices given in tiers by the selection dimensions listed in ``dims``.

    ``defaults`` are the values used when a request lacks a value for some dimension; ``free_allowance`` is
    the per-request free quota, measured in the meter's counting unit; ``cjk_double`` applies only to
    character counts and means a Chinese character counts as 2 characters.
    """

    meter: str
    dims: tuple[str, ...]
    rows: tuple[PriceRow, ...]
    defaults: Mapping[str, object] = field(default_factory=dict)
    free_allowance: float | None = None
    cjk_double: bool = False


@dataclass(frozen=True)
class PriceTable:
    """Official price on a model entry: single currency, made up of several meters."""

    currency: str
    meters: tuple[Meter, ...]

    @property
    def unrecognized_keys(self) -> tuple[str, ...]:
        """Currencies, meters and selection dimensions that the current code does not recognize, deduplicated in order of appearance."""
        keys: list[str] = []
        if self.currency not in CURRENCIES:
            keys.append(self.currency)
        for meter in self.meters:
            if meter.meter not in METERS:
                keys.append(meter.meter)
            keys.extend(dim for dim in meter.dims if dim not in DIMENSIONS)
        return tuple(dict.fromkeys(keys))

    @property
    def is_priceable(self) -> bool:
        """When False, this price table depends on something the current code does not recognize, and calls priced by it are recorded as unpriced."""
        return not self.unrecognized_keys


@dataclass(frozen=True)
class EntryKey:
    maker: str
    name: str
    media_type: MediaType

    @property
    def ref(self) -> str:
        """"Model vendor/official model name"; the built-in provider manifest references entries by it."""
        return f"{self.maker}/{self.name}"


@dataclass(frozen=True)
class CatalogEntry:
    """一个模型条目。

    生命周期记在条目上，表示模型厂商层面的退役，各供应商共用：``release_date`` 是上线日期，
    ``shutdown_date`` 是关停日期，都精确到日，按 UTC 日期判断，关停当天即视为已下线；``successor``
    是厂商官方指定的后继模型，以「模型厂商/官方模型名」引用媒体类型相同的条目。``discontinued``
    表示已下线，目录构建在关停日期不晚于构建当天时置真，不认识关停日期的旧版实例据此认出已下线的模型。
    """

    maker: str
    name: str
    media_type: MediaType
    display_name: str
    facts: ModelFacts
    aliases: tuple[str, ...] = ()
    discontinued: bool = False
    context_length: int | None = None
    price: PriceTable | None = None
    release_date: date | None = None
    shutdown_date: date | None = None
    successor: str | None = None

    @property
    def key(self) -> EntryKey:
        return EntryKey(self.maker, self.name, self.media_type)


@dataclass(frozen=True)
class BuiltinProviderModel:
    """内置供应商官方收录的一个供应商模型。

    ``entry`` 是「模型厂商/官方模型名」；只有引用两栖模型时才需要 ``media_type`` 指明是哪一个条目。
    ``multiplier`` 是供应商模型倍率；``min_app_version`` 之下的应用版本不启用它，只在设置页列出所需版本。``endpoint`` 是它挂接的
    内置调用端点，取该供应商在条目媒体类型下的可选端点之一（见 ``endpoints.BUILTIN_PROVIDER_ENDPOINTS``）；
    缺失表示没有声明。``resolutions`` 在某供应商渠道只开放条目可选分辨率的子集时给出；为 ``None`` 表示沿用条目声明。
    同一供应商下，供应商模型以 API 模型名与所引用条目的媒体类型区分。
    """

    api_model_name: str
    entry: str
    media_type: str | None = None
    multiplier: float = 1.0
    min_app_version: str | None = None
    endpoint: str | None = None
    resolutions: tuple[str, ...] | None = None


@dataclass(frozen=True)
class BuiltinProviderListing:
    """The manifest of one built-in provider. ``defaults`` gives the API model name of the default model per media type."""

    models: tuple[BuiltinProviderModel, ...]
    defaults: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class CatalogData:
    dataset_version: str
    entries: tuple[CatalogEntry, ...]
    builtin_providers: Mapping[str, BuiltinProviderListing]

    def entry_of(self, model: BuiltinProviderModel) -> CatalogEntry | None:
        """The entry a provider model references; returns None if it cannot be found or cannot be uniquely determined (an amphibious model without a media type)."""
        matches = matching_entries(self.entries, model.entry, model.media_type)
        return matches[0] if len(matches) == 1 else None


def matching_entries(entries: tuple[CatalogEntry, ...], ref: str, media_type: str | None) -> list[CatalogEntry]:
    """Find an entry by "model vendor/official model name" and an optional media type; among entries with the same identity, take only the first."""
    maker, _, name = ref.partition("/")
    found: dict[EntryKey, CatalogEntry] = {}
    for entry in entries:
        if entry.maker == maker and entry.name == name and media_type in (None, entry.media_type):
            found.setdefault(entry.key, entry)
    return list(found.values())
