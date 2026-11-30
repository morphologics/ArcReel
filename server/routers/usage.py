"""
API call statistics routes

Provides call record queries and summary statistics endpoints.
"""

import asyncio
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, cast
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from lib.backends.providers import CallStatus, CallType
from lib.billing.usage_summary import UsageFilterOptions, UsageWindowTooWideError, build_summary
from lib.config.registry import PROVIDER_REGISTRY
from lib.custom_provider import is_custom_provider, parse_provider_id
from lib.db import async_session_factory
from lib.db.base import as_utc
from lib.db.repositories.custom_provider_repo import CustomProviderRepository
from lib.db.repositories.usage_repo import (
    UsageCursor,
    UsageCursorError,
    UsageFilters,
    UsageRepository,
    UsageSessionCursor,
)
from lib.i18n import _, translate_or
from lib.infra.api_errors import NotFoundError, UnprocessableError
from lib.project.project_manager import get_project_manager
from server.i18n import Locale, Translator
from server.services.project.episode_item_refs import with_episode_item_refs

router = APIRouter()

# Two views of usage records: "generation calls" excludes Agent records, "Agent sessions" contains only Agent records.
UsageView = Literal["generation", "agent"]
_VIEW_DESCRIPTION = "View: generation (generation calls, default, no Agent records) or agent (Agent session records)"


def _view_filter(view: UsageView) -> bool:
    """View -> ``UsageFilters.agent``."""
    return view == "agent"


_CALL_STATUS_DESCRIPTION = f"Status ({'/'.join(CallStatus)})"
_BATCH_DESCRIPTION = "Generation batch id: calls that served one of its member tasks"
_EPISODE_DESCRIPTION = (
    "Episode number: calls that served a task on that episode's script (asset sheets and text calls never match)"
)
_CLIENT_DESCRIPTION = "Client label (webui, mcp, embedded, or an X-Client value); comma-separated for multiple"


# ---------------------------------------------------------------------------
# Usage record read endpoints; response shapes are declared by Pydantic models.
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 使用记录读接口；响应形状由 Pydantic 模型声明。
# ---------------------------------------------------------------------------


class EpisodeItemRef(BaseModel):
    """条目所属集的标题与播出位置、条目在本集里的当前位置；界面据此显示「标题 · 5」，不显示条目 ID。"""

    episode_title: str
    episode_position: int
    item_id: str
    # Current position (1-based) of the shot or video unit in this episode's entry array; None when the entry is no
    # longer in the script.
    item_position: int | None = None
    item_excerpt: str = ""
    item_thumbnail: str | None = None


class UsageRecord(BaseModel):
    """一次供应商调用在列表里的投影。``user_id`` 不出现。"""

    id: int
    project_name: str
    # Project title; None when the project was deleted, cannot be read or has no title, and the UI falls back to the
    # project name.
    project_title: str | None = None
    purpose: str | None = None
    task_id: str | None = None
    task_type: str | None = None
    media_type: str
    provider: str
    model: str
    status: str
    error_code: str | None = None
    error_params: Any = None
    error_message: str | None = None
    segment_id: str | None = None
    segment_ref: EpisodeItemRef | None = None
    output_path: str | None = None
    started_at: str
    finished_at: str | None = None
    duration_ms: int | None = None
    cost_amount: float | None
    # Reason code for being unpriced (``lib.billing.metering.UnpricedReason``); None for priced records.
    unpriced_reason: str | None = None
    currency: str
    # input_tokens is the total input, including cache reads and writes; uncached input = input_tokens - cache reads -
    # both cache write tiers.
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_5m_tokens: int | None = None
    cache_write_1h_tokens: int | None = None
    usage_tokens: int | None = None
    image_input_tokens: int | None = None
    image_output_tokens: int | None = None
    text_input_tokens: int | None = None
    text_output_tokens: int | None = None
    resolution: str | None = None
    duration_seconds: int | None = None
    aspect_ratio: str | None = None
    session_id: str | None = None
    # Client label the call was made for (the creating task's source, or the X-Client of the request that made it);
    # None for records written before it was recorded and for Agent session turns.
    client: str | None = None


class UsageRecordDetail(UsageRecord):
    """详情比列表多三项重载荷，列表里不返回。"""

    prompt: str | None = None
    inputs: Any = None
    last_provider_response: Any = None
    #: The call's provider is still in the provider settings (a built-in provider, or a custom provider that was not
    #: deleted); the details link to the provider model settings based on this. ``False`` for Agent credentials,
    #: deleted custom providers and old values that are no longer built in.
    provider_in_settings: bool = False


class UsageRecordPage(BaseModel):
    """keyset 分页的一页；``next_cursor`` 为空表示已到末页。"""

    items: list[UsageRecord]
    next_cursor: str | None = None
    total: int
    # Server clock when the read started (UTC ISO); pass it as the next ``updated_since`` (API G24).
    server_time: str | None = None


# UTC range representable by the time parameters: one day of margin, so no time zone offset, the minus-one-microsecond
# of the half-open right end, or local-day conversion crosses datetime's bounds.
_EARLIEST_INSTANT = datetime(1, 1, 2, tzinfo=UTC)
_LATEST_INSTANT = datetime(9999, 12, 30, tzinfo=UTC)


def _utc_instant(value: datetime | None) -> datetime | None:
    """Convert the time parameter to UTC; moments outside the representable range get 422 rather than overflowing into
    a 500 during conversion or day folding.
    """
    if value is None:
        return None
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not _EARLIEST_INSTANT <= aware <= _LATEST_INSTANT:
        raise UnprocessableError("usage_time_out_of_range")
    return as_utc(value)


#: Public name for other routers' time query parameters (``updated_since`` on tasks and generation records).
utc_query_instant = _utc_instant


def _multi(value: str | None) -> tuple[str, ...]:
    """Comma-separated multi-select parameter; empty strings and whitespace-only items are dropped, and an empty whole
    means this dimension is not filtered.
    """
    if not value:
        return ()
    return tuple(item.strip() for item in value.split(",") if item.strip())


@router.get("/usage/records", response_model=UsageRecordPage)
async def list_usage_records(
    _t: Translator,
    project_name: str | None = Query(None, description="Project name; empty string for endpoint trial-run records"),
    provider: str | None = Query(None, description="Provider id; comma-separated for multiple"),
    model: str | None = Query(None, description="Model; comma-separated for multiple"),
    media_type: str | None = Query(None, description="Media type (image/video/text/audio); comma-separated"),
    status: str | None = Query(None, description=f"{_CALL_STATUS_DESCRIPTION}; comma-separated for multiple"),
    segment_id: str | None = Query(None, description="Segment id; comma-separated for multiple"),
    since: datetime | None = Query(None, description="Start time (inclusive), ISO 8601; UTC if no time zone"),
    until: datetime | None = Query(None, description="End time (exclusive), ISO 8601; UTC if no time zone"),
    limit: int = Query(20, ge=1, le=200, description="Records per page"),
    cursor: str | None = Query(None, description="Opaque cursor returned by the previous page"),
    view: UsageView = Query("generation", description=_VIEW_DESCRIPTION),
    task_id: str | None = Query(None, description="Generation task id; comma-separated for multiple"),
    batch_id: str | None = Query(None, description=_BATCH_DESCRIPTION),
    episode: int | None = Query(None, ge=1, description=_EPISODE_DESCRIPTION),
    client: str | None = Query(None, description=_CLIENT_DESCRIPTION),
    updated_since: datetime | None = Query(
        None,
        description=(
            "Incremental sync: only calls that started or finished at or after this moment (ISO 8601, UTC if no "
            "time zone; inclusive, dedupe by id). Pass the previous answer's server_time"
        ),
    ),
) -> UsageRecordPage:
    try:
        decoded = UsageCursor.decode(cursor) if cursor else None
    except UsageCursorError as exc:
        raise UnprocessableError("usage_cursor_invalid") from exc
    server_time = datetime.now(UTC).isoformat()

    async with async_session_factory() as session:
        page = await UsageRepository(session).list_records(
            filters=UsageFilters(
                project_name=project_name,
                providers=_multi(provider),
                models=_multi(model),
                media_types=_multi(media_type),
                since=_utc_instant(since),
                until=_utc_instant(until),
                agent=_view_filter(view),
                task_ids=_multi(task_id),
                batch_id=batch_id or None,
                episode=episode,
                clients=_multi(client),
                updated_since=_utc_instant(updated_since),
            ),
            statuses=_multi(status),
            segment_ids=_multi(segment_id),
            limit=limit,
            cursor=decoded,
        )
    page["items"] = await asyncio.to_thread(_present_records, page["items"], _t)
    return UsageRecordPage.model_validate({**page, "server_time": server_time})


def _with_segment_refs(items: list[dict[str, Any]], translate: Callable[..., str] = _) -> list[dict[str, Any]]:
    return with_episode_item_refs(
        items, id_field="segment_id", ref_field="segment_ref", projects=get_project_manager(), translate=translate
    )


def _project_titles(project_names: Iterable[str]) -> dict[str, str]:
    """Project name -> title, only for projects that can be read and have a non-empty title.

    Records are booked by project name (directory name), and the UI shows the title. Records of deleted projects
    hang on the tombstone name and the project cannot be read; like projects that fail to read or have no title,
    they are not in the map, and the UI falls back to showing the project name.
    """
    projects = get_project_manager()
    titles: dict[str, str] = {}
    for name in set(project_names):
        if not name:
            continue
        try:
            title = projects.load_project(name).get("title")
        except (OSError, ValueError):
            continue
        if isinstance(title, str) and title.strip():
            titles[name] = title.strip()
    return titles


def _present_records(items: list[dict[str, Any]], translate: Callable[..., str] = _) -> list[dict[str, Any]]:
    titles = _project_titles(item["project_name"] for item in items)
    return [
        {**item, "project_title": titles.get(item["project_name"])} for item in _with_segment_refs(items, translate)
    ]


@router.get("/usage/records/{record_id}", response_model=UsageRecordDetail)
async def get_usage_record(record_id: int, _t: Translator) -> UsageRecordDetail:
    async with async_session_factory() as session:
        record = await UsageRepository(session).get_record(record_id)
        if record is None:
            raise NotFoundError("usage_record_not_found")
        in_settings = await _provider_in_settings(session, record.get("provider") or "")
    [record] = await asyncio.to_thread(_present_records, [record], _t)
    return UsageRecordDetail.model_validate({**record, "provider_in_settings": in_settings})


async def _provider_in_settings(session: AsyncSession, provider_id: str) -> bool:
    """The provider is still in the provider settings: built-in providers are always there; custom providers must not
    be deleted.
    """
    if provider_id in PROVIDER_REGISTRY:
        return True
    if not is_custom_provider(provider_id):
        return False
    try:
        db_id = parse_provider_id(provider_id)
    except ValueError:
        return False
    return await CustomProviderRepository(session).get_provider(db_id) is not None


class UsageAgentSession(BaseModel):
    """一个 Agent 会话在会话列表里的一行；合计只含落在筛选内的记录。"""

    session_id: str
    # Session title is taken from the session metadata; None when the metadata has been deleted (``session_deleted``
    # is also true); an empty string means not named yet.
    title: str | None
    session_deleted: bool
    project_name: str
    project_title: str | None = None
    models: list[str]
    calls: int
    input_tokens: int
    output_tokens: int
    # Cost of priced records, totaled separately per currency; unpriced (NULL) records are not counted, see
    # unpriced_calls for their number.
    cost: dict[str, float]
    unpriced_calls: int
    first_started_at: str
    last_started_at: str


class UsageAgentSessionPage(BaseModel):
    """keyset 分页的一页，按最近一轮的时间倒序；``next_cursor`` 为空表示已到末页。"""

    items: list[UsageAgentSession]
    next_cursor: str | None = None
    total: int


class UsageAgentSessionRecord(BaseModel):
    """会话明细里的一条记录：一轮里某个模型的用量与费用。"""

    id: int
    started_at: str
    status: str
    prompt: str | None = None
    provider: str
    model: str
    # input_tokens is the total input, including cache reads and writes; uncached input = input_tokens - cache reads -
    # both cache write tiers.
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_5m_tokens: int | None = None
    cache_write_1h_tokens: int | None = None
    cost_amount: float | None
    unpriced_reason: str | None = None
    currency: str


class UsageAgentSessionDetail(BaseModel):
    session_id: str
    items: list[UsageAgentSessionRecord]


@router.get("/usage/sessions", response_model=UsageAgentSessionPage)
async def list_usage_sessions(
    project_name: str | None = Query(None, description="Project name"),
    provider: str | None = Query(None, description="Provider id; comma-separated for multiple"),
    model: str | None = Query(None, description="Model; comma-separated for multiple"),
    since: datetime | None = Query(None, description="Start time (inclusive), ISO 8601; UTC if no time zone"),
    until: datetime | None = Query(None, description="End time (exclusive), ISO 8601; UTC if no time zone"),
    limit: int = Query(20, ge=1, le=200, description="Sessions per page"),
    cursor: str | None = Query(None, description="Opaque cursor returned by the previous page"),
) -> UsageAgentSessionPage:
    """Agent 会话列表：按 ``session_id`` 聚合，每个会话一行，按最近一轮的时间倒序。

    筛选与 ``/usage/records`` 同口径（时间范围、项目、供应商、模型）；已经以 ``anthropic`` 落库的
    历史记录同样按会话聚合。
    """
    try:
        decoded = UsageSessionCursor.decode(cursor) if cursor else None
    except UsageCursorError as exc:
        raise UnprocessableError("usage_cursor_invalid") from exc

    async with async_session_factory() as session:
        page = await UsageRepository(session).list_agent_sessions(
            filters=UsageFilters(
                project_name=project_name,
                providers=_multi(provider),
                models=_multi(model),
                since=_utc_instant(since),
                until=_utc_instant(until),
            ),
            limit=limit,
            cursor=decoded,
        )
    titles = await asyncio.to_thread(_project_titles, (item["project_name"] for item in page["items"]))
    page["items"] = [{**item, "project_title": titles.get(item["project_name"])} for item in page["items"]]
    return UsageAgentSessionPage.model_validate(page)


@router.get("/usage/sessions/{session_id}", response_model=UsageAgentSessionDetail)
async def get_usage_session(session_id: str) -> UsageAgentSessionDetail:
    """一个 Agent 会话的明细：按时间每条记录一行，不套列表的筛选。"""
    async with async_session_factory() as session:
        items = await UsageRepository(session).list_agent_session_records(session_id)
    if not items:
        raise NotFoundError("usage_session_not_found")
    return UsageAgentSessionDetail(session_id=session_id, items=[UsageAgentSessionRecord(**item) for item in items])


class UsageStats(BaseModel):
    """一组调用的计数与分币种参考费用。"""

    calls: int
    success: int
    failed: int
    cancelled: int
    success_rate: float | None
    # Only priced calls are totaled; unpriced calls are not counted in the amount, see unpriced_calls for their
    # number.
    cost: dict[str, float]
    unpriced_calls: int


class UsageRange(BaseModel):
    """趋势覆盖的本地日区间，两端均含，与 daily 首尾桶一致。"""

    since: str
    until: str


class UsageDailyBucket(BaseModel):
    date: str
    success: int
    failed: int
    cancelled: int
    cost_by_media_type: dict[str, float]


class UsageProjectRow(UsageStats):
    project_name: str


class UsageProviderRow(UsageStats):
    provider: str
    agent: bool = False


class UsageModelRow(UsageStats):
    provider: str
    model: str
    agent: bool = False


class UsageBreakdownOther(UsageStats):
    """构成表列表外的余量：被合并的分组数与它们的合计。"""

    groups: int


class UsageProjectBreakdown(BaseModel):
    rows: list[UsageProjectRow]
    other: UsageBreakdownOther | None


class UsageProviderBreakdown(BaseModel):
    rows: list[UsageProviderRow]
    other: UsageBreakdownOther | None


class UsageModelBreakdown(BaseModel):
    rows: list[UsageModelRow]
    other: UsageBreakdownOther | None


class UsageBreakdown(BaseModel):
    project: UsageProjectBreakdown
    provider: UsageProviderBreakdown
    model: UsageModelBreakdown


class UsageFailureRateAttention(BaseModel):
    type: Literal["failure_rate"]
    provider: str
    model: str | None
    success: int
    failed: int
    failure_rate: float
    overall_failure_rate: float


class UsageConsecutiveFailuresAttention(BaseModel):
    type: Literal["consecutive_failures"]
    project_name: str
    media_type: str
    segment_id: str
    segment_ref: EpisodeItemRef | None = None
    count: int
    first_failed_at: str
    last_failed_at: str
    last_error_code: str | None


class UsageProviderOption(BaseModel):
    provider: str
    label: str


class UsageModelOption(BaseModel):
    provider: str
    model: str


class UsageFilterOptionsResponse(BaseModel):
    projects: list[str]
    # The candidate projects whose titles can be read: project name -> title. Project names in the breakdown table and
    # items needing attention are also within the candidate range.
    project_titles: dict[str, str] = Field(default_factory=dict)
    providers: list[UsageProviderOption]
    models: list[UsageModelOption]


class UsageSummaryResponse(BaseModel):
    range: UsageRange | None
    primary_currency: str | None
    kpi: UsageStats
    daily: list[UsageDailyBucket]
    breakdown: UsageBreakdown
    attention: list[
        Annotated[UsageFailureRateAttention | UsageConsecutiveFailuresAttention, Field(discriminator="type")]
    ]
    filter_options: UsageFilterOptionsResponse


@router.get("/usage/summary", response_model=UsageSummaryResponse)
async def get_usage_summary(
    locale: Locale,
    tz: str = Query("UTC", description="IANA time zone name used to split days"),
    project_name: str | None = Query(None, description="Project name (empty string filters endpoint trial runs)"),
    provider: str | None = Query(None, description="Filter by provider"),
    model: str | None = Query(None, description="Filter by model"),
    media_type: CallType | None = Query(None, description="Media type (image/video/text/audio)"),
    since: datetime | None = Query(None, description="Start time (inclusive), ISO 8601; UTC if no time zone"),
    until: datetime | None = Query(None, description="End time (exclusive), ISO 8601; UTC if no time zone"),
    view: UsageView = Query("generation", description="View that supplies the filter options; totals span both"),
    task_id: str | None = Query(None, description="Generation task id; comma-separated for multiple"),
    batch_id: str | None = Query(None, description=_BATCH_DESCRIPTION),
    episode: int | None = Query(None, ge=1, description=_EPISODE_DESCRIPTION),
    client: str | None = Query(None, description=_CLIENT_DESCRIPTION),
) -> dict[str, object]:
    """一次返回总览所需的全部聚合；不传 since / until 即全部时间。

    合计、趋势与构成包含 Agent 记录（构成里 Agent 会话单独占一项），「需要关注」只统计生成调用。

    不收 ``status``：pending 不进聚合，其余三个终态一起构成 KPI 的口径，按状态再切会让
    调用次数与成功率互相矛盾。记录表的状态筛选带上来时在此被忽略。

    since / until 展开的日桶超过 ``MAX_DAILY_BUCKETS`` 返回 422：桶数由这两个时刻直接决定，
    不设上界会让一对离谱的时刻在服务端同步铺出几百万个桶。
    """
    # An unparseable time zone name gets 422 directly, without silently falling back to UTC: with the wrong day cut,
    # the whole trend chart would be misaligned.
    try:
        zone = await asyncio.to_thread(ZoneInfo, tz)
    except (KeyError, ValueError, OSError) as exc:
        raise UnprocessableError("usage_timezone_invalid") from exc
    since_utc = _utc_instant(since)
    until_utc = _utc_instant(until)
    filters = UsageFilters(
        project_name=project_name,
        providers=(provider,) if provider else (),
        models=(model,) if model else (),
        media_types=(media_type,) if media_type else (),
        since=since_utc,
        until=until_utc,
        task_ids=_multi(task_id),
        batch_id=batch_id or None,
        episode=episode,
        clients=_multi(client),
    )

    async with async_session_factory() as session:
        repo = UsageRepository(session)
        rows = await repo.fetch_summary_rows(filters=filters)
        options = await repo.fetch_usage_filter_options(agent=_view_filter(view), locale=locale)

    # The repository gives display names from the catalog in the default language; built-in providers with a
    # translation table are rewritten in the request language, and names users filled in for custom providers are kept
    # as is; same table as the /providers catalog.
    localized = UsageFilterOptions(
        projects=options.projects,
        providers=[
            (provider_id, translate_or(f"provider_name_{provider_id}", label, locale))
            for provider_id, label in options.providers
        ],
        models=options.models,
    )
    try:
        summary = build_summary(rows, tz=zone, since=since_utc, until=until_utc, filter_options=localized)
    except UsageWindowTooWideError as exc:
        raise UnprocessableError("usage_range_too_wide") from exc
    summary["attention"] = await asyncio.to_thread(_with_segment_refs, cast(list[dict[str, Any]], summary["attention"]))
    filter_options = cast(dict[str, Any], summary["filter_options"])
    filter_options["project_titles"] = await asyncio.to_thread(_project_titles, filter_options["projects"])
    return summary
