"""Reading and validation of catalog data; the instance side and the build side share the same traversal.

- The instance side is lenient (``parse_*``): unknown fields are ignored; when a price table references
  an unknown meter, selection dimension or currency it is still read in and is flagged by
  ``PriceTable.is_priceable``; entries with an unknown media type are skipped; the whole dataset is
  rejected only when the structure cannot be parsed. There is no schema version number.
- The build side is strict (``check_*``): besides the problems the instance side rejects, it also reports
  unknown fields and values, duplicate entry identities, names that conflict between entries, a manifest
  referencing a nonexistent entry, etc.; any one of them blocks publishing.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import cast

from .endpoints import BUILTIN_ENDPOINTS, is_app_version, provider_endpoint_options
from .model import (
    AudioFacts,
    BuiltinProviderListing,
    BuiltinProviderModel,
    CatalogData,
    CatalogEntry,
    DurationConstraints,
    EntryKey,
    ImageFacts,
    Meter,
    ModelFacts,
    PriceRow,
    PriceTable,
    ScaledOutputTokenBase,
    TextFacts,
    VideoFacts,
    matching_entries,
)
from .names import normalize_model_name
from .vocabulary import (
    CJK_DOUBLE_METER,
    CURRENCIES,
    DIMENSIONS,
    MEDIA_TYPES,
    METERS,
    REASONING_EFFORTS,
    MediaType,
    is_valid_dimension_value,
)

DATASET_VERSION_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_CONTEXT_TIER = "context_tier"


@dataclass(frozen=True)
class CatalogIssue:
    """One validation issue. ``path`` is the location within the JSON, such as ``entries[3].price.meters[0]``; ``code`` is stable and comparable."""

    path: str
    code: str
    detail: str

    def __str__(self) -> str:
        return f"{self.path}: [{self.code}] {self.detail}"


class CatalogFormatError(ValueError):
    """Catalog data cannot be parsed; the whole dataset is rejected."""

    def __init__(self, issues: Iterable[CatalogIssue]) -> None:
        self.issues = tuple(issues)
        super().__init__("; ".join(str(issue) for issue in self.issues))


def parse_dataset_version(value: str) -> datetime:
    """Parse the dataset version; raises ``ValueError`` if the format is wrong. Use its return value to compare which of two datasets is newer."""
    return datetime.strptime(value, DATASET_VERSION_FORMAT).replace(tzinfo=UTC)


_DATA_FIELDS = frozenset({"dataset_version", "entries", "builtin_providers"})
_ENTRY_FIELDS = frozenset(
    {
        "maker",
        "name",
        "media_type",
        "display_name",
        "aliases",
        "discontinued",
        "context_length",
        "facts",
        "price",
        "release_date",
        "shutdown_date",
        "successor",
    }
)
_FACT_FIELDS: Mapping[MediaType, frozenset[str]] = {
    "text": frozenset({"image_input", "structured_output", "max_output_tokens", "reasoning_efforts"}),
    "image": frozenset(
        {
            "text_to_image",
            "image_to_image",
            "resolutions",
            "max_reference_images",
            "output_token_bases",
            "output_token_scaled_bases",
            "qualities",
        }
    ),
    "video": frozenset(
        {
            "durations",
            "resolutions",
            "duration_constraints",
            "max_reference_images",
            "text_to_video",
            "first_frame",
            "last_frame",
            "reference_audio",
            "max_reference_audio_count",
            "max_reference_audio_total_seconds",
        }
    ),
    "audio": frozenset(),
}
_SCALED_OUTPUT_TOKEN_BASE_FIELDS = frozenset({"base", "multiplier"})
_CONSTRAINT_FIELDS = frozenset({"by_resolution", "with_reference_images", "with_end_frame"})
_PRICE_FIELDS = frozenset({"currency", "meters"})
_METER_FIELDS = frozenset({"meter", "dims", "rows", "defaults", "free_allowance", "cjk_double"})
_ROW_FIELDS = frozenset({"when", "price"})
_LISTING_FIELDS = frozenset({"models", "defaults"})
_PROVIDER_MODEL_FIELDS = frozenset(
    {"api_model_name", "entry", "media_type", "multiplier", "min_app_version", "endpoint", "resolutions"}
)


class CatalogReader:
    """Traverse the raw JSON, recording issues while reading.

    ``fatal`` is a structural problem that the instance side must also reject; ``strict`` is a problem
    reported only on the build side. When a read function meets a structural problem it records one fatal
    and returns a placeholder value of the same type so that traversal continues, which lets the build side
    report all problems in one pass; when there is any fatal, the results read are discarded as a whole.
    """

    def __init__(self) -> None:
        self.fatal: list[CatalogIssue] = []
        self.strict: list[CatalogIssue] = []

    @property
    def issues(self) -> list[CatalogIssue]:
        return [*self.fatal, *self.strict]

    def reject(self, path: str, code: str, detail: str) -> None:
        self.fatal.append(CatalogIssue(path, code, detail))

    def flag(self, path: str, code: str, detail: str) -> None:
        self.strict.append(CatalogIssue(path, code, detail))

    def obj(self, value: object, path: str) -> dict[str, object]:
        if isinstance(value, dict):
            return cast(dict[str, object], value)
        self.reject(path, "not_object", "should be a JSON object")
        return {}

    def known_fields(self, raw: Mapping[str, object], path: str, allowed: frozenset[str]) -> None:
        for key in raw:
            if key not in allowed:
                self.flag(_at(path, key), "unknown_field", "unknown field")

    def text(self, raw: Mapping[str, object], key: str, path: str) -> str:
        value = raw.get(key)
        if isinstance(value, str) and value:
            return value
        self.reject(_at(path, key), "invalid_text", "should be a non-empty string")
        return ""

    def optional_text(self, raw: Mapping[str, object], key: str, path: str) -> str | None:
        return None if raw.get(key) is None else self.text(raw, key, path)

    def flag_value(self, raw: Mapping[str, object], key: str, path: str) -> bool:
        value = raw.get(key)
        if value is None:
            return False
        if isinstance(value, bool):
            return value
        self.reject(_at(path, key), "invalid_bool", "should be a boolean")
        return False

    def optional_date(self, raw: Mapping[str, object], key: str, path: str) -> date | None:
        """精确到日的日期，写作 ``YYYY-MM-DD``。"""
        value = raw.get(key)
        if value is None:
            return None
        if isinstance(value, str) and _ISO_DATE.fullmatch(value):
            try:
                return date.fromisoformat(value)
            except ValueError:
                pass
        self.reject(_at(path, key), "invalid_date", "should be a date in YYYY-MM-DD format")
        return None

    def positive_int(self, raw: Mapping[str, object], key: str, path: str) -> int | None:
        value = raw.get(key)
        if value is None:
            return None
        if type(value) is int and value > 0:
            return value
        self.reject(_at(path, key), "invalid_positive_int", "should be a positive integer")
        return None

    def optional_flag(self, raw: Mapping[str, object], key: str, path: str) -> bool | None:
        return None if raw.get(key) is None else self.flag_value(raw, key, path)

    def nonnegative_int(self, raw: Mapping[str, object], key: str, path: str) -> int | None:
        value = raw.get(key)
        if value is None:
            return None
        if type(value) is int and value >= 0:
            return value
        self.reject(_at(path, key), "invalid_nonnegative_int", "should be a non-negative integer")
        return None

    def nonnegative_seconds(self, raw: Mapping[str, object], key: str, path: str) -> float | None:
        """非负有限秒数上限。上限与价格不同：负数或非有限值让上限无从比较，实例侧同样拒收。"""
        value = raw.get(key)
        if value is None:
            return None
        seconds = _as_float(value)
        if seconds is not None and math.isfinite(seconds) and seconds >= 0:
            return seconds
        self.reject(_at(path, key), "invalid_nonnegative_number", "should be a non-negative finite number")
        return None

    def number(self, value: object, path: str) -> float:
        """Non-negative finite number. Rejected if not a number; negative or non-finite values are reported only on the build side."""
        result = _as_float(value)
        if result is None:
            self.reject(path, "invalid_number", "should be a number")
            return 0.0
        if not math.isfinite(result) or result < 0:
            self.flag(path, "negative_number", "should be a non-negative finite number")
        return result

    def items(self, value: object, path: str) -> list[object]:
        if value is None:
            return []
        if isinstance(value, list):
            return cast(list[object], value)
        self.reject(path, "not_array", "should be an array")
        return []

    def texts(self, value: object, path: str) -> tuple[str, ...]:
        result: list[str] = []
        for index, item in enumerate(self.items(value, path)):
            if isinstance(item, str) and item:
                if item in result:
                    self.flag(f"{path}[{index}]", "duplicate_value", "duplicate value")
                result.append(item)
            else:
                self.reject(f"{path}[{index}]", "invalid_text", "should be a non-empty string")
        return tuple(result)

    def optional_reasoning_efforts(self, raw: Mapping[str, object], key: str, path: str) -> tuple[str, ...] | None:
        if raw.get(key) is None:
            return None
        field_path = _at(path, key)
        values = self.texts(raw[key], field_path)
        for index, value in enumerate(values):
            if value not in REASONING_EFFORTS:
                self.flag(f"{field_path}[{index}]", "unknown_reasoning_effort", "unknown reasoning effort level")
        return values

    def durations(self, value: object, path: str) -> tuple[int, ...]:
        result: list[int] = []
        for index, item in enumerate(self.items(value, path)):
            if type(item) is int and item > 0:
                if item in result:
                    self.flag(f"{path}[{index}]", "duplicate_value", "duplicate value")
                result.append(item)
            else:
                self.reject(f"{path}[{index}]", "invalid_positive_int", "should be a positive whole number of seconds")
        return tuple(result)

    def catalog(self, raw: object) -> CatalogData:
        data = self.obj(raw, "")
        self.known_fields(data, "", _DATA_FIELDS)
        dataset_version = self.dataset_version(data, "")
        entries = [
            entry
            for index, item in enumerate(self.items(data.get("entries"), "entries"))
            if (entry := self.entry(item, f"entries[{index}]")) is not None
        ]
        if "entries" not in data:
            self.reject("entries", "missing_field", "missing the entries list")
        providers_raw = self.obj(data.get("builtin_providers", {}), "builtin_providers")
        providers = {
            provider_id: self.listing(listing, f"builtin_providers.{provider_id}")
            for provider_id, listing in providers_raw.items()
        }
        result = CatalogData(dataset_version, tuple(entries), providers)
        self.check_entry_identities(result.entries)
        self.check_successors(result.entries)
        self.check_listings(result)
        return result

    def dataset_version(self, raw: Mapping[str, object], path: str) -> str:
        value = self.text(raw, "dataset_version", path)
        try:
            parse_dataset_version(value)
        except ValueError:
            if value:
                self.reject(
                    _at(path, "dataset_version"),
                    "invalid_dataset_version",
                    f"should be a UTC timestamp in the format {DATASET_VERSION_FORMAT}",
                )
        return value

    def entry(self, raw: object, path: str) -> CatalogEntry | None:
        data = self.obj(raw, path)
        self.known_fields(data, path, _ENTRY_FIELDS)
        maker = self.text(data, "maker", path)
        if "/" in maker:
            self.reject(_at(path, "maker"), "invalid_maker", "model maker must not contain /")
        name = self.text(data, "name", path)
        media_type = self.text(data, "media_type", path)
        display_name = self.text(data, "display_name", path)
        aliases = self.texts(data.get("aliases"), _at(path, "aliases"))
        discontinued = self.flag_value(data, "discontinued", path)
        context_length = self.positive_int(data, "context_length", path)
        release_date = self.optional_date(data, "release_date", path)
        shutdown_date = self.optional_date(data, "shutdown_date", path)
        successor = self.optional_text(data, "successor", path)
        if media_type not in MEDIA_TYPES:
            if media_type:
                self.flag(_at(path, "media_type"), "unknown_media_type", "unknown media type")
            return None
        known_media_type = cast(MediaType, media_type)
        facts = self.facts(data.get("facts"), known_media_type, _at(path, "facts"))
        price = None
        if data.get("price") is not None:
            price = self.price_table(data["price"], known_media_type, _at(path, "price"))
            self.check_price_resolutions(price, facts, _at(path, "price"))
        return CatalogEntry(
            maker=maker,
            name=name,
            media_type=known_media_type,
            display_name=display_name,
            facts=facts,
            aliases=aliases,
            discontinued=discontinued,
            context_length=context_length,
            price=price,
            release_date=release_date,
            shutdown_date=shutdown_date,
            successor=successor,
        )

    def facts(self, raw: object, media_type: MediaType, path: str) -> ModelFacts:
        data = {} if raw is None else self.obj(raw, path)
        self.known_fields(data, path, _FACT_FIELDS[media_type])
        match media_type:
            case "text":
                return TextFacts(
                    image_input=self.flag_value(data, "image_input", path),
                    structured_output=self.flag_value(data, "structured_output", path),
                    max_output_tokens=self.positive_int(data, "max_output_tokens", path),
                    reasoning_efforts=self.optional_reasoning_efforts(data, "reasoning_efforts", path),
                )
            case "image":
                output_token_bases = self.output_token_bases(
                    data.get("output_token_bases"), _at(path, "output_token_bases")
                )
                scaled_path = _at(path, "output_token_scaled_bases")
                scaled_bases = self.output_token_scaled_bases(data.get("output_token_scaled_bases"), scaled_path)
                for quality in scaled_bases.keys() & output_token_bases.keys():
                    self.flag(
                        _at(scaled_path, quality),
                        "output_token_quality_overlap",
                        "a quality level cannot be in both the plain and the scaled bases; older instances would use the plain base and miss the multiplier",
                    )
                qualities_path = _at(path, "qualities")
                qualities = self.texts(data.get("qualities"), qualities_path)
                if output_token_bases or scaled_bases:
                    for index, quality in enumerate(qualities):
                        if quality not in output_token_bases and quality not in scaled_bases:
                            self.flag(
                                f"{qualities_path}[{index}]",
                                "quality_without_output_token_rule",
                                "when output token estimation rules are present, every quality value needs a rule in the plain "
                                "or the scaled bases, otherwise the cost for that quality cannot be estimated",
                            )
                return ImageFacts(
                    text_to_image=self.flag_value(data, "text_to_image", path),
                    image_to_image=self.flag_value(data, "image_to_image", path),
                    max_reference_images=self.nonnegative_int(data, "max_reference_images", path),
                    output_token_bases=output_token_bases,
                    output_token_scaled_bases=scaled_bases,
                    resolutions=self.texts(data.get("resolutions"), _at(path, "resolutions")),
                    qualities=qualities,
                )
            case "video":
                durations = self.durations(data.get("durations"), _at(path, "durations"))
                if not durations:
                    self.flag(_at(path, "durations"), "missing_durations", "video entries must list the available durations")
                resolutions = self.texts(data.get("resolutions"), _at(path, "resolutions"))
                constraints = self.duration_constraints(
                    data.get("duration_constraints"), durations, resolutions, _at(path, "duration_constraints")
                )
                reference_audio = self.optional_flag(data, "reference_audio", path)
                audio_count = self.nonnegative_int(data, "max_reference_audio_count", path)
                if reference_audio is True and audio_count == 0:
                    self.flag(
                        _at(path, "max_reference_audio_count"),
                        "reference_audio_without_count",
                        "when reference audio is accepted, the reference audio count limit cannot be 0",
                    )
                return VideoFacts(
                    durations=durations,
                    resolutions=resolutions,
                    duration_constraints=constraints,
                    max_reference_images=self.nonnegative_int(data, "max_reference_images", path),
                    text_to_video=self.optional_flag(data, "text_to_video", path),
                    first_frame=self.optional_flag(data, "first_frame", path),
                    last_frame=self.optional_flag(data, "last_frame", path),
                    reference_audio=reference_audio,
                    max_reference_audio_count=audio_count,
                    max_reference_audio_total_seconds=self.nonnegative_seconds(
                        data, "max_reference_audio_total_seconds", path
                    ),
                )
            case "audio":
                return AudioFacts()

    def output_token_bases(self, raw: object, path: str) -> Mapping[str, int]:
        data = {} if raw is None else self.obj(raw, path)
        result: dict[str, int] = {}
        for quality, base in data.items():
            if not is_valid_dimension_value("quality", quality):
                self.reject(path, "invalid_text", "quality level should be a non-empty string")
            elif type(base) is int and base > 0:
                result[quality] = base
            else:
                self.reject(_at(path, quality), "invalid_positive_int", "should be a positive integer")
        return result

    def output_token_scaled_bases(self, raw: object, path: str) -> Mapping[str, ScaledOutputTokenBase]:
        data = {} if raw is None else self.obj(raw, path)
        result: dict[str, ScaledOutputTokenBase] = {}
        for quality, item in data.items():
            if not is_valid_dimension_value("quality", quality):
                self.reject(path, "invalid_text", "quality level should be a non-empty string")
                continue
            item_path = _at(path, quality)
            rule = self.obj(item, item_path)
            self.known_fields(rule, item_path, _SCALED_OUTPUT_TOKEN_BASE_FIELDS)
            base = self.positive_int(rule, "base", item_path)
            if rule.get("base") is None:
                self.reject(_at(item_path, "base"), "invalid_positive_int", "should be a positive integer")
            multiplier = _as_float(rule.get("multiplier"))
            if multiplier is None or not math.isfinite(multiplier) or multiplier <= 0:
                self.reject(_at(item_path, "multiplier"), "invalid_positive_number", "should be a positive finite number")
            elif base is not None:
                result[quality] = ScaledOutputTokenBase(base=base, multiplier=multiplier)
        return result

    def duration_constraints(
        self, raw: object, durations: tuple[int, ...], resolutions: tuple[str, ...], path: str
    ) -> DurationConstraints:
        data = {} if raw is None else self.obj(raw, path)
        self.known_fields(data, path, _CONSTRAINT_FIELDS)
        by_resolution: dict[str, tuple[int, ...]] = {}
        resolution_map = {} if data.get("by_resolution") is None else self.obj(data["by_resolution"], path)
        for resolution, allowed in resolution_map.items():
            item_path = _at(path, f"by_resolution.{resolution}")
            if resolution not in resolutions:
                self.flag(item_path, "constraint_outside_facts", "constraint refers to a resolution the entry does not have")
            values = self.durations(allowed, item_path)
            self.check_constraint_durations(values, durations, item_path)
            by_resolution[resolution] = values
        with_reference_images = self.durations(data.get("with_reference_images"), _at(path, "with_reference_images"))
        self.check_constraint_durations(with_reference_images, durations, _at(path, "with_reference_images"))
        with_end_frame = self.durations(data.get("with_end_frame"), _at(path, "with_end_frame"))
        self.check_constraint_durations(with_end_frame, durations, _at(path, "with_end_frame"))
        return DurationConstraints(
            by_resolution=by_resolution, with_reference_images=with_reference_images, with_end_frame=with_end_frame
        )

    def check_constraint_durations(self, values: tuple[int, ...], durations: tuple[int, ...], path: str) -> None:
        if any(value not in durations for value in values):
            self.flag(path, "constraint_outside_facts", "constraint duration is not among the available durations")

    def price_table(self, raw: object, media_type: MediaType, path: str) -> PriceTable:
        data = self.obj(raw, path)
        self.known_fields(data, path, _PRICE_FIELDS)
        currency = self.text(data, "currency", path)
        if currency and currency not in CURRENCIES:
            self.flag(_at(path, "currency"), "unknown_currency", "unknown currency")
        meters: list[Meter] = []
        for index, item in enumerate(self.items(data.get("meters"), _at(path, "meters"))):
            meter = self.meter(item, media_type, _at(path, f"meters[{index}]"))
            if meter.meter in (existing.meter for existing in meters):
                self.flag(_at(path, f"meters[{index}].meter"), "duplicate_meter", "each meter may appear only once")
            meters.append(meter)
        if not meters:
            self.flag(_at(path, "meters"), "empty_price_table", "a price table needs at least one meter; omit price when there is no pricing")
        self.check_context_tiers(meters, path)
        return PriceTable(currency=currency, meters=tuple(meters))

    def check_context_tiers(self, meters: list[Meter], path: str) -> None:
        """The first tier of context tiers is 0 and all meters have the same boundaries: the whole request falls into a single tier, and every meter takes its unit price from that tier."""
        grid: frozenset[int] | None = None
        for index, meter in enumerate(meters):
            tiers = frozenset(
                value for row in meter.rows if type(value := row.when.get(_CONTEXT_TIER)) is int and value >= 0
            )
            if not tiers:
                continue
            meter_path = _at(path, f"meters[{index}]")
            if 0 not in tiers:
                self.flag(meter_path, "context_tier_not_from_zero", "the first context tier must start at 0")
            if grid is None:
                grid = tiers
            elif tiers != grid:
                self.flag(meter_path, "context_tier_mismatch", "all meters must use the same context tier boundaries")

    def meter(self, raw: object, media_type: MediaType, path: str) -> Meter:
        data = self.obj(raw, path)
        self.known_fields(data, path, _METER_FIELDS)
        key = self.text(data, "meter", path)
        spec = METERS.get(key)
        if spec is None:
            if key:
                self.flag(_at(path, "meter"), "unknown_meter", "unknown meter")
        elif media_type not in spec.media_types:
            self.flag(_at(path, "meter"), "meter_not_for_media_type", "this meter does not apply to the entry's media type")
        dims = self.texts(data.get("dims"), _at(path, "dims"))
        for index, dim in enumerate(dims):
            if dim not in DIMENSIONS:
                self.flag(_at(path, f"dims[{index}]"), "unknown_dimension", "unknown selection dimension")
        rows: list[PriceRow] = []
        for index, item in enumerate(self.items(data.get("rows"), _at(path, "rows"))):
            row = self.row(item, dims, _at(path, f"rows[{index}]"))
            if any(_overlaps(row.when, earlier.when) for earlier in rows):
                self.flag(_at(path, f"rows[{index}]"), "overlapping_rows", "may match the same request as an earlier row")
            rows.append(row)
        if not rows:
            self.flag(_at(path, "rows"), "empty_rows", "a meter needs at least one unit-price row")
        defaults = {} if data.get("defaults") is None else self.obj(data["defaults"], _at(path, "defaults"))
        self.check_dimension_values(defaults, dims, _at(path, "defaults"))
        free_allowance = None
        if data.get("free_allowance") is not None:
            free_allowance = self.number(data["free_allowance"], _at(path, "free_allowance"))
        cjk_double = self.flag_value(data, "cjk_double", path)
        if cjk_double and key != CJK_DOUBLE_METER:
            self.flag(_at(path, "cjk_double"), "cjk_double_not_characters", "counting CJK characters as 2 only applies to character-count meters")
        return Meter(
            meter=key,
            dims=dims,
            rows=tuple(rows),
            defaults=defaults,
            free_allowance=free_allowance,
            cjk_double=cjk_double,
        )

    def row(self, raw: object, dims: tuple[str, ...], path: str) -> PriceRow:
        data = self.obj(raw, path)
        self.known_fields(data, path, _ROW_FIELDS)
        when = {} if data.get("when") is None else self.obj(data["when"], _at(path, "when"))
        self.check_dimension_values(when, dims, _at(path, "when"))
        return PriceRow(when=when, price=self.number(data.get("price"), _at(path, "price")))

    def check_price_resolutions(self, price: PriceTable, facts: ModelFacts, path: str) -> None:
        """Error when a resolution value in the price table differs from a resolution declared by the entry only by case: that is a typo and as written it can never match a request.

        Tiers other than those declared by the entry pass: the submission step does not uniformly block
        resolutions by entry declaration, so existing settings or Agent inputs may still carry these tiers into
        billing, and the price table must be able to price them. Not checked when the entry declares no resolution.
        """
        resolutions = facts.resolutions if isinstance(facts, ImageFacts | VideoFacts) else ()
        by_casefold = {resolution.casefold(): resolution for resolution in resolutions}
        for meter_index, meter in enumerate(price.meters):
            if "resolution" not in meter.dims:
                continue
            meter_path = _at(path, f"meters[{meter_index}]")
            selections = [(_at(meter_path, f"rows[{i}].when"), row.when) for i, row in enumerate(meter.rows)]
            selections.append((_at(meter_path, "defaults"), meter.defaults))
            for selection_path, selection in selections:
                value = selection.get("resolution")
                if not isinstance(value, str) or value in resolutions:
                    continue
                declared = by_casefold.get(value.casefold())
                if declared is not None:
                    self.flag(
                        _at(selection_path, "resolution"),
                        "resolution_case_mismatch",
                        f"resolution differs only in letter case from the entry's declared \"{declared}\"",
                    )

    def check_output_token_rules(self, price: PriceTable, facts: ModelFacts, path: str) -> None:
        """按输出图片 token 计价的图片条目必须收录输出 token 估算规则：调用前只能靠它估出这一项的用量。"""
        if not isinstance(facts, ImageFacts) or facts.output_token_bases or facts.output_token_scaled_bases:
            return
        if any(meter.meter == "image_output_tokens" for meter in price.meters):
            self.flag(
                path,
                "missing_output_token_rules",
                "pricing by output image tokens needs output_token_bases or output_token_scaled_bases, otherwise the cost cannot be estimated",
            )

    def check_dimension_values(self, values: Mapping[str, object], dims: tuple[str, ...], path: str) -> None:
        for dim, value in values.items():
            if dim not in dims:
                self.flag(_at(path, dim), "dimension_not_declared", "selection dimension is not listed in dims")
            elif dim in DIMENSIONS and not is_valid_dimension_value(dim, value):
                self.flag(_at(path, dim), "invalid_dimension_value", "invalid value for the selection dimension")

    def listing(self, raw: object, path: str) -> BuiltinProviderListing:
        data = self.obj(raw, path)
        self.known_fields(data, path, _LISTING_FIELDS)
        models = tuple(
            self.provider_model(item, _at(path, f"models[{index}]"))
            for index, item in enumerate(self.items(data.get("models"), _at(path, "models")))
        )
        defaults_raw = {} if data.get("defaults") is None else self.obj(data["defaults"], _at(path, "defaults"))
        defaults: dict[str, str] = {}
        for media_type in defaults_raw:
            defaults[media_type] = self.text(defaults_raw, media_type, _at(path, "defaults"))
        return BuiltinProviderListing(models=models, defaults=defaults)

    def provider_model(self, raw: object, path: str) -> BuiltinProviderModel:
        data = self.obj(raw, path)
        self.known_fields(data, path, _PROVIDER_MODEL_FIELDS)
        api_model_name = self.text(data, "api_model_name", path)
        entry = self.text(data, "entry", path)
        media_type = self.optional_text(data, "media_type", path)
        multiplier = 1.0
        if data.get("multiplier") is not None:
            multiplier = self.number(data["multiplier"], _at(path, "multiplier"))
        min_app_version = self.optional_text(data, "min_app_version", path)
        if min_app_version and not is_app_version(min_app_version):
            self.flag(_at(path, "min_app_version"), "invalid_app_version", "should be an app version like 0.34.0")
        resolutions = (
            self.texts(data["resolutions"], _at(path, "resolutions")) if data.get("resolutions") is not None else None
        )
        return BuiltinProviderModel(
            api_model_name=api_model_name,
            entry=entry,
            media_type=media_type,
            multiplier=multiplier,
            min_app_version=min_app_version,
            endpoint=self.optional_text(data, "endpoint", path),
            resolutions=resolutions,
        )

    def check_entry_identities(self, entries: tuple[CatalogEntry, ...]) -> None:
        """Entry identity is unique; within the same media type, an official model name and model aliases, once normalized, may belong to only one entry."""
        seen: set[EntryKey] = set()
        owners: dict[tuple[str, str], EntryKey] = {}
        for index, entry in enumerate(entries):
            path = f"entries[{index}]"
            if entry.key in seen:
                self.flag(path, "duplicate_entry", f"entry {entry.key.ref} ({entry.media_type}) is duplicated")
                continue
            seen.add(entry.key)
            names = [(_at(path, "name"), entry.name)]
            names += [(_at(path, f"aliases[{i}]"), alias) for i, alias in enumerate(entry.aliases)]
            for name_path, name in names:
                slot = (entry.media_type, normalize_model_name(name))
                owner = owners.setdefault(slot, entry.key)
                if owner != entry.key:
                    self.flag(name_path, "name_conflict", f"\"{name}\" conflicts with the name of entry {owner.ref}")

    def check_successors(self, entries: tuple[CatalogEntry, ...]) -> None:
        """后继模型指向已存在、且媒体类型与原条目相同的条目。只查直接后继，不查后继链。"""
        for index, entry in enumerate(entries):
            if entry.successor is None or matching_entries(entries, entry.successor, entry.media_type):
                continue
            path = f"entries[{index}].successor"
            if matching_entries(entries, entry.successor, None):
                self.flag(path, "successor_media_type_mismatch", "the successor model's media type differs from the original entry")
            else:
                self.flag(path, "unknown_successor", "the successor model points to an entry that does not exist")

    def check_listings(self, data: CatalogData) -> None:
        entry_indices = {id(entry): index for index, entry in enumerate(data.entries)}
        checked_token_rules: set[int] = set()
        for provider_id, listing in data.builtin_providers.items():
            path = f"builtin_providers.{provider_id}"
            listed: dict[tuple[str, str], CatalogEntry] = {}
            unresolved: set[str] = set()
            for index, model in enumerate(listing.models):
                model_path = _at(path, f"models[{index}]")
                entry = self.listed_entry(data, model, model_path)
                if entry is None:
                    unresolved.add(model.api_model_name)
                    continue
                self.check_endpoint(provider_id, model, entry, model_path)
                self.check_provider_resolutions(model, entry, model_path)
                declared = BUILTIN_ENDPOINTS.get(model.endpoint) if model.endpoint is not None else None
                if (
                    declared is not None
                    and declared.requires_output_token_rules
                    and entry.price is not None
                    and id(entry) not in checked_token_rules
                ):
                    checked_token_rules.add(id(entry))
                    self.check_output_token_rules(
                        entry.price, entry.facts, f"entries[{entry_indices[id(entry)]}].facts"
                    )
                slot = (model.api_model_name, entry.media_type)
                if slot in listed:
                    self.flag(model_path, "duplicate_provider_model", "duplicate API model name and media type under the same provider")
                listed.setdefault(slot, entry)
            for media_type, api_model_name in listing.defaults.items():
                default_path = _at(path, f"defaults.{media_type}")
                if media_type not in MEDIA_TYPES:
                    self.flag(default_path, "unknown_media_type", "unknown media type")
                    continue
                default_entry = listed.get((api_model_name, media_type))
                if default_entry is None:
                    if api_model_name in unresolved:
                        continue
                    self.flag(default_path, "unknown_default_model", "default model is not in this provider's list for this media type")
                elif default_entry.discontinued:
                    self.flag(default_path, "default_model_discontinued", "default model has been discontinued")
                elif default_entry.shutdown_date is not None:
                    self.flag(default_path, "default_model_retiring", "default model has a shutdown date")

    def check_endpoint(self, provider_id: str, model: BuiltinProviderModel, entry: CatalogEntry, path: str) -> None:
        """端点声明在端点清单里，媒体类型与所引用的条目一致，且是该供应商这一媒体类型的可选端点。"""
        path = _at(path, "endpoint")
        if model.endpoint is None:
            self.flag(path, "missing_endpoint", "a published provider model must declare an endpoint")
            return
        declared = BUILTIN_ENDPOINTS.get(model.endpoint)
        if declared is None:
            self.flag(path, "unknown_endpoint", "this endpoint is not in the endpoint list")
        elif declared.media_type != entry.media_type:
            self.flag(
                path, "endpoint_media_type_mismatch", f"this is a {declared.media_type} endpoint, the entry is {entry.media_type}"
            )
        else:
            options = provider_endpoint_options(provider_id, entry.media_type)
            if options is None or model.endpoint not in options.endpoints:
                self.flag(path, "endpoint_not_selectable", "this endpoint is not among the provider's selectable endpoints for this media type")

    def check_provider_resolutions(self, model: BuiltinProviderModel, entry: CatalogEntry, path: str) -> None:
        """When a provider model narrows the resolutions, every listed tier must come from the referenced entry's resolutions."""
        if model.resolutions is None:
            return
        res_path = _at(path, "resolutions")
        if not isinstance(entry.facts, ImageFacts | VideoFacts):
            self.flag(res_path, "resolutions_not_applicable", "only image or video models can narrow the selectable resolutions")
            return
        if not model.resolutions:
            self.flag(res_path, "empty_provider_resolutions", "the selectable resolutions cannot be empty")
            return
        allowed = set(entry.facts.resolutions)
        for index, resolution in enumerate(model.resolutions):
            if resolution not in allowed:
                self.flag(f"{res_path}[{index}]", "unknown_provider_resolution", "resolution is not among the referenced entry's resolutions")

    def listed_entry(self, data: CatalogData, model: BuiltinProviderModel, path: str) -> CatalogEntry | None:
        if model.media_type is not None and model.media_type not in MEDIA_TYPES:
            self.flag(_at(path, "media_type"), "unknown_media_type", "unknown media type")
            return None
        matches = matching_entries(data.entries, model.entry, model.media_type)
        if not matches:
            self.flag(_at(path, "entry"), "unknown_entry", "referenced entry does not exist")
            return None
        if len(matches) > 1:
            self.flag(_at(path, "entry"), "ambiguous_entry", "when referencing a multi-media model, use media_type to name the entry")
            return None
        return matches[0]


def _at(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _as_float(value: object) -> float | None:
    """JSON 数字转为浮点数，不是数字时返回 None。超出浮点范围的整数按同号无穷处理，交由非有限值规则判断。"""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return float(value)
    except OverflowError:
        return math.inf if value > 0 else -math.inf


def _overlaps(a: Mapping[str, object], b: Mapping[str, object]) -> bool:
    """Whether two row conditions can hit one request at the same time: the dimensions listed in common all have the same values."""
    return all(_same_value(a[dim], b[dim]) for dim in a.keys() & b.keys())


def _same_value(a: object, b: object) -> bool:
    return type(a) is type(b) and a == b


def parse_catalog(raw: object) -> CatalogData:
    """Instance side reads one catalog dataset (already-decoded JSON). Raises ``CatalogFormatError`` if the structure cannot be parsed."""
    reader = CatalogReader()
    data = reader.catalog(raw)
    if reader.fatal:
        raise CatalogFormatError(reader.fatal)
    return data


def check_catalog(raw: object) -> list[CatalogIssue]:
    """Build side validates one catalog dataset (already-decoded JSON) and returns all issues; only an empty list may be published."""
    reader = CatalogReader()
    reader.catalog(raw)
    return reader.issues


def parse_entry(raw: object) -> CatalogEntry:
    """Instance side reads a single model entry, for example an entry copy saved from a user modification."""
    reader = CatalogReader()
    entry = reader.entry(raw, "")
    if entry is None and not reader.fatal:
        reader.reject("media_type", "unknown_media_type", "unknown media type")
    if reader.fatal or entry is None:
        raise CatalogFormatError(reader.fatal)
    return entry


def check_entry(raw: object) -> list[CatalogIssue]:
    """Build side validates a single model entry. Checks only the entry itself; whether a name conflicts with other entries has to be checked within the whole catalog dataset."""
    reader = CatalogReader()
    reader.entry(raw, "")
    return reader.issues
