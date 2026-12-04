"""Cost estimation service: compute estimates + aggregate actual costs."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lib.artifacts.video_visual_provenance import resolve_video_aspect_ratio
from lib.backends.image_backends.base import ImageRequestFacts
from lib.backends.image_capabilities import (
    builtin_image_quality_options,
    custom_image_quality_options,
    effective_image_quality,
)
from lib.backends.image_usage import estimate_builtin_image_usage
from lib.billing.catalog_pricing import is_builtin_provider, price_builtin_call
from lib.billing.metering import Priced, Usage
from lib.billing.multipliers import get_provider_multiplier
from lib.config.resolver import (
    ConfigResolver,
    ProviderModel,
    VideoGenerationType,
    project_image_quality,
    video_bucket_for_generation_mode,
)
from lib.custom_provider.metering import CustomPriceSource, load_custom_price_source
from lib.db.repositories.custom_provider_repo import CustomModelPricing
from lib.db.repositories.usage_repo import PROJECT_LEVEL_SEGMENT_KEY, UsageRepository
from lib.generation.video_request_facts import (
    DEFAULT_PLANNED_DURATION_SECONDS,
    VideoRequestCostFacts,
    VideoRequestFacts,
    VideoRequestFactsFailure,
    end_frame_duration_failure,
)
from lib.infra.schema_guards import is_int
from lib.project.asset_types import ASSET_SPECS
from lib.project.project_manager import grid_storyboard_enabled, is_reference_video_project
from lib.script.grid.grid_resolution import grid_image_size, resolve_image_resolution
from lib.script.grid.layout import large_grid_allowed, plan_grid_chunks
from lib.script.reference_video.artifact_selection import CurrentReferenceAssets
from lib.script.reference_video.provider_asset_links import configured_asset_link_check
from lib.script.reference_video.request_projection import (
    MemoizedReferenceAssets,
    ProjectionProblem,
    ReferenceAssetAvailability,
    ReferenceAssetLinkCheck,
    ReferenceExpansionCache,
    ReferenceRequestFactsLookup,
    ReferenceRequestOptions,
    ReferenceUnitHydration,
    ReferenceUnitRequestProjector,
    ResolvedReferenceAsset,
    configured_reference_request_facts,
    hydrate_unit_references,
    resolve_reference_assets,
    unit_reference_declarations,
)
from lib.script.script_editor import ScriptEditError
from lib.script.script_models import PENDING_AUTHORING_FIELD, get_generated_assets
from lib.script.storyboard_sequence import get_storyboard_items, group_scenes_by_segment_break
from lib.speech.speech_composition import video_unit_replan_problems
from lib.video_runtime.builtin import builtin_video_metered_usage
from lib.video_runtime.resolution import read_video_facts_pair

logger = logging.getLogger(__name__)

CostBreakdown = dict[str, float]
ActualBySegment = dict[str, dict[str, CostBreakdown]]
UnpricedCounts = Counter[tuple[str, str, str]]
# Billing types shown on the cost page; text calls do not write segment_id and only land in the project-level totals.
ACTUAL_COST_TYPES = ("image", "video", "audio")


#: All video task-type buckets the read side must enumerate when assigning buckets. Storyboard-mode projects use the
#: i2v bucket throughout; reference-to-video is bucketed by the shared request projection based on the assets each unit
#: can currently use. Both buckets are pre-resolved here, avoiding the complexity of deciding which bucket to resolve
#: per generation mode and shot branch; there are only two buckets, so the cost is bounded.
_VIDEO_BUCKETS: tuple[VideoGenerationType, ...] = ("i2v", "r2v")

#: Fields in a script entry's ``generated_assets`` that represent generated media, used to detect "has artifacts but no
#: local call record".
_GENERATED_MEDIA_FIELDS = ("storyboard_image", "video_clip", "narration_audio")
_SCRIPT_ITEM_KEYS = ("segments", "scenes", "shots", "video_units")


@dataclass(frozen=True, slots=True)
class BatchCostEstimate:
    """Estimated cost of a whole generation batch: totals only the priced part and counts the items that cannot be
    priced.

    ``total`` is split by currency; when ``unpriced_count`` is not 0, ``total`` is below the batch's real cost, and
    the UI shows a hint based on that rather than presenting the low total as the batch's price.
    """

    total: CostBreakdown
    unpriced_count: int

    def to_payload(self) -> dict[str, object]:
        """The two fields in the batch preview endpoint; ``estimated_cost`` is ``None`` when nothing is priced."""

        return {"estimated_cost": self.total or None, "unpriced_count": self.unpriced_count}


@dataclass(frozen=True, slots=True)
class VideoRequestQuote:
    """Quote for one video request at current prices; ``amount`` being ``None`` means unpriced, with the reason in
    ``unpriced_reason``.
    """

    amount: float | None
    currency: str | None
    provider_id: str
    model_id: str
    request_duration_seconds: int
    unpriced_reason: str | None = None

    def to_payload(self) -> dict[str, object]:
        return {
            "amount": self.amount,
            "currency": self.currency,
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "request_duration_seconds": self.request_duration_seconds,
            "unpriced_reason": self.unpriced_reason,
        }


@dataclass(frozen=True, slots=True)
class VideoPriceSource:
    """The two items a video quote reads from the DB: the provider multiplier, and the quote source of a custom
    provider model (``None`` for built-in providers).
    """

    custom: CustomPriceSource | None
    provider_multiplier: float


async def load_video_price_source(session: AsyncSession, provider_id: str, model_id: str) -> VideoPriceSource:
    """Read the price sources needed to quote a video model, the same set of reads as settlement."""
    return VideoPriceSource(
        custom=await load_custom_price_source(session, provider_id, model_id),
        provider_multiplier=await get_provider_multiplier(session, provider_id),
    )


def quote_video_request_from_price(facts: VideoRequestCostFacts, source: VideoPriceSource) -> VideoRequestQuote:
    """Quote one video request with the same catalog lookup and calculator as settlement.

    For built-in providers the call channel provides this request's metering per the usage contract (metered items
    needing conversion use the channel's estimation function), then the model catalog's price table prices it; it is
    recorded as unpriced when a metered item can neither be derived from request facts nor has an estimation
    function. Custom provider models are priced by their matching entry's price table, with metering taken from the
    call endpoint's declaration or the generic rules; unmatched entries are recorded as unpriced.
    """
    if is_builtin_provider(facts.provider_id):
        usage = builtin_video_metered_usage(facts.provider_id, facts.model_id, facts.provider_request())
        cost = price_builtin_call(
            provider=facts.provider_id,
            model=facts.model_id,
            media_type="video",
            requests=(usage,),
            provider_multiplier=source.provider_multiplier,
            estimate=True,
        )
    else:
        custom = source.custom or CustomPriceSource(CustomModelPricing())
        usage = custom.video_usage(facts.model_id, facts.provider_request())
        cost = custom.price(
            model=facts.model_id,
            media_type="video",
            requests=(usage,),
            provider_multiplier=source.provider_multiplier,
            estimate=True,
        )
    if isinstance(cost, Priced):
        amount, currency, reason = round(cost.amount, 6), cost.currency, None
    else:
        amount, currency, reason = None, None, str(cost.reason)
    duration = usage.dimensions.get("duration")
    return VideoRequestQuote(
        amount=amount,
        currency=currency,
        provider_id=facts.provider_id,
        model_id=facts.model_id,
        request_duration_seconds=duration if type(duration) is int and duration > 0 else facts.duration_seconds,
        unpriced_reason=reason,
    )


async def quote_video_request(
    facts: VideoRequestCostFacts,
    session_factory: async_sessionmaker[AsyncSession],
) -> VideoRequestQuote | None:
    """Read the current price sources and quote one video request; returns ``None`` when the DB read fails or the call
    channel does not recognize the request.
    """

    try:
        async with session_factory() as session:
            source = await load_video_price_source(session, facts.provider_id, facts.model_id)
        return quote_video_request_from_price(facts, source)
    except (SQLAlchemyError, ValueError):
        logger.warning(
            "Cannot compute the exact cost of the current video request provider=%s model=%s duration=%s",
            facts.provider_id,
            facts.model_id,
            facts.duration_seconds,
            exc_info=True,
        )
        return None


def _storyboard_aspect_ratio(project: dict[str, Any]) -> str:
    """Aspect ratio of the storyboard image: ``aspect_ratio`` may be a str or a dict keyed by resource type; reuses the
    generation task's parsing rules.
    """
    raw_ar = project.get("aspect_ratio")
    if isinstance(raw_ar, str):
        return raw_ar
    if isinstance(raw_ar, dict):
        return raw_ar.get("storyboards", "9:16")
    # narration/ad default to portrait; drama (including the legacy fallback for unknown values) defaults to landscape
    return "9:16" if project.get("content_mode", "narration") in {"narration", "ad"} else "16:9"


def _quote_image(
    provider: str,
    model: str,
    price: CustomPriceSource | None,
    *,
    multiplier: float,
    image_size: str | None,
    aspect_ratio: str,
    reference_count: int | None,
    stored_quality: str | None,
) -> tuple[float, str] | None:
    """一张图的预估费用；未定价时返回 ``None``。

    内置供应商与结算同一个目录查询与计算器，用量由调用通道按请求事实推出；``image_size`` 是执行时会下发的
    分辨率档，没有就不下发，不另设计价保底档。自定义供应商（``price`` 是它的报价来源）按所对应条目的价目表
    计价，用量取调用端点的预估声明或通用口径。``stored_quality`` 是项目为这个模型存的画质，与执行时同经
    :func:`effective_image_quality` 按有效画质可选值换成生效的画质。
    """
    facts = ImageRequestFacts(
        model=model, aspect_ratio=aspect_ratio, image_size=image_size, reference_count=reference_count
    )
    if is_builtin_provider(provider):
        try:
            facts = replace(
                facts,
                quality=effective_image_quality(stored_quality, builtin_image_quality_options(provider, model)),
            )
            usage = estimate_builtin_image_usage(provider, facts)
        except ValueError:
            logger.debug("Cannot derive the estimated image usage provider=%s model=%s", provider, model, exc_info=True)
            return None
        cost = price_builtin_call(
            provider=provider,
            model=model,
            media_type="image",
            requests=(usage,),
            provider_multiplier=multiplier,
            estimate=True,
        )
        return (cost.amount, cost.currency) if isinstance(cost, Priced) else None
    if price is None:
        return None
    if price.endpoint_spec is not None:
        options = custom_image_quality_options(
            model, endpoint_spec=price.endpoint_spec, entry_binding=price.pricing.entry_binding
        )
        facts = replace(facts, quality=effective_image_quality(stored_quality, options))
    cost = price.price(
        model=model,
        media_type="image",
        requests=(price.image_usage(facts),),
        provider_multiplier=multiplier,
        estimate=True,
    )
    return (cost.amount, cost.currency) if isinstance(cost, Priced) else None


def _has_generated_media(project: dict[str, Any], scripts: dict[str, dict[str, Any]]) -> bool:
    """Whether the project already has generated sheets, storyboard images, videos or narration audio."""
    for spec in ASSET_SPECS.values():
        bucket = project.get(spec.bucket_key)
        if isinstance(bucket, dict) and any(
            isinstance(asset, dict) and asset.get(spec.sheet_field) for asset in bucket.values()
        ):
            return True
    for script in scripts.values():
        for key in _SCRIPT_ITEM_KEYS:
            items = script.get(key)
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict) and any(
                    get_generated_assets(item).get(field) for field in _GENERATED_MEDIA_FIELDS
                ):
                    return True
    return False


def _unpriced_payload(counts: UnpricedCounts, provider_names: dict[str, str]) -> list[dict[str, Any]]:
    return [
        {
            "call_type": call_type,
            "provider": provider,
            "provider_name": provider_names.get(provider, provider),
            "model": model,
            "count": count,
        }
        for (call_type, provider, model), count in sorted(counts.items())
    ]


def _add_cost(target: CostBreakdown, amount: float, currency: str) -> None:
    if amount <= 0:
        return
    target[currency] = round(target.get(currency, 0) + amount, 6)


def _merge_breakdowns(a: CostBreakdown, b: CostBreakdown) -> CostBreakdown:
    merged = dict(a)
    for cur, amt in b.items():
        merged[cur] = round(merged.get(cur, 0) + amt, 6)
    return merged


def _claim_actual(
    actual_by_segment: ActualBySegment,
    claimed: set[tuple[str, str]],
    segment_id: str,
    cost_types: tuple[str, ...] = ACTUAL_COST_TYPES,
) -> dict[str, CostBreakdown]:
    """Claim one segment's actual cost; the same (billing key, type) is returned at most once in one estimation.

    Claiming is per type rather than per whole key: when the caller consumes only some types, the rest stay
    unclaimed and are collected into "unattributed" by the fallback aggregation, not swallowed by claiming the whole
    key.
    """
    if not segment_id:
        return {}
    actual = actual_by_segment.get(segment_id, {})
    claimed_now: dict[str, CostBreakdown] = {}
    for cost_type in cost_types:
        if (segment_id, cost_type) in claimed:
            continue
        claimed.add((segment_id, cost_type))
        amounts = actual.get(cost_type)
        if amounts:
            claimed_now[cost_type] = amounts
    return claimed_now


def _split_cost_across(cost: CostBreakdown, parts: int) -> list[CostBreakdown]:
    """Split a cost billed as a whole into ``parts`` shares, giving the remainder to the last share.

    The remainder is added so the split shares sum to the original value exactly: callers accumulate episode/project
    totals from the shares, and if each share were rounded independently, the error would grow with the number of
    shots into a user-visible total.
    """
    if parts <= 0:
        return []
    split: list[CostBreakdown] = [{} for _ in range(parts)]
    for currency, amount in cost.items():
        share = round(amount / parts, 6)
        for bucket in split[:-1]:
            bucket[currency] = share
        split[-1][currency] = round(amount - share * (parts - 1), 6)
    return split


class _AssumeResolvedAssetsAvailable:
    def is_available(self, asset: ResolvedReferenceAsset) -> bool:
        del asset
        return True


def _scripts_have_end_frame(episodes_meta: Sequence[Any], scripts: dict[str, dict[str, Any]]) -> bool:
    for ep_meta in episodes_meta:
        if not isinstance(ep_meta, dict):
            continue
        script = scripts.get(ep_meta.get("script_file", ""))
        if not script:
            continue
        try:
            raw_segments, _, _, _, _ = get_storyboard_items(script)
        except ScriptEditError:
            continue
        if any(isinstance(seg, dict) and seg.get("end_frame_image") for seg in raw_segments):
            return True
    return False


class CostEstimationService:
    def __init__(
        self,
        resolver: ConfigResolver,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        project_path: Path | None = None,
    ) -> None:
        self._resolver = resolver
        self._session_factory = session_factory
        self._project_path = project_path

    async def compute(
        self,
        project_data: dict[str, Any],
        scripts: dict[str, dict[str, Any]],
        *,
        project_name: str,
    ) -> dict[str, Any]:
        episodes_meta = project_data.get("episodes", [])
        is_reference_video = is_reference_video_project(project_data)

        # Resolve current model config (sharing a single session). Estimates are based on T2I (T2I/I2I are orthogonal
        # capability slots; a missing T2I must not fall back to I2I, which would price with the wrong capability's
        # price list).
        # The project override priority for image/video is resolved uniformly by ConfigResolver, sharing the same
        # payload>project>global default chain as the execution path; payload is passed as None here (an estimate has
        # no historical task payload to drain).
        request_facts_lookup = configured_reference_request_facts(project_data, self._resolver)
        reference_facts: dict[VideoGenerationType, VideoRequestFacts] = {}
        end_frame_facts: VideoRequestFacts | VideoRequestFactsFailure | None = None
        if is_reference_video:
            for generation_type in _VIDEO_BUCKETS:
                # Units that actually use this bucket get a structured blocker from the projector; config problems of
                # an unused bucket should not bring down the whole cost page.
                evaluated = await request_facts_lookup(generation_type)
                if isinstance(evaluated, VideoRequestFacts):
                    reference_facts[generation_type] = evaluated
        async with self._resolver.session() as r:
            if not is_reference_video:
                storyboard_facts, end_frame_facts = await read_video_facts_pair(
                    project_data,
                    route="storyboard",
                    generation_type="i2v",
                    resolver=r,
                    include_end_frame=_scripts_have_end_frame(episodes_meta, scripts),
                )
            else:
                storyboard_facts = None
            try:
                from lib.video_runtime.image_resolution import ImageRuntime

                resolved_image, _ = await ImageRuntime(r).read_identity(project_data, "t2i")
                image_provider, image_model = resolved_image.provider_id, resolved_image.model_id
            except (ValueError, SQLAlchemyError):
                image_provider, image_model = "unknown", "unknown"

            # T2I slot resolution tier: shares the tier selection of ``grid_resolution`` with route enqueueing and
            # Agent tools, so the estimated grid count does not drift from the actually enqueued count; the same tier
            # is also the pricing tier for both storyboard image paths. When grid images are not configured, the floor
            # tier is taken via ``grid_image_size`` (same source as the tier ``execute_grid_task`` sends); when
            # regular storyboard images are not configured, no resolution is sent, as on the execution side, and the
            # price table's default tier is used. Resolved before both paths, so grid and non-grid projects share this
            # one IO. Pricing and execution use the same T2I slot and the same project config, but different identity
            # keys (registry ``model_id`` here, the constructed backend model on the execution side); on providers
            # where the two diverge, the estimated tier may differ from the actually rendered tier.
            image_resolution = await resolve_image_resolution(r, project_data)
            image_quality = project_image_quality(project_data, image_provider, image_model)
            grid_allow_large = large_grid_allowed(image_resolution)

            video_identity: dict[VideoGenerationType, tuple[str, str]] = {}
            for generation_type in _VIDEO_BUCKETS if is_reference_video else ("i2v",):
                bucket_facts = reference_facts.get(generation_type)
                if generation_type == "i2v" and isinstance(storyboard_facts, VideoRequestFacts):
                    bucket_facts = storyboard_facts
                if bucket_facts is not None:
                    bucket_provider = bucket_facts.provider_id
                    bucket_model = bucket_facts.model_id
                else:
                    try:
                        from lib.video_runtime.resolution import VideoRuntime

                        resolved_video = (await VideoRuntime(r).read_bucket(project_data, generation_type)).snapshot
                        bucket_provider, bucket_model = resolved_video.provider_id, resolved_video.model_id
                    except (ValueError, SQLAlchemyError):
                        bucket_provider, bucket_model = "unknown", "unknown"
                video_identity[generation_type] = bucket_provider, bucket_model

            try:
                tts_settings = await r.resolve_tts_synthesis_settings(project_data, validate_profile=False)
            except ValueError:
                tts_settings = None
            audio_provider, audio_model = (
                (tts_settings.provider_id, tts_settings.model_id)
                if tts_settings is not None
                else ("unknown", "unknown")
            )

        # Get actual costs + quote sources of custom provider models (pre-queried from the DB, same source as actual
        # billing)
        async with self._session_factory() as session:
            actual_by_segment = await UsageRepository(session).get_actual_costs_by_segment(project_name)
            image_price = await load_custom_price_source(session, image_provider, image_model)
            image_multiplier = await get_provider_multiplier(session, image_provider)
            audio_price = await load_custom_price_source(session, audio_provider, audio_model)
            audio_multiplier = await get_provider_multiplier(session, audio_provider)
            # The two buckets often resolve to the same model; dedupe by identity before looking up the unit price, so
            # the DB is not hit twice.
            video_prices: dict[tuple[str, str], VideoPriceSource] = {}
            price_identities = list(video_identity.values())
            if isinstance(end_frame_facts, VideoRequestFacts):
                price_identities.append((end_frame_facts.provider_id, end_frame_facts.model_id))
            for bucket_provider, bucket_model in price_identities:
                if (bucket_provider, bucket_model) not in video_prices:
                    video_prices[(bucket_provider, bucket_model)] = await load_video_price_source(
                        session, bucket_provider, bucket_model
                    )

        project_video_provider, project_video_model = video_identity[
            video_bucket_for_generation_mode(project_data.get("generation_mode"))
        ]

        grid_enabled = grid_storyboard_enabled(project_data)
        aspect_ratio = _storyboard_aspect_ratio(project_data)
        # Aspect ratio sent with the video request, same parsing as the generation task; Ark converts video tokens by
        # it
        video_aspect_ratio = resolve_video_aspect_ratio(project_data)

        # Precompute the unit price of regular storyboard images (by the configured resolution tier; estimates use
        # text-to-image, without reference images). Grid images are priced one by one within the episode by each
        # grid's aspect ratio; when resolution is not configured, the tier is taken via ``grid_image_size``, as on the
        # execution side.
        image_unit_cost = _quote_image(
            image_provider,
            image_model,
            image_price,
            multiplier=image_multiplier,
            image_size=image_resolution,
            aspect_ratio=aspect_ratio,
            reference_count=0,
            stored_quality=image_quality,
        )
        grid_quotes: dict[str, tuple[float, str] | None] = {}

        def _grid_quote(grid_aspect_ratio: str) -> tuple[float, str] | None:
            if grid_aspect_ratio not in grid_quotes:
                grid_quotes[grid_aspect_ratio] = _quote_image(
                    image_provider,
                    image_model,
                    image_price,
                    multiplier=image_multiplier,
                    image_size=grid_image_size(image_resolution, image_provider, image_model),
                    aspect_ratio=grid_aspect_ratio,
                    reference_count=0,
                    stored_quality=image_quality,
                )
            return grid_quotes[grid_aspect_ratio]

        episodes_result = []
        proj_est: dict[str, CostBreakdown] = {}
        # Items that should have an estimate but were not counted because the model has no price; together with the
        # actual side, lets the frontend tell "0" from "unknown"
        estimate_unpriced: UnpricedCounts = Counter()
        proj_act: dict[str, CostBreakdown] = {}
        claimed_actual: set[tuple[str, str]] = set()

        def _accumulate_episode(
            ep_meta: dict[str, Any],
            segments_result: list[dict[str, Any]],
            ep_est: dict[str, CostBreakdown],
            ep_act: dict[str, CostBreakdown],
        ) -> None:
            """Take one episode's estimation result and merge it into the project-level totals (the shared finishing
            step of both estimation paths).
            """
            episodes_result.append(
                {
                    "episode": ep_meta.get("episode"),
                    "title": ep_meta.get("title", ""),
                    "segments": segments_result,
                    "totals": {"estimate": ep_est, "actual": ep_act},
                }
            )
            for cost_type in ("image", "video", "audio"):
                proj_est[cost_type] = _merge_breakdowns(proj_est.get(cost_type, {}), ep_est.get(cost_type, {}))
                proj_act[cost_type] = _merge_breakdowns(proj_act.get(cost_type, {}), ep_act.get(cost_type, {}))

        # The reference-to-video path skips the shot step; all content modes are billed and shown per self-contained
        # reference_unit.
        #
        # The generation path takes the project generation mode as the single source of truth; the whole project uses
        # one generation mode, unchanged per episode (the script carries no generation mode info); bucketing inside
        # reference-to-video is then split per unit by the request projection based on current assets.
        #
        availability: ReferenceAssetAvailability = _AssumeResolvedAssetsAvailable()
        expansion: ReferenceExpansionCache | None = None
        asset_links: ReferenceAssetLinkCheck | None = None
        if is_reference_video and self._project_path is not None:
            asset_links = configured_asset_link_check(project_path=self._project_path, resolver=self._resolver)
            # The whole estimation shares one determination: a manifest snapshot is read at construction, read-only,
            # and put into the worker thread.
            current = await asyncio.to_thread(CurrentReferenceAssets, self._project_path, project_data)
            availability = MemoizedReferenceAssets(current)
            # The reference catalog and candidate path resolution are likewise shared by the whole estimation, not
            # rebuilt per unit.
            expansion = ReferenceExpansionCache(project_data, self._project_path)

        for ep_meta in episodes_meta:
            script_file = ep_meta.get("script_file", "")
            script = scripts.get(script_file)
            if not script:
                continue

            raw_units = script.get("video_units")
            video_units: list[Any] = raw_units if isinstance(raw_units, list) else []
            estimate_by_unit = is_reference_video

            if estimate_by_unit:
                segments_result, ep_est, ep_act = await self._estimate_unit_reference_video_episode(
                    project_name=project_name,
                    project=project_data,
                    script_file=script_file,
                    units=video_units,
                    availability=availability,
                    expansion=expansion,
                    request_facts_lookup=request_facts_lookup,
                    asset_links=asset_links,
                    video_prices=video_prices,
                    actual_by_segment=actual_by_segment,
                    claimed_actual=claimed_actual,
                    unpriced=estimate_unpriced,
                )
                _accumulate_episode(ep_meta, segments_result, ep_est, ep_act)
                continue

            try:
                raw_segments, id_key, _, _, _ = get_storyboard_items(script)
            except ScriptEditError as exc:
                # A single episode's dirty script (corrupted segments/scenes keys) should not make the whole project
                # cost estimate 5xx; degrade by estimating that episode as 0 (raw_segments=[]) + a warning so ops
                # know, and the UI can still show the estimates of the other healthy episodes.
                logger.warning("Cost estimate skipped invalid script %s: %s", script_file, exc)
                raw_segments, id_key = [], "segment_id"

            # Grid assembly: precompute the image cost share of each segment. Shares are identified by the entry's
            # position in ``raw_segments``, the same rule as the actual-cost apportionment below (see the reason
            # there); groups are cut in order by ``group_scenes_by_segment_break``, contiguous with no overlap or
            # gaps, so the position is the in-group index plus the lengths of the preceding groups.
            grid_cost_per_index: dict[int, tuple[float, str]] = {}
            grid_unpriced_indices: set[int] = set()
            if grid_enabled:
                group_offset = 0
                for group in group_scenes_by_segment_break(raw_segments, id_key):
                    n = len(group)
                    # The grid count comes from the same source as actual enqueueing (plan_grid_chunks): groups over
                    # the limit are billed by the count after chunking, so estimation and execution do not drift.
                    plans = plan_grid_chunks(group, aspect_ratio, allow_large_grid=grid_allow_large)
                    quotes = [_grid_quote(layout.grid_aspect_ratio) for _, layout in plans]
                    indices = range(group_offset, group_offset + n)
                    if quotes and all(quote is not None for quote in quotes):
                        priced = [quote for quote in quotes if quote is not None]
                        per_scene_cost = round(sum(amount for amount, _ in priced) / n, 6)
                        grid_cost_per_index.update(dict.fromkeys(indices, (per_scene_cost, priced[0][1])))
                    elif quotes:
                        grid_unpriced_indices.update(indices)
                    group_offset += n

            # --- Grid actual cost apportionment ---
            # Apportioned shares are identified by the entry's position in raw_segments, not the entry ID: ADR 0053
            # accepts multiple entries covered by one grid sharing the same ID; positions are unique while IDs are
            # not, and only organizing by position lets each entry (including same-ID entries) consume its own share
            # exactly once.
            # --- Grid actual cost apportionment ---
            grid_to_indices: dict[str, list[int]] = {}
            for idx, seg in enumerate(raw_segments):
                gid = get_generated_assets(seg).get("grid_id")
                if gid and seg.get(id_key, ""):
                    grid_to_indices.setdefault(gid, []).append(idx)

            # Compute each position's share grid by grid; the remainder compensation of ``_split_cost_across`` ensures
            # the shares sum exactly to the frozen actual cost.
            grid_actual_per_index: dict[int, CostBreakdown] = {}
            for gid, indices in grid_to_indices.items():
                grid_cost = _claim_actual(actual_by_segment, claimed_actual, gid, ("image",)).get("image", {})
                if grid_cost:
                    grid_actual_per_index.update(zip(indices, _split_cost_across(grid_cost, len(indices)), strict=True))

            segments_result = []
            ep_est: dict[str, CostBreakdown] = {}
            ep_act: dict[str, CostBreakdown] = {}

            for idx, seg in enumerate(raw_segments):
                seg_id = seg.get(id_key, "")
                unit_facts = end_frame_facts if seg.get("end_frame_image") else storyboard_facts
                duration = seg.get("duration_seconds")
                if duration is None:
                    duration = project_data.get("default_duration")
                    if not duration:
                        duration = (
                            unit_facts.allowed_durations[0]
                            if isinstance(unit_facts, VideoRequestFacts) and unit_facts.allowed_durations
                            else DEFAULT_PLANNED_DURATION_SECONDS
                        )
                if seg.get("end_frame_image") and isinstance(unit_facts, VideoRequestFacts):
                    unit_facts = end_frame_duration_failure(unit_facts, duration) or unit_facts

                est_image: CostBreakdown = {}
                est_video: CostBreakdown = {}
                est_audio: CostBreakdown = {}

                if idx in grid_cost_per_index:
                    cost_amount, cost_currency = grid_cost_per_index[idx]
                    _add_cost(est_image, cost_amount, cost_currency)
                elif idx in grid_unpriced_indices or image_unit_cost is None:
                    estimate_unpriced["image", image_provider, image_model] += 1
                else:
                    _add_cost(est_image, image_unit_cost[0], image_unit_cost[1])

                if isinstance(unit_facts, VideoRequestFacts) and is_int(duration, minimum=1):
                    try:
                        video_quote = quote_video_request_from_price(
                            VideoRequestCostFacts(
                                unit_facts,
                                duration,
                                aspect_ratio=video_aspect_ratio,
                                has_first_frame=True,
                            ),
                            video_prices[(unit_facts.provider_id, unit_facts.model_id)],
                        )
                        if video_quote.amount is None or video_quote.currency is None:
                            estimate_unpriced["video", unit_facts.provider_id, unit_facts.model_id] += 1
                        else:
                            _add_cost(est_video, video_quote.amount, video_quote.currency)
                    except ValueError:
                        logger.debug("Cannot compute the video estimate for %s", seg_id, exc_info=True)

                # Narration audio is estimated from novel_text (only narration/commentary segments carry source text)
                novel_text = seg.get("novel_text")
                narration_text = novel_text.strip() if isinstance(novel_text, str) else ""
                narration_chars = len(narration_text)
                if narration_chars and tts_settings is not None:
                    # Same catalog lookup and calculator as settlement: characters are counted per the price table's
                    # "CJK character counts as 2"; models priced by token have no estimation function and are recorded
                    # as unpriced. Custom provider models are priced by their matching entry's price table.
                    audio_requests = (Usage(text=narration_text),)
                    audio_cost = (
                        audio_price.price(
                            model=audio_model,
                            media_type="audio",
                            requests=audio_requests,
                            provider_multiplier=audio_multiplier,
                            estimate=True,
                        )
                        if audio_price is not None
                        else price_builtin_call(
                            provider=audio_provider,
                            model=audio_model,
                            media_type="audio",
                            requests=audio_requests,
                            provider_multiplier=audio_multiplier,
                            estimate=True,
                        )
                    )
                    if isinstance(audio_cost, Priced):
                        _add_cost(est_audio, audio_cost.amount, audio_cost.currency)
                    else:
                        estimate_unpriced["audio", audio_provider, audio_model] += 1

                seg_actual = _claim_actual(actual_by_segment, claimed_actual, seg_id)
                act_image: CostBreakdown = seg_actual.get("image", {})
                if idx in grid_actual_per_index:
                    act_image = _merge_breakdowns(act_image, grid_actual_per_index[idx])
                act_video: CostBreakdown = seg_actual.get("video", {})
                act_audio: CostBreakdown = seg_actual.get("audio", {})

                segments_result.append(
                    {
                        "segment_id": seg_id,
                        "duration_seconds": duration,
                        **(
                            {
                                "request_projection": {
                                    "allowed": False,
                                    "problems": [
                                        ProjectionProblem.from_request_facts_failure(
                                            unit_facts, locations=(("video_provider_i2v",),)
                                        ).to_payload(unit_id=seg_id)
                                    ],
                                }
                            }
                            if isinstance(unit_facts, VideoRequestFactsFailure)
                            else {}
                        ),
                        "estimate": {"image": est_image, "video": est_video, "audio": est_audio},
                        "actual": {"image": act_image, "video": act_video, "audio": act_audio},
                    }
                )

                seg_est_by_type = {"image": est_image, "video": est_video, "audio": est_audio}
                seg_act_by_type = {"image": act_image, "video": act_video, "audio": act_audio}
                for cost_type in ("image", "video", "audio"):
                    ep_est[cost_type] = _merge_breakdowns(
                        ep_est.get(cost_type, {}),
                        seg_est_by_type[cost_type],
                    )
                    ep_act[cost_type] = _merge_breakdowns(
                        ep_act.get(cost_type, {}),
                        seg_act_by_type[cost_type],
                    )

            _accumulate_episode(ep_meta, segments_result, ep_est, ep_act)

        # Historical billing not claimed by the current script is still real spending. Canonical segment/unit IDs
        # carry an E{n} prefix and can be backfilled to their episode; records that cannot be identified or whose
        # episode no longer exists are still included in the project total.
        episodes_by_number = {ep["episode"]: ep for ep in episodes_result}
        # Episodes whose script file is missing or not yet generated are not in the estimation result, but their
        # historical spending still belongs to that episode. Add an episode result containing only the actual cost as
        # needed, so the money shows on the episode row instead of silently falling back to the project total.
        meta_by_number = {ep_meta.get("episode"): ep_meta for ep_meta in episodes_meta}

        def _attribution_target(episode_number: int) -> dict[str, Any] | None:
            existing = episodes_by_number.get(episode_number)
            if existing is not None:
                return existing
            ep_meta = meta_by_number.get(episode_number)
            if ep_meta is None:
                return None
            created: dict[str, Any] = {
                "episode": episode_number,
                "title": ep_meta.get("title", ""),
                "segments": [],
                "totals": {"estimate": {}, "actual": {}},
            }
            episodes_result.append(created)
            episodes_by_number[episode_number] = created
            return created

        for segment_id, actual_by_type in actual_by_segment.items():
            if text_cost := actual_by_type.get("text"):
                proj_act["text"] = _merge_breakdowns(proj_act.get("text", {}), text_cost)
            if segment_id == PROJECT_LEVEL_SEGMENT_KEY:
                continue
            match = re.match(r"^E(\d+)(?:S|U)", segment_id)
            for cost_type in ACTUAL_COST_TYPES:
                amounts = actual_by_type.get(cost_type, {})
                if not amounts or (segment_id, cost_type) in claimed_actual:
                    continue
                proj_act["unassigned"] = _merge_breakdowns(proj_act.get("unassigned", {}), amounts)
                episode_result = _attribution_target(int(match.group(1))) if match else None
                if episode_result is not None:
                    episode_actual = episode_result["totals"]["actual"]
                    episode_actual["unassigned"] = _merge_breakdowns(
                        episode_actual.get("unassigned", {}),
                        amounts,
                    )
        # Added episode results are appended at the end; re-sort to the episode order of project.json so episode rows
        # on the cost page do not jump out of order.
        meta_order = {ep_meta.get("episode"): i for i, ep_meta in enumerate(episodes_meta)}
        episodes_result.sort(key=lambda ep: meta_order.get(ep["episode"], len(meta_order)))

        # Project-level actual costs (characters/scenes/props/products sheets; segment_id is null)
        async with self._session_factory() as session:
            usage_repo = UsageRepository(session)
            project_image_by_type = await usage_repo.get_project_image_costs_by_asset_type(project_name)
            # Successful calls with a NULL cost are unpriced; calls priced at zero (0) are a real 0 and are not
            # included.
            actual_unpriced: UnpricedCounts = Counter()
            for call_type, provider, model, calls in await usage_repo.get_unpriced_calls_by_model(project_name):
                actual_unpriced[call_type, provider, model] += calls
            provider_names = await usage_repo.provider_display_names(
                {provider for _, provider, _ in (*estimate_unpriced, *actual_unpriced)}
            )
            # Has artifacts but no local media call record (e.g. imported projects, generated on another machine):
            # actual cost cannot be computed
            missing_local_calls = not await usage_repo.has_media_calls(project_name) and _has_generated_media(
                project_data, scripts
            )
        for asset_type in ("characters", "scenes", "props", "products"):
            bucket = project_image_by_type.get(asset_type)
            if bucket:
                proj_act[asset_type] = bucket
        # Among billing records with an empty segment_id, sheets are already listed separately by type, and the rest
        # is still real spending: images that cannot be classified by output_path, and historical video/audio rows
        # from before the segment_id column was backfilled. They have no episode attribution clue and are only merged
        # into the project-level "unattributed".
        project_level_actual = actual_by_segment.get(PROJECT_LEVEL_SEGMENT_KEY, {})
        for amounts in (
            project_image_by_type.get("other", {}),
            project_level_actual.get("video", {}),
            project_level_actual.get("audio", {}),
        ):
            if amounts:
                proj_act["unassigned"] = _merge_breakdowns(proj_act.get("unassigned", {}), amounts)

        return {
            "project_name": project_name,
            "models": {
                "image": {"provider": image_provider, "model": image_model},
                "video": {"provider": project_video_provider, "model": project_video_model},
                "audio": {"provider": audio_provider, "model": audio_model},
            },
            "episodes": episodes_result,
            "project_totals": {"estimate": proj_est, "actual": proj_act},
            "unpriced": {
                "estimate": _unpriced_payload(estimate_unpriced, provider_names),
                "actual": _unpriced_payload(actual_unpriced, provider_names),
            },
            "missing_local_calls": missing_local_calls,
        }

    async def _estimate_unit_reference_video_episode(
        self,
        *,
        project_name: str,
        project: dict[str, Any],
        script_file: str,
        units: list[Any],
        availability: ReferenceAssetAvailability,
        expansion: ReferenceExpansionCache | None,
        request_facts_lookup: ReferenceRequestFactsLookup,
        asset_links: ReferenceAssetLinkCheck | None,
        video_prices: dict[tuple[str, str], VideoPriceSource],
        actual_by_segment: ActualBySegment,
        claimed_actual: set[tuple[str, str]],
        unpriced: UnpricedCounts,
    ) -> tuple[list[dict[str, Any]], dict[str, CostBreakdown], dict[str, CostBreakdown]]:
        """Valuation of a reference_video episode: the unit itself is the display and billing granularity.

        The unit itself is the smallest addressable unit; the frontend canvas and cost panel both index by
        ``unit_id`` (see ``ReferenceVideoCanvas`` reading ``_segmentIndex.get(unit.unit_id)`` from ``cost-store``),
        so the ``_split_cost_across`` step is not needed here.

        Tier selection first hydrates the currently usable images the unit references (file exists and is claimed by
        the artifact manifest, the same criterion as admission and execution; has images -> r2v, units degraded to
        no images -> i2v), then resolves the capabilities of that bucket's model; when declared references and
        actual assets diverge, a structured blocker is returned instead of switching buckets for a fake quote.
        The request duration basis is ``unit.duration_seconds``; the tier is chosen by it and billed with the same
        bucket's model, aligned with the seconds of the execution request; the narration delivery method does not
        affect the video request or this quote.

        No image/audio valuation dimensions: this mode skips the shot step (no storyboard images), and the unit body
        is one whole passage without narration/voice-over text fields that could be priced as audio independently.
        Actual costs are passed through as-is along the three dimensions of ``actual_by_segment[unit_id]``:
        ``lib/generation/media_generator.py`` writes unit_id into usage's segment_id when billing ``resource_type ==
        "reference_videos"``, consistent with this function's output identity. Historical spending recorded by shot
        ID (``E1S1`` etc.) before switching modes is not shown here: there is no mapping between units and shots, so
        there is nowhere to attribute it.

        Units with an empty body or hitting ``video_unit_replan_problems`` produce no estimate: these units would be
        rejected by ``video_batch_admission.reference_unit_task_spec``, and a non-zero valuation would display a
        cost with no basis; the criterion shares the same body and replan problem model as the enqueue side and must
        not set up its own handling, or the two would drift. But the unit is still kept in full and included in the
        totals: not being enqueueable only affects whether new estimates are produced, not whether the unit was ever
        successfully generated (``actual_by_segment[unit_id]`` records historical actual cost, unrelated to the
        unit's current edit state): if a unit was generated successfully and the script was later edited into a
        non-enqueueable state, its historical spending must not disappear from the segment/episode/project totals
        because of that.
        """
        segments_result: list[dict[str, Any]] = []
        ep_est: dict[str, CostBreakdown] = {}
        ep_act: dict[str, CostBreakdown] = {}

        projector = ReferenceUnitRequestProjector(request_facts_lookup, availability, asset_links)

        def _screen_candidates() -> list[tuple[dict[str, Any], str, bool]]:
            # (unit, unit_id, enqueueable); filter valid units first, and hydrate only the enqueueable ones.
            candidates: list[tuple[dict[str, Any], str, bool]] = []
            for unit in units:
                if not isinstance(unit, dict):
                    continue
                # unit_id must originally be a string: at enqueue execution the unit is located by comparing this
                # string with the script's raw (unconverted) value (``execute_reference_video_task``); bare truthy
                # values like numbers/booleans pass this estimate after str(), but at execution the unit would never
                # be found due to the type mismatch; the estimate must not show a cost that can never actually run.
                raw_unit_id = unit.get("unit_id")
                if not isinstance(raw_unit_id, str) or not raw_unit_id:
                    continue
                # Non-string text (e.g. a bare "text": true/1) likewise must not let a single dirty record abort the
                # whole estimate.
                text = unit.get("text")
                enqueueable = (
                    unit.get(PENDING_AUTHORING_FIELD) is not True
                    and isinstance(text, str)
                    and bool(text.strip())
                    and not video_unit_replan_problems(unit)
                )
                candidates.append((unit, raw_unit_id, enqueueable))
            return candidates

        # Scripts edited by the Agent or externally may contain non-numeric duration_seconds (e.g. "bad"/list/dict);
        # invalid content of a single unit should not fail the whole project estimate, so ValueError/TypeError from
        # asset resolution, hydration and request projection only skip that unit. Capability resolution errors are
        # turned into structured blockers by the projector and kept normally in that unit's quote result.
        def _hydrate_episode() -> tuple[list[tuple[dict[str, Any], str, bool]], list[ReferenceUnitHydration | None]]:
            candidates = _screen_candidates()
            # Aligned item by item with candidates; None at positions that are not enqueueable or failed hydration.
            hydrations: list[ReferenceUnitHydration | None] = []
            for unit, unit_id, enqueueable in candidates:
                hydration = None
                if not enqueueable:
                    hydrations.append(hydration)
                    continue
                try:
                    if self._project_path is None or expansion is None:
                        resolved_assets: Sequence[ResolvedReferenceAsset] = [
                            ResolvedReferenceAsset(
                                path=Path(f"{reference.type}/{reference.name}.png"),
                                reference=reference,
                            )
                            for reference in unit_reference_declarations(project, unit)
                        ]
                    else:
                        resolved_assets = resolve_reference_assets(
                            project, self._project_path, unit, expansion=expansion
                        )
                    hydration = hydrate_unit_references(
                        project,
                        unit,
                        resolved_assets,
                        availability,
                        catalog=expansion.catalog if expansion is not None else None,
                    )
                except (ValueError, TypeError):
                    logger.warning("Cost estimate skipped unit %s with an invalid duration", unit_id, exc_info=True)
                hydrations.append(hydration)
            return candidates, hydrations

        # Parsing dialogue lines and mentions per unit is heavy CPU work, and expanding candidates and availability
        # checks touch the filesystem; filtering and hydration of the whole episode go into the worker thread at once,
        # not queued unit by unit.
        candidates, hydrations = await asyncio.to_thread(_hydrate_episode)

        for (unit, unit_id, enqueueable), hydration in zip(candidates, hydrations, strict=True):
            est_video: CostBreakdown = {}
            projection_problems: list[dict[str, Any]] = []
            projection = None
            if enqueueable:
                if hydration is not None:
                    try:
                        projection = await projector.project_hydrated(
                            project=project,
                            unit=unit,
                            hydration=hydration,
                            options=ReferenceRequestOptions(),
                        )
                    except (ValueError, TypeError):
                        logger.warning("Cost estimate skipped unit %s with an invalid duration", unit_id, exc_info=True)
                        projection = None
                if projection is not None:
                    projection_problems = projection.problem_payloads()
                    blockers = [
                        problem
                        for problem in projection.blocking_problems
                        if problem.code != "reference_duration_confirmation_required"
                    ]
                else:
                    blockers = []
                if projection is not None and projection.cost is not None and not blockers:
                    cost = projection.cost
                    price = video_prices.get((cost.provider_id, cost.model_id))
                    if price is not None:
                        try:
                            priced_quote = quote_video_request_from_price(cost, price)
                        except ValueError:
                            logger.warning(
                                "Cannot compute the exact cost of reference unit %s provider=%s model=%s duration=%s",
                                unit_id,
                                cost.provider_id,
                                cost.model_id,
                                cost.duration_seconds,
                                exc_info=True,
                            )
                        else:
                            if priced_quote.amount is None or priced_quote.currency is None:
                                unpriced["video", cost.provider_id, cost.model_id] += 1
                            else:
                                _add_cost(est_video, priced_quote.amount, priced_quote.currency)

            unit_actual = _claim_actual(actual_by_segment, claimed_actual, unit_id)
            act_image: CostBreakdown = unit_actual.get("image", {})
            act_video: CostBreakdown = unit_actual.get("video", {})
            act_audio: CostBreakdown = unit_actual.get("audio", {})

            segments_result.append(
                {
                    "segment_id": unit_id,
                    "duration_seconds": unit.get("duration_seconds", 8),
                    "request_projection": (
                        {
                            **projection.to_advisory_payload(),
                            "capability": projection.hydrated_generation_type,
                            "problems": projection_problems,
                        }
                        if enqueueable and projection is not None
                        else {
                            "provider_id": None,
                            "model_id": None,
                            "capability": None,
                            "duration_input": None,
                            "request_duration": None,
                            "problems": projection_problems,
                        }
                    ),
                    "estimate": {"image": {}, "video": est_video, "audio": {}},
                    "actual": {"image": act_image, "video": act_video, "audio": act_audio},
                }
            )
            ep_est["video"] = _merge_breakdowns(ep_est.get("video", {}), est_video)
            for cost_type, amounts in (("image", act_image), ("video", act_video), ("audio", act_audio)):
                ep_act[cost_type] = _merge_breakdowns(ep_act.get(cost_type, {}), amounts)

        return segments_result, ep_est, ep_act


ImageLane = Literal["t2i", "i2i"]


async def estimate_image_batch_cost(
    project: dict[str, Any],
    lanes: Sequence[ImageLane],
    *,
    aspect_ratio: str,
    resolver: ConfigResolver,
    session_factory: async_sessionmaker[AsyncSession],
) -> BatchCostEstimate:
    """Estimated cost of an image generation batch under the current project config: totals the priced part and counts
    the unpriced images.

    Each image is priced by its own image-generation channel: text-to-image and image-to-image are two orthogonal
    capability slots and may be configured with different models.
    The resolution tier is taken from the model resolved by the channel, as on the execution side; if not available
    it is not sent, and the price table's default tier is used. ``aspect_ratio`` is the ratio sent for this batch of
    images (needed by models priced by size). For a channel whose provider cannot be resolved, whose DB read fails
    or that cannot be priced, every image under it counts as unpriced.
    """

    counts = Counter(lanes)
    total: CostBreakdown = {}
    unpriced = 0
    for lane, count in counts.items():
        quote = await _quote_image_lane(
            project, lane, aspect_ratio=aspect_ratio, resolver=resolver, session_factory=session_factory
        )
        if quote is None:
            unpriced += count
        else:
            _add_cost(total, quote[0] * count, quote[1])
    return BatchCostEstimate(total=total, unpriced_count=unpriced)


async def chosen_image_identity(
    project: dict[str, Any], lane: Literal["t2i", "i2i"], provider: str, model: str, resolver: ConfigResolver
) -> tuple[ProviderModel, str | None]:
    """Read an image model chosen for one request ("Generate with …") on this lane, through the same gate as
    generation: it must resolve to exactly that model (an untrusted provider would fall back to the configured layers)
    and have the lane's capability. Returns the identity and the model's default resolution; raises ValueError."""
    from lib.capabilities.kernel import bucket_fit
    from lib.config.resolver import ImageBucketCapabilityError
    from lib.video_runtime.image_resolution import ImageRuntime

    payload = {"image_provider": provider, "image_model": model}
    runtime = ImageRuntime(resolver)
    resolved, default_resolution = await runtime.read_identity(project, lane, payload=payload)
    if (resolved.provider_id, resolved.model_id) != (provider, model):
        raise ValueError("image_model_unavailable")
    snapshot = await runtime.read_bucket(project, lane, payload=payload)
    if lane in bucket_fit("image", snapshot):
        raise ImageBucketCapabilityError(generation_type=lane, provider_id=provider, model_id=model)
    return resolved, default_resolution


async def quote_image_models(
    project: dict[str, Any],
    lane: Literal["t2i", "i2i"],
    models: Sequence[str],
    *,
    aspect_ratio: str,
    reference_count: int,
    resolver: ConfigResolver,
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, dict[str, object]]:
    """Per image model ("provider/model"): the estimated cost of one image of this lane (``cost`` None when
    unpriced), or ``unavailable`` when the model can't run the lane (the same gate as generation)."""
    from lib.config.resolver import project_resolution

    quotes: dict[str, dict[str, object]] = {}
    for pair in dict.fromkeys(models):
        provider, _, model = pair.partition("/")
        if not provider or not model:
            continue
        try:
            async with resolver.session() as r:
                _, default_resolution = await chosen_image_identity(project, lane, provider, model, r)
            resolution = project_resolution(project, provider, model) or default_resolution
            async with session_factory() as session:
                quote = _quote_image(
                    provider,
                    model,
                    await load_custom_price_source(session, provider, model),
                    multiplier=await get_provider_multiplier(session, provider),
                    image_size=resolution,
                    aspect_ratio=aspect_ratio,
                    reference_count=reference_count if lane == "i2i" else 0,
                    stored_quality=project_image_quality(project, provider, model),
                )
        except (ValueError, SQLAlchemyError) as exc:
            quotes[pair] = {"unavailable": getattr(exc, "code", None) or "image_model_unavailable"}
            continue
        quotes[pair] = {"cost": {"amount": round(quote[0], 6), "currency": quote[1]} if quote else None}
    return quotes


async def _quote_image_lane(
    project: dict[str, Any],
    lane: ImageLane,
    *,
    aspect_ratio: str,
    resolver: ConfigResolver,
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[float, str] | None:
    """Estimated unit price per image on one image-generation channel; returns ``None`` when the channel cannot be
    resolved, the DB read fails or it is unpriced.
    """

    try:
        from lib.config.resolver import project_resolution
        from lib.video_runtime.image_resolution import ImageRuntime

        async with resolver.session() as r:
            resolved, default_resolution = await ImageRuntime(r).read_identity(project, lane)
            provider, model = resolved.provider_id, resolved.model_id or ""
            resolution = project_resolution(project, provider, model) or default_resolution
        async with session_factory() as session:
            return _quote_image(
                provider,
                model,
                await load_custom_price_source(session, provider, model),
                multiplier=await get_provider_multiplier(session, provider),
                image_size=resolution,
                aspect_ratio=aspect_ratio,
                # Image-to-image only knows it uses reference images, not how many: price tables that need the
                # reference image count are recorded as unpriced.
                reference_count=0 if lane == "t2i" else None,
                stored_quality=project_image_quality(project, provider, model),
            )
    except (ValueError, SQLAlchemyError):
        logger.debug("Cannot estimate the cost of this image batch lane=%s", lane, exc_info=True)
        return None
