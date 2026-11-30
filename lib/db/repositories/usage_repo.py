"""Async repository for API call usage tracking."""

from __future__ import annotations

import base64
import binascii
import json
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import ColumnElement, and_, case, func, null, or_, select, update

from lib.agent.credential_tiers import AgentPricing
from lib.backends.providers import CALL_TYPE_TEXT, CallPurpose, CallStatus, CallType
from lib.billing.call_client import current_call_client
from lib.billing.call_failure import CallErrorCode
from lib.billing.catalog_pricing import (
    is_builtin_provider,
    price_agent_call,
    price_builtin_call,
    price_custom_call,
)
from lib.billing.metering import Priced, UnpricedReason, Usage
from lib.billing.multipliers import get_provider_multiplier
from lib.billing.usage_summary import UsageFilterOptions, UsageSummaryRow
from lib.custom_provider import is_custom_provider
from lib.db.base import DEFAULT_USER_ID, as_utc, utc_now
from lib.db.models.api_call import ApiCall
from lib.db.models.session import AgentSession
from lib.db.models.task import BatchTask, Task
from lib.db.repositories.base import BaseRepository, rowcount
from lib.db.repositories.custom_provider_repo import CustomProviderRepository
from lib.db.repositories.display_names import provider_display_names
from lib.episode.episode_paths import episode_script_filename
from lib.generation.task_terminal_events import TERMINAL_TASK_STATUSES
from lib.i18n import DEFAULT_LOCALE

logger = logging.getLogger(__name__)

# Reasonable upper limit of billed duration (24 hours), with a single definition of meaning: the repo write layer is the
# last line of defence for all backend billing; billed durations above the limit are treated as not provided and fall
# back to the requested duration, preventing huge values from overflowing the DB Integer column; the clamp on the parsing
# side (grok / dashscope extractor) references the same constant for consistency.
MAX_BILLED_DURATION_SECONDS = 86400
MAX_PROVIDER_RESPONSE_BYTES = 64 * 1024


def _persisted_size(value: object) -> int:
    """Number of bytes the value takes when written into the JSON column.

    What is measured must be the exact text SQLAlchemy writes out, so each default is matched here: the engine has no
    ``json_serializer`` configured and uses bare ``json.dumps``, where ``ensure_ascii=True`` escapes non-ASCII as
    ``\\uXXXX`` and separators include whitespace. Measuring any of these more compactly would let the real written size break the limit.
    """
    try:
        return len(json.dumps(value, default=str).encode("utf-8"))
    except (TypeError, ValueError, RecursionError):
        return len(str(value).encode("utf-8"))


def bound_provider_response(body: object) -> object:
    """Limit the last provider response to 64 KiB; when over, keep a diagnosable prefix plus a truncation marker."""
    if _persisted_size(body) <= MAX_PROVIDER_RESPONSE_BYTES:
        return body
    try:
        text = json.dumps(body, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError, RecursionError):
        text = str(body)
    # Halve repeatedly until the wrapped written size really fits the limit: the escape expansion rate varies with content
    # (2x for CJK, 3x for emoji), so a fixed reserve ratio cannot cover the worst case.
    prefix = text[: MAX_PROVIDER_RESPONSE_BYTES // 2]
    while prefix and _persisted_size({"truncated": True, "body": prefix}) > MAX_PROVIDER_RESPONSE_BYTES:
        prefix = prefix[: len(prefix) // 2]
    return {"truncated": True, "body": prefix}


# Sentinel key that billing with segment_id NULL (sheets, text calls and other non-shot dimensions) is grouped under when summing by segment.
# Consumers use this key to separate project-level from shot-level spend, so producer and consumer share the same
# constant. The leading NUL guarantees it never collides with a real segment_id, which comes from resource_id (shot/unit
# ID, asset name) and contains no control characters. A collision would count the spend of the same-named unit in the
# script both in the episode total and again as project-level spend.
PROJECT_LEVEL_SEGMENT_KEY = "\x00__project__"

_MEDIA_CALL_TYPES = ("image", "video", "audio")


def _cancelled_agent_turn() -> ColumnElement[bool]:
    return and_(ApiCall.status == CallStatus.CANCELLED, ApiCall.purpose == CallPurpose.ASSISTANT_SESSION)


@dataclass(frozen=True)
class SettlementInput:
    """Declared-value object for the repository write side: carries the raw billing dimensions the caller submits at snapshot time.

    These are the raw values "at declaration time": ``billed_duration_seconds`` may be invalid/over the limit, and an
    explicit ``cost_amount`` bypasses automatic calculation; ``_settle`` normalises them into effective values.

    ``usage`` is the metered-item usage and selection dimensions reported per the usage contract, one per provider
    request (requests discarded along the degradation chain were billed too and get one each): this call for built-in
    and custom providers is priced request by request from the matching entry's price list and summed; without it all
    metered items are empty and it is recorded as unpriced. Providers that are neither built-in nor custom are recorded
    as unpriced. Agent session turns do not go through here; see :meth:`UsageRepository.record_agent_turn`. The three
    cache token counts are sums over requests, written as is to the same-named columns. New billing fields extend only
    this object from now on, rather than scattering parameters across the repository write side.
    """

    cost_amount: float | None = None
    currency: str | None = None
    generate_audio: bool | None = None
    billed_duration_seconds: int | None = None
    usage_tokens: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    image_input_tokens: int | None = None
    image_output_tokens: int | None = None
    text_input_tokens: int | None = None
    text_output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_5m_tokens: int | None = None
    cache_write_1h_tokens: int | None = None
    usage: tuple[Usage, ...] = ()


@dataclass(frozen=True)
class AgentModelCall:
    """Usage of one model in one Agent session turn, written as one provider call record.

    ``requests`` are the per-request meterings of this turn, each landing in its context tier when priced; the four token
    fields are sums over requests; ``input_tokens`` is total input (incl. cache read and both cache write tiers).
    """

    model: str
    requests: tuple[Usage, ...]
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_5m_tokens: int
    cache_write_1h_tokens: int


@dataclass(frozen=True)
class _SettledCall:
    """``_settle`` output: effective settlement values shared by both snapshot paths, used directly by each UPDATE."""

    duration_ms: int
    effective_duration_seconds: int | None
    effective_generate_audio: bool | None
    input_tokens: int | None
    output_tokens: int | None
    cost_amount: float | None
    currency: str
    unpriced_reason: str | None = None


def _classify_asset_output_path(output_path: str | None) -> str:
    """Infer the asset type (characters/scenes/props/products/other) from api_call.output_path.

    Historical tasks from before the v0->v1 migration wrote ``clues/...`` paths; they are merged into props here, matching
    the migration's default clue->prop mapping, so old bills are not silently filed under other and lost.
    """
    if not output_path:
        return "other"
    normalized = output_path.replace("\\", "/").lower()
    for asset_type in ("characters", "scenes", "props", "products"):
        if f"/{asset_type}/" in normalized or normalized.startswith(f"{asset_type}/"):
            return asset_type
    if "/clues/" in normalized or normalized.startswith("clues/"):
        return "props"
    return "other"


@dataclass(frozen=True, slots=True)
class InterruptedCallSettlement:
    """A row flipped by startup cleanup: call id, owning project and the terminal state it was flipped to, for the upper layer to emit project events."""

    call_id: int
    project_name: str
    status: CallStatus


def _interrupted_target(task_id: str | None, task_statuses: dict[str, str]) -> tuple[CallStatus, str | None] | None:
    """Decide which terminal state a pending call row should flip to; returns ``None`` while its task is still alive (leave the row alone).

    - No ``task_id``: the call belongs to no task (endpoint test runs, text calls, etc.); after a process restart nothing
      running can settle it, so flip to failed and write ``interrupted``, which readers render as "interrupted".
    - ``task_id`` finds no task row: the task was cleaned up and nobody continues the call either; same as above.
    - Task in a terminal state: flip by the task's outcome (cancelled -> cancelled, succeeded / failed -> failed).
      Successful tasks flip to failed too: a call that did not finish settlement was never billed, and recording it as
      success would invent a charge.
    - Task not terminal (queued / running): still alive; its own settlement path will finish it.
    """
    if not task_id:
        return CallStatus.FAILED, CallErrorCode.INTERRUPTED
    status = task_statuses.get(task_id)
    if status is None:
        return CallStatus.FAILED, CallErrorCode.INTERRUPTED
    if status not in TERMINAL_TASK_STATUSES:
        return None
    if status == "cancelled":
        return CallStatus.CANCELLED, None
    return CallStatus.FAILED, None


class UsageRepository(BaseRepository):
    async def update_last_provider_response(self, call_id: int, body: object) -> None:
        await self.session.execute(
            update(ApiCall).where(ApiCall.id == call_id).values(last_provider_response=bound_provider_response(body))
        )
        await self.session.commit()

    async def start_call(
        self,
        *,
        project_name: str,
        call_type: CallType,
        model: str,
        prompt: str | None = None,
        resolution: str | None = None,
        duration_seconds: int | None = None,
        aspect_ratio: str | None = None,
        generate_audio: bool | None = None,
        provider: str,
        user_id: str = DEFAULT_USER_ID,
        segment_id: str | None = None,
        task_id: str | None = None,
        purpose: CallPurpose | None = None,
        session_id: str | None = None,
        inputs: object | None = None,
        client: str | None = None,
    ) -> int:
        """Write a pending row and return its id.

        ``prompt`` is stored in full (details must show the complete input); empty ``task_id`` means the call serves no
        generation task, in which case ``purpose`` explains the origin. ``client`` defaults to the source of the task
        the call serves, else to the client of the current scope (``lib/billing/call_client.py``).

        落一条 pending 行并返回它的 id。

        ``prompt`` 全文入库（详情要显示完整输入）；``task_id`` 空表示这次调用不服务任何生成
        任务，此时来源由 ``purpose`` 说明。
        """
        now = utc_now()
        if client is None and task_id:
            client = (
                await self.session.execute(select(Task.source).where(Task.task_id == task_id))
            ).scalar_one_or_none()
        if client is None:
            client = current_call_client()

        row = ApiCall(
            project_name=project_name,
            call_type=call_type,
            model=model,
            prompt=prompt,
            resolution=resolution,
            duration_seconds=duration_seconds,
            aspect_ratio=aspect_ratio,
            generate_audio=generate_audio,
            status=CallStatus.PENDING,
            started_at=now,
            provider=provider,
            user_id=user_id,
            segment_id=segment_id,
            task_id=task_id,
            purpose=purpose,
            session_id=session_id,
            inputs=inputs,
            client=client,
        )
        self.session.add(row)
        await self.session.commit()
        await self.session.refresh(row)
        return row.id

    async def _settle(
        self,
        *,
        row: ApiCall,
        finished_at: datetime,
        settlement: SettlementInput,
        auto_calc: bool,
        base_currency: str,
    ) -> _SettledCall:
        """Settlement function shared by both snapshot paths: input the ApiCall row and declared values, output effective billed
        duration, effective audio flag, duration_ms, cost and currency (including normalising the OpenAI image token aggregate columns).

        - duration_ms is written back as ``finished_at - started_at``; ``started_at`` read back across SQLite sessions is a
          naive datetime, so UTC tzinfo is added before subtracting to align with the aware ``finished_at``; calculation
          errors still fall back to 0 (last line of defence).
        - Billed duration/audio flag override: the backend's reported value overrides the requested value from start_call;
          non-positive billed durations or ones above ``MAX_BILLED_DURATION_SECONDS`` are treated as not provided and fall back to the requested duration.
        - Cost: an explicit ``cost_amount`` is taken as billing data reported directly by the provider and wins over
          automatic calculation; otherwise, when ``auto_calc`` is true, compute and freeze it: calls to built-in and custom
          providers are priced from the model catalogue price list with the two-level multipliers, and when no unit price is
          found the cost is ``None`` with an unpriced reason; other providers are recorded as unpriced (``no_entry``).
        - ``base_currency`` is passed by the caller to carry each path's own currency fallback (finish_call falls back to
          ``row.currency``, resume to ``settlement.currency``), keeping behaviour from diverging.

        The pending guard against double billing is carried explicitly by each public method's UPDATE WHERE clause, not here.
        """
        try:
            started_at = row.started_at
            if started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=UTC)
            settled_finished_at = finished_at if finished_at.tzinfo is not None else finished_at.replace(tzinfo=UTC)
            duration_ms = int((settled_finished_at - started_at).total_seconds() * 1000)
        except (ValueError, TypeError):
            duration_ms = 0

        effective_generate_audio = (
            settlement.generate_audio if settlement.generate_audio is not None else row.generate_audio
        )

        billed = settlement.billed_duration_seconds
        effective_duration_seconds = (
            billed if billed is not None and 0 < billed <= MAX_BILLED_DURATION_SECONDS else row.duration_seconds
        )

        # OpenAI image calls: "total" semantics of the input_tokens/output_tokens columns
        # = image_*_tokens + text_*_tokens (kept compatible for cross-call_type aggregate queries).
        # The resume path has no image tokens, has_image_tokens is always False -> declared values kept as is.
        input_tokens = settlement.input_tokens
        output_tokens = settlement.output_tokens
        has_image_tokens = any(
            t is not None
            for t in (
                settlement.image_input_tokens,
                settlement.image_output_tokens,
                settlement.text_input_tokens,
                settlement.text_output_tokens,
            )
        )
        if has_image_tokens:
            input_tokens = (settlement.image_input_tokens or 0) + (settlement.text_input_tokens or 0)
            output_tokens = (settlement.image_output_tokens or 0) + (settlement.text_output_tokens or 0)

        cost_amount: float | None = 0.0
        currency = base_currency
        unpriced_reason: str | None = None
        provider = row.provider or ""
        if settlement.cost_amount is not None:
            cost_amount = settlement.cost_amount
            currency = settlement.currency or base_currency
        elif auto_calc and is_builtin_provider(provider):
            # Calls without reported usage also go through the price list: all metered items empty, recorded as unpriced; no guessing from seconds or a default model.
            cost = price_builtin_call(
                provider=provider,
                model=row.model or "",
                media_type=row.call_type,
                requests=settlement.usage,
                provider_multiplier=await get_provider_multiplier(self.session, provider),
            )
            if isinstance(cost, Priced):
                cost_amount, currency = cost.amount, cost.currency
            else:
                cost_amount, unpriced_reason = None, str(cost.reason)
        elif auto_calc and is_custom_provider(provider):
            # Custom providers are priced from the matching entry's price list with the two-level multipliers; recorded as unpriced
            # when no entry matches (docs/adr/0106). Without reported usage all metered items are empty and it is likewise
            # unpriced; no hard-coded calculation by media type, no guessing of seconds.
            pricing = await CustomProviderRepository(self.session).resolve_pricing(provider, row.model or "")
            cost = price_custom_call(
                model=row.model or "",
                media_type=row.call_type,
                entry_binding=pricing.entry_binding,
                requests=settlement.usage,
                provider_multiplier=await get_provider_multiplier(self.session, provider),
                model_multiplier=pricing.multiplier,
            )
            if isinstance(cost, Priced):
                cost_amount, currency = cost.amount, cost.currency
            else:
                cost_amount, unpriced_reason = None, str(cost.reason)
        elif auto_calc:
            # The provider is neither in the registry nor a custom provider (e.g. legacy rows of a retired provider): no matching entry, recorded as unpriced.
            cost_amount, unpriced_reason = None, str(UnpricedReason.NO_ENTRY)

        return _SettledCall(
            duration_ms=duration_ms,
            effective_duration_seconds=effective_duration_seconds,
            effective_generate_audio=effective_generate_audio,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_amount=cost_amount,
            currency=currency,
            unpriced_reason=unpriced_reason,
        )

    async def find_pending_call_id_by_task_id(self, task_id: str) -> int | None:
        """Look up the id of the task's still unsettled call row; None if there is none.

        ``api_calls.task_id`` is the single source of truth for the task-call link. A task has at most one pending call
        (download retry and resume both reuse the same row in place); with concurrent submissions take the latest by id.
        """
        result = await self.session.execute(
            select(ApiCall.id)
            .where(ApiCall.task_id == task_id, ApiCall.status == CallStatus.PENDING)
            .order_by(ApiCall.id.desc())
            .limit(1)
        )
        return result.scalars().first()

    async def finalize_pending_by_call_id(
        self,
        *,
        call_id: int,
        settlement: SettlementInput,
        status: CallStatus = CallStatus.SUCCESS,
        error_message: str | None = None,
        error_code: str | None = None,
        error_params: dict[str, object] | None = None,
    ) -> int:
        """Resume path only: flip pending -> success/failed precisely by call_id.

        The repo WHERE clause includes ``status='pending'``, so rows already success are not touched (preventing a crash after
        generate already ran finish_call from making resume overwrite the success row in reverse); this guard protects the
        fact that the provider already charged, never triggering a second charge. Settlement logic (billed duration/audio
        override, automatic cost, duration_ms write-back) shares ``_settle`` with finish_call; only the currency fallback
        follows resume semantics and takes ``settlement.currency``. Returns the affected row count (0 = idempotent no-op; 1 = one row flipped normally).

        The failure triple follows ``finish_call`` (original text truncated to 500 characters) and is only written when the
        caller gives failure info: success / cancelled exits do not carry it, and those three columns stay as they are.
        """
        finished_at = utc_now()

        # Fetch the row unconditionally: used both for the auto-calc cost path and the duration_ms write-back
        # (even when the caller passes cost_amount explicitly, duration_ms still needs started_at).
        # The row.status='pending' guard is still provided for idempotency by the UPDATE WHERE clause below.
        select_result = await self.session.execute(select(ApiCall).where(ApiCall.id == call_id))
        row = select_result.scalar_one_or_none()
        if row is None:
            return 0

        settled = await self._settle(
            row=row,
            finished_at=finished_at,
            settlement=settlement,
            auto_calc=status == CallStatus.SUCCESS and row.status == CallStatus.PENDING,
            base_currency=settlement.currency or "USD",
        )

        values: dict[str, Any] = {
            "status": status,
            "finished_at": finished_at,
            "duration_ms": settled.duration_ms,
            "duration_seconds": settled.effective_duration_seconds,
            "cost_amount": settled.cost_amount,
            "currency": settled.currency,
            "unpriced_reason": settled.unpriced_reason,
            "usage_tokens": settlement.usage_tokens,
            "generate_audio": settled.effective_generate_audio,
        }
        if error_message is not None or error_code is not None:
            values["error_message"] = error_message[:500] if error_message else None
            values["error_code"] = error_code
            values["error_params"] = error_params

        result = await self.session.execute(
            update(ApiCall).where(ApiCall.id == call_id, ApiCall.status == CallStatus.PENDING).values(**values)
        )
        affected = rowcount(result)
        if affected > 0:
            await self.session.commit()
        return affected

    async def get_call_project_name(self, call_id: int) -> str:
        """Get the project name of the call; empty string if the row does not exist (the caller then emits no event)."""
        result = await self.session.execute(select(ApiCall.project_name).where(ApiCall.id == call_id))
        return result.scalar_one_or_none() or ""

    async def settle_interrupted_pending_calls(
        self, *, taskless_started_before: datetime | None
    ) -> list[InterruptedCallSettlement]:
        """Service startup cleanup: flip pending call rows without a live task to a terminal state (zero cost); returns the flipped rows.

        A process crash/restart leaves call rows that were "written as pending but not yet settled" pending forever: in the
        usage report they are neither success nor failure, just hanging. Clean up once at startup: routing rules in
        ``_interrupted_target``; rows with a live task are never touched (their settlement path still exists).

        Calls without a task identity (text calls, endpoint test runs) are settled by the process that started them; only
        those "started before this process started" can be judged abandoned: ``taskless_started_before`` gives that moment,
        and only taskless rows started before it are cleaned up; calls started after process start but before cleanup runs
        are still running and untouched. Passing ``None`` leaves taskless rows entirely alone (rescans while the process is alive).

        Zero cost is the rule here: the call did not finish settlement and has no trustworthy billing dimensions, so it is
        billed as 0 rather than inventing a charge for the user; likewise ``duration_ms`` is written NULL (wall-clock time is
        not call time, and long-stalled rows would exceed the integer width). Each row's UPDATE carries a ``status='pending'``
        guard, so when racing with a normal concurrent settlement only one side wins.
        """
        finished_at = utc_now()
        pending_rows = (
            (await self.session.execute(select(ApiCall).where(ApiCall.status == CallStatus.PENDING))).scalars().all()
        )
        if not pending_rows:
            return []

        task_ids = {row.task_id for row in pending_rows if row.task_id}
        task_statuses: dict[str, str] = {}
        if task_ids:
            rows = await self.session.execute(select(Task.task_id, Task.status).where(Task.task_id.in_(task_ids)))
            # Row tuples are not two-element sequences, dict() cannot consume them directly
            task_statuses = {task_id: status for task_id, status in rows.all()}  # noqa: C416 -- Row 元组不是二元序列，dict() 无法直接消费

        settled: list[InterruptedCallSettlement] = []
        for row in pending_rows:
            if not row.task_id and (
                taskless_started_before is None or as_utc(row.started_at) >= taskless_started_before
            ):
                continue
            target = _interrupted_target(row.task_id, task_statuses)
            if target is None:
                continue
            status, error_code = target
            settlement = SettlementInput(cost_amount=0.0)
            effective = await self._settle(
                row=row,
                finished_at=finished_at,
                settlement=settlement,
                auto_calc=False,
                base_currency=row.currency or "USD",
            )
            values: dict[str, Any] = {
                "status": status,
                "finished_at": finished_at,
                # Interrupted calls did not finish settlement; the wall-clock time "from start to this restart" is not call time, left empty like the zero cost.
                "duration_ms": None,
                "cost_amount": effective.cost_amount,
                "currency": effective.currency,
            }
            if error_code is not None:
                # A classified failure always has a params object (reader invariant: has code => params is an object); an interruption has no params to carry.
                values["error_code"] = error_code
                values["error_params"] = {}
            result = await self.session.execute(
                update(ApiCall).where(ApiCall.id == row.id, ApiCall.status == CallStatus.PENDING).values(**values)
            )
            if rowcount(result) > 0:
                settled.append(
                    InterruptedCallSettlement(call_id=row.id, project_name=row.project_name or "", status=status)
                )

        if settled:
            await self.session.commit()
        return settled

    async def record_agent_turn(
        self,
        *,
        project_name: str,
        session_id: str,
        prompt: str | None,
        user_id: str,
        provider: str,
        pricing: AgentPricing,
        status: CallStatus,
        calls: list[AgentModelCall],
    ) -> list[int]:
        """One turn of an Agent session: write one terminal row per model and return the row ids (docs/adr/0102).

        Rows of the same turn share ``session_id``, prompt and write time. Cost is the sum of the model's requests in this
        turn, priced by ``pricing`` (the Agent credential injected when the session connected, with its multiplier and entry
        bindings at that time), and is not zeroed by ``status``: completed requests in interrupted and failed turns also
        incurred cost. When no entry matches, tokens are still written and the cost is recorded as unpriced.
        """
        now = utc_now()
        rows: list[ApiCall] = []
        for call in calls:
            cost = price_agent_call(
                model=call.model,
                entry_binding=pricing.entry_binding_for(call.model),
                requests=call.requests,
                multiplier=pricing.multiplier,
            )
            if isinstance(cost, Priced):
                cost_amount, currency, unpriced_reason = cost.amount, cost.currency, None
            else:
                cost_amount, currency, unpriced_reason = null(), "USD", str(cost.reason)
                logger.warning(
                    "Agent model maps to no priceable entry, cost recorded as unpriced provider=%s model=%s reason=%s",
                    provider,
                    call.model,
                    cost.reason,
                )
            rows.append(
                ApiCall(
                    project_name=project_name,
                    call_type=CALL_TYPE_TEXT,
                    model=call.model,
                    prompt=prompt,
                    status=status,
                    started_at=now,
                    finished_at=now,
                    duration_ms=0,
                    provider=provider,
                    user_id=user_id,
                    purpose=CallPurpose.ASSISTANT_SESSION,
                    session_id=session_id,
                    cost_amount=cost_amount,
                    currency=currency,
                    unpriced_reason=unpriced_reason,
                    usage_tokens=call.input_tokens + call.output_tokens,
                    input_tokens=call.input_tokens,
                    output_tokens=call.output_tokens,
                    cache_read_tokens=call.cache_read_tokens,
                    cache_write_5m_tokens=call.cache_write_5m_tokens,
                    cache_write_1h_tokens=call.cache_write_1h_tokens,
                )
            )
        self.session.add_all(rows)
        await self.session.commit()
        return [row.id for row in rows]

    async def finish_call(
        self,
        call_id: int,
        *,
        status: CallStatus,
        settlement: SettlementInput,
        output_path: str | None = None,
        error_message: str | None = None,
        error_code: str | None = None,
        error_params: dict[str, object] | None = None,
    ) -> None:
        finished_at = utc_now()

        result = await self.session.execute(select(ApiCall).where(ApiCall.id == call_id))
        row = result.scalar_one_or_none()
        if not row:
            return

        settled = await self._settle(
            row=row,
            finished_at=finished_at,
            settlement=settlement,
            auto_calc=status == CallStatus.SUCCESS
            or (status == CallStatus.FAILED and row.call_type == "text" and bool(settlement.usage)),
            base_currency=row.currency or "USD",
        )

        error_truncated = error_message[:500] if error_message else None

        await self.session.execute(
            update(ApiCall)
            .where(ApiCall.id == call_id)
            .values(
                status=status,
                finished_at=finished_at,
                duration_ms=settled.duration_ms,
                duration_seconds=settled.effective_duration_seconds,
                generate_audio=settled.effective_generate_audio,
                cost_amount=settled.cost_amount,
                currency=settled.currency,
                unpriced_reason=settled.unpriced_reason,
                usage_tokens=settlement.usage_tokens,
                input_tokens=settled.input_tokens,
                output_tokens=settled.output_tokens,
                cache_read_tokens=settlement.cache_read_tokens,
                cache_write_5m_tokens=settlement.cache_write_5m_tokens,
                cache_write_1h_tokens=settlement.cache_write_1h_tokens,
                image_input_tokens=settlement.image_input_tokens,
                image_output_tokens=settlement.image_output_tokens,
                text_input_tokens=settlement.text_input_tokens,
                text_output_tokens=settlement.text_output_tokens,
                output_path=output_path,
                error_message=error_truncated,
                error_code=error_code,
                error_params=error_params,
            )
        )
        await self.session.commit()

    async def get_actual_costs_by_segment(
        self,
        project_name: str,
    ) -> dict[str, dict[str, dict[str, float]]]:
        """Sum actual costs by segment_id + call_type + currency.

        Returns:
            {segment_id: {call_type: {currency: total_amount}}}
            records with segment_id None go under the ``PROJECT_LEVEL_SEGMENT_KEY`` key.


        Returns:
            {segment_id: {call_type: {currency: total_amount}}}
        """
        stmt = (
            select(
                ApiCall.segment_id,
                ApiCall.call_type,
                ApiCall.currency,
                func.sum(ApiCall.cost_amount).label("total"),
            )
            .where(
                ApiCall.project_name == project_name,
                or_(ApiCall.status.in_((CallStatus.SUCCESS, CallStatus.FAILED)), _cancelled_agent_turn()),
                ApiCall.cost_amount > 0,
            )
            .group_by(ApiCall.segment_id, ApiCall.call_type, ApiCall.currency)
        )
        stmt = self._scope_query(stmt, ApiCall)
        rows = (await self.session.execute(stmt)).all()

        result: dict[str, dict[str, dict[str, float]]] = {}
        for seg_id, call_type, currency, total in rows:
            key = seg_id if seg_id is not None else PROJECT_LEVEL_SEGMENT_KEY
            result.setdefault(key, {}).setdefault(call_type, {})[currency] = round(total, 6)
        return result

    async def get_batch_cost(self, batch_id: str) -> dict[str, Any]:
        """Actual spend of a generation batch's member tasks, with the same rules as the usage summary.

        Returns ``{"calls", "cost", "unpriced_calls", "pending_calls"}``: ``cost`` sums terminal rows with
        ``cost_amount > 0`` per currency regardless of status (failed calls may be billed too); ``unpriced_calls``
        counts terminal rows with ``cost_amount`` NULL; ``pending_calls`` counts calls still in flight, which carry no
        cost yet. ``calls`` counts terminal rows.

        生成批次成员任务的实际花费，口径与使用汇总相同。

        返回 ``{"calls", "cost", "unpriced_calls", "pending_calls"}``：``cost`` 按币种合计 ``cost_amount > 0`` 的
        终态行，不看状态（失败的调用一样可能被计费）；``unpriced_calls`` 是 ``cost_amount`` 为 NULL 的终态行数；
        ``pending_calls`` 是仍在进行、尚无费用的调用数。``calls`` 是终态行数。
        """
        stmt = select(ApiCall.status, ApiCall.cost_amount, ApiCall.currency).where(
            *usage_filter_clauses(UsageFilters(batch_id=batch_id))
        )
        stmt = self._scope_query(stmt, ApiCall)
        calls = unpriced = pending = 0
        cost: dict[str, float] = {}
        for status, amount, currency in (await self.session.execute(stmt)).all():
            if status == CallStatus.PENDING:
                pending += 1
                continue
            calls += 1
            if amount is None:
                unpriced += 1
            elif amount > 0:
                key = currency or "USD"
                cost[key] = round(cost.get(key, 0.0) + amount, 6)
        return {"calls": calls, "cost": cost, "unpriced_calls": unpriced, "pending_calls": pending}

    async def list_successful_calls_for_output(self, project_name: str, output_path: str) -> list[dict[str, Any]]:
        """Successful generation calls that wrote this project file, oldest first (for the version history's model
        and cost: each generated version is the output of the call that finished just before it was recorded)."""
        stmt = (
            select(
                ApiCall.finished_at,
                ApiCall.provider,
                ApiCall.model,
                ApiCall.cost_amount,
                ApiCall.currency,
                ApiCall.call_type,
                ApiCall.duration_ms,
                ApiCall.id,
                ApiCall.task_id,
            )
            .where(
                ApiCall.project_name == project_name,
                ApiCall.output_path == output_path,
                ApiCall.status == CallStatus.SUCCESS,
                ApiCall.finished_at.is_not(None),
            )
            .order_by(ApiCall.finished_at)
        )
        stmt = self._scope_query(stmt, ApiCall)
        rows = (await self.session.execute(stmt)).all()
        return [
            {
                "finished_at": finished_at if finished_at.tzinfo else finished_at.replace(tzinfo=UTC),
                "provider": provider,
                "model": model,
                "cost_amount": cost_amount,
                "currency": currency,
                "call_type": call_type,
                # YouReel (owner 2026-11-21): how long the generation took, shown in the version history
                "duration_ms": duration_ms,
                # the exact link of versions that record their call (API G16)
                "id": call_id,
                "task_id": task_id,
            }
            for finished_at, provider, model, cost_amount, currency, call_type, duration_ms, call_id, task_id in rows
        ]

    async def get_unpriced_calls_by_model(self, project_name: str) -> list[tuple[str, str, str, int]]:
        """已结算但未定价（``cost_amount`` 为 NULL）的调用，按 (call_type, provider, model) 计数。

        0 是定价为零，不在其中；历史上记为 0 的调用不会被追认为未定价。
        """
        stmt = (
            select(ApiCall.call_type, ApiCall.provider, ApiCall.model, func.count().label("calls"))
            .where(
                ApiCall.project_name == project_name,
                or_(
                    ApiCall.status == CallStatus.SUCCESS,
                    and_(ApiCall.call_type == CALL_TYPE_TEXT, ApiCall.status == CallStatus.FAILED),
                    _cancelled_agent_turn(),
                ),
                ApiCall.cost_amount.is_(None),
            )
            .group_by(ApiCall.call_type, ApiCall.provider, ApiCall.model)
        )
        stmt = self._scope_query(stmt, ApiCall)
        rows = (await self.session.execute(stmt)).all()
        return [(call_type, provider, model, calls) for call_type, provider, model, calls in rows]

    async def has_media_calls(self, project_name: str) -> bool:
        """Whether this machine has successful media call records for this project.

        Text calls and failed or in-progress calls correspond to no existing artifact's cost and are not counted.
        """
        stmt = self._scope_query(
            select(ApiCall.id)
            .where(
                ApiCall.project_name == project_name,
                ApiCall.status == CallStatus.SUCCESS,
                ApiCall.call_type.in_(_MEDIA_CALL_TYPES),
            )
            .limit(1),
            ApiCall,
        )
        return (await self.session.execute(stmt)).first() is not None

    async def get_project_image_costs_by_asset_type(
        self,
        project_name: str,
    ) -> dict[str, dict[str, float]]:
        """Split project-level (segment_id is null) image costs by output_path prefix.

        Returns:
            {asset_type: {currency: total_amount}}, asset_type ∈ {characters, scenes, props, products, other}.


        Returns:
        """
        stmt = (
            select(
                ApiCall.output_path,
                ApiCall.currency,
                func.sum(ApiCall.cost_amount).label("total"),
            )
            .where(
                ApiCall.project_name == project_name,
                ApiCall.status == CallStatus.SUCCESS,
                ApiCall.cost_amount > 0,
                ApiCall.call_type == "image",
                ApiCall.segment_id.is_(None),
            )
            .group_by(ApiCall.output_path, ApiCall.currency)
        )
        stmt = self._scope_query(stmt, ApiCall)
        rows = (await self.session.execute(stmt)).all()

        result: dict[str, dict[str, float]] = {}
        for output_path, currency, total in rows:
            asset_type = _classify_asset_output_path(output_path)
            bucket = result.setdefault(asset_type, {})
            bucket[currency] = round(bucket.get(currency, 0) + total, 6)
        return result

    async def list_records(
        self,
        *,
        filters: UsageFilters | None = None,
        statuses: tuple[str, ...] = (),
        segment_ids: tuple[str, ...] = (),
        limit: int = 20,
        cursor: UsageCursor | None = None,
    ) -> dict[str, Any]:
        """Fetch a page of usage records ordered by ``started_at DESC, id DESC``.

        Returns ``{"items", "next_cursor", "total"}``: ``total`` is the filtered total and does not change with the cursor;
        ``next_cursor`` ``None`` means the last page. ``task_type`` comes from an outer join of ``tasks`` via ``task_id``,
        empty when the task row has been cleaned up.
        """
        clauses = _records_base_clauses(filters or UsageFilters(), statuses=statuses, segment_ids=segment_ids)

        count_stmt = self._scope_query(select(func.count()).select_from(ApiCall).where(*clauses), ApiCall)
        total = (await self.session.execute(count_stmt)).scalar() or 0

        page_clauses = [*clauses]
        if cursor is not None:
            page_clauses.append(
                or_(
                    ApiCall.started_at < cursor.started_at,
                    and_(ApiCall.started_at == cursor.started_at, ApiCall.id < cursor.id),
                )
            )
        # Fetch one extra row only to tell whether there is a next page, saving a second COUNT; it is not included in items.
        items_stmt = (
            select(ApiCall, Task.task_type)
            .outerjoin(Task, Task.task_id == ApiCall.task_id)
            .where(*page_clauses)
            .order_by(ApiCall.started_at.desc(), ApiCall.id.desc())
            .limit(limit + 1)
        )
        rows = (await self.session.execute(self._scope_query(items_stmt, ApiCall))).all()

        page = rows[:limit]
        next_cursor = UsageCursor(started_at=page[-1][0].started_at, id=page[-1][0].id) if len(rows) > limit else None
        return {
            "items": [_record_to_dict(row, task_type) for row, task_type in page],
            "next_cursor": next_cursor.encode() if next_cursor is not None else None,
            "total": total,
        }

    async def get_record(self, record_id: int) -> dict[str, Any] | None:
        """Details of a single usage record; ``None`` if it does not exist or is out of scope.

        The list's "pending rows with a task are hidden" rule does not apply: that rule only avoids showing the same thing in
        both the in-progress area and the record table; a row reached directly by id (``record=<id>`` deep link) should still be readable.
        """
        stmt = (
            select(ApiCall, Task.task_type)
            .outerjoin(Task, Task.task_id == ApiCall.task_id)
            .where(ApiCall.id == record_id)
        )
        row = (await self.session.execute(self._scope_query(stmt, ApiCall))).first()
        return _record_detail_to_dict(row[0], row[1]) if row is not None else None

    async def provider_display_names(self, provider_ids: set[str], *, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
        """Provider id -> display name from the catalogue; unknown ones fall back to the id itself, unknown Agent providers get a generic name."""
        return await provider_display_names(self.session, provider_ids, locale=locale)

    async def fetch_summary_rows(self, *, filters: UsageFilters | None = None) -> list[UsageSummaryRow]:
        """Aggregatable call rows in the period (light projection); pending rows take part in no summary."""
        stmt = select(
            ApiCall.id,
            ApiCall.project_name,
            ApiCall.call_type,
            ApiCall.provider,
            ApiCall.model,
            ApiCall.status,
            ApiCall.started_at,
            ApiCall.cost_amount,
            ApiCall.currency,
            ApiCall.segment_id,
            ApiCall.error_code,
            ApiCall.purpose,
        ).where(ApiCall.status != CallStatus.PENDING, *usage_filter_clauses(filters or UsageFilters()))
        stmt = self._scope_query(stmt, ApiCall)

        return [
            UsageSummaryRow(
                id=row.id,
                project_name=row.project_name,
                media_type=row.call_type,
                provider=row.provider,
                model=row.model,
                status=row.status,
                started_at=row.started_at,
                cost_amount=row.cost_amount,
                currency=row.currency or "USD",
                segment_id=row.segment_id,
                error_code=row.error_code,
                agent=row.purpose == CallPurpose.ASSISTANT_SESSION,
            )
            for row in (await self.session.execute(stmt)).all()
        ]

    async def fetch_usage_filter_options(
        self, *, agent: bool | None = None, locale: str = DEFAULT_LOCALE
    ) -> UsageFilterOptions:
        """Filter options: distinct values over all time, unaffected by the current filters, so dropdown options do not disappear after filtering.

        ``agent`` selects the view: ``False`` lists only projects, providers and models of generation calls, ``True`` only those of Agent sessions, ``None`` does not split by view.
        """
        view = _view_clauses(agent)
        projects_stmt = self._scope_query(select(ApiCall.project_name).where(*view).distinct(), ApiCall)
        models_stmt = self._scope_query(select(ApiCall.provider, ApiCall.model).where(*view).distinct(), ApiCall)

        projects = sorted({row[0] for row in (await self.session.execute(projects_stmt)).all()})
        models = sorted({(row.provider, row.model) for row in (await self.session.execute(models_stmt)).all()})
        provider_ids = {provider for provider, _ in models}
        labels = await self.provider_display_names(provider_ids, locale=locale)

        return UsageFilterOptions(
            projects=projects,
            providers=[(provider, labels[provider]) for provider in sorted(provider_ids)],
            models=models,
        )

    async def list_agent_sessions(
        self,
        *,
        filters: UsageFilters | None = None,
        limit: int = 20,
        cursor: UsageSessionCursor | None = None,
    ) -> dict[str, Any]:
        """Fetch a page of Agent sessions ordered by latest turn time descending; one row per session.

        ``filters`` work as in the record list: filter records first, then aggregate by session (a session only contains
        records within the filter). Records with empty ``session_id`` form no session and do not appear here. Returns ``{"items", "next_cursor", "total"}``.
        """
        clauses = [
            *usage_filter_clauses(replace(filters or UsageFilters(), agent=True)),
            ApiCall.session_id.is_not(None),
            ApiCall.status != CallStatus.PENDING,
        ]
        last_started = func.max(ApiCall.started_at)
        grouped = select(ApiCall.session_id.label("session_id"), last_started.label("last_started_at")).where(*clauses)
        grouped = self._scope_query(grouped, ApiCall).group_by(ApiCall.session_id)

        count_stmt = select(func.count()).select_from(grouped.subquery())
        total = (await self.session.execute(count_stmt)).scalar() or 0

        page_stmt = grouped
        if cursor is not None:
            page_stmt = page_stmt.having(
                or_(
                    last_started < cursor.last_started_at,
                    and_(last_started == cursor.last_started_at, ApiCall.session_id < cursor.session_id),
                )
            )
        page_stmt = page_stmt.order_by(last_started.desc(), ApiCall.session_id.desc()).limit(limit + 1)
        heads = (await self.session.execute(page_stmt)).all()
        page = heads[:limit]
        if not page:
            return {"items": [], "next_cursor": None, "total": total}
        next_cursor = (
            UsageSessionCursor(last_started_at=page[-1].last_started_at, session_id=page[-1].session_id)
            if len(heads) > limit
            else None
        )

        session_ids = [row.session_id for row in page]
        in_page = [*clauses, ApiCall.session_id.in_(session_ids)]
        unpriced = ApiCall.cost_amount.is_(None)
        totals_stmt = (
            select(
                ApiCall.session_id,
                func.min(ApiCall.project_name).label("project_name"),
                func.count().label("calls"),
                func.coalesce(func.sum(ApiCall.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(ApiCall.output_tokens), 0).label("output_tokens"),
                func.min(ApiCall.started_at).label("first_started_at"),
                func.sum(case((unpriced, 1), else_=0)).label("unpriced_calls"),
            )
            .where(*in_page)
            .group_by(ApiCall.session_id)
        )
        totals = {row.session_id: row for row in (await self.session.execute(self._scope_query(totals_stmt, ApiCall)))}

        # Costs are summed per currency: price lists of different models may use different currencies; unpriced (NULL) records are not counted.
        costs_stmt = (
            select(ApiCall.session_id, ApiCall.currency, func.sum(ApiCall.cost_amount))
            .where(*in_page, ApiCall.cost_amount.is_not(None))
            .group_by(ApiCall.session_id, ApiCall.currency)
        )
        costs: dict[str, dict[str, float]] = {}
        for session_id, currency, amount in (await self.session.execute(self._scope_query(costs_stmt, ApiCall))).all():
            costs.setdefault(session_id, {})[currency or "USD"] = float(amount or 0.0)

        models_stmt = (
            select(ApiCall.session_id, ApiCall.model, func.min(ApiCall.started_at).label("first_seen"))
            .where(*in_page)
            .group_by(ApiCall.session_id, ApiCall.model)
            .order_by("first_seen", ApiCall.model)
        )
        models: dict[str, list[str]] = {}
        for session_id, model, _first_seen in (
            await self.session.execute(self._scope_query(models_stmt, ApiCall))
        ).all():
            models.setdefault(session_id, []).append(model)

        titles = await self._session_titles(session_ids)
        items = []
        for head in page:
            row = totals[head.session_id]
            items.append(
                {
                    "session_id": head.session_id,
                    # When session metadata was deleted the title is None, and the UI shows "deleted session".
                    "title": titles.get(head.session_id),
                    "session_deleted": head.session_id not in titles,
                    "project_name": row.project_name,
                    "models": models.get(head.session_id, []),
                    "calls": row.calls,
                    "input_tokens": int(row.input_tokens),
                    "output_tokens": int(row.output_tokens),
                    "cost": costs.get(head.session_id, {}),
                    "unpriced_calls": int(row.unpriced_calls),
                    "first_started_at": _record_iso(row.first_started_at),
                    "last_started_at": _record_iso(head.last_started_at),
                }
            )
        return {
            "items": items,
            "next_cursor": next_cursor.encode() if next_cursor is not None else None,
            "total": total,
        }

    async def _session_titles(self, session_ids: list[str]) -> dict[str, str]:
        """``api_calls.session_id`` (SDK session id) -> session title; sessions whose metadata was deleted are absent."""
        stmt = select(AgentSession.sdk_session_id, AgentSession.title).where(
            AgentSession.sdk_session_id.in_(session_ids)
        )
        rows = (await self.session.execute(self._scope_query(stmt, AgentSession))).all()
        return {sdk_session_id: title or "" for sdk_session_id, title in rows}

    async def list_agent_session_records(self, session_id: str) -> list[dict[str, Any]]:
        """All records of one Agent session in chronological order; records of the same turn share a write time and naturally sit together."""
        stmt = (
            select(ApiCall)
            .where(*usage_filter_clauses(UsageFilters(agent=True)), ApiCall.session_id == session_id)
            .order_by(ApiCall.started_at, ApiCall.id)
        )
        rows = (await self.session.execute(self._scope_query(stmt, ApiCall))).scalars().all()
        return [_session_record_to_dict(row) for row in rows]


class UsageCursorError(ValueError):
    """The cursor string cannot be decoded: not valid base64, or the payload is not ``(started_at, id)``."""


@dataclass(frozen=True)
class UsageFilters:
    """Filter dimensions of usage records, the same for ``/usage/records`` and ``/usage/summary``.

    ``providers`` / ``models`` / ``media_types`` are multi-select; an empty tuple means that dimension is not filtered.
    ``since`` / ``until`` are the half-open interval ``[since, until)`` on ``started_at``.
    """

    project_name: str | None = None
    providers: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
    media_types: tuple[str, ...] = ()
    since: datetime | None = None
    until: datetime | None = None
    # View: ``False`` only generation calls, ``True`` only Agent session records (source assistant_session),
    # ``None`` no split. Summaries default to no split; totals include Agent.
    agent: bool | None = None
    # Generation tasks the calls served (multi-select). / 调用所服务的生成任务（多选）。
    task_ids: tuple[str, ...] = ()
    # Calls that served a member task of this generation batch (``batch_tasks``; a deduplicated member counts for every
    # batch that adopted it).
    batch_id: str | None = None
    # Calls that served a task on this episode's script (``tasks.script_file`` = ``episode_N.json``). Calls without a
    # task or whose task has no script (asset sheets, text calls) never match.
    episode: int | None = None
    # Client labels (multi-select, ``api_calls.client``). / 客户端标签（多选，``api_calls.client``）。
    clients: tuple[str, ...] = ()
    # Incremental sync (API G24): calls that started or finished at or after this moment (inclusive; a call changes
    # when it starts and when it settles).
    updated_since: datetime | None = None


def _view_clauses(agent: bool | None) -> list[ColumnElement[bool]]:
    """Filter records by view. Records with an empty source are not Agent records."""
    if agent is None:
        return []
    if agent:
        return [ApiCall.purpose == CallPurpose.ASSISTANT_SESSION]
    return [or_(ApiCall.purpose.is_(None), ApiCall.purpose != CallPurpose.ASSISTANT_SESSION)]


def usage_filter_clauses(filters: UsageFilters) -> list[ColumnElement[bool]]:
    """Expand ``UsageFilters`` into WHERE clauses.

    ``project_name`` uses ``is not None`` rather than truthiness: endpoint test run records are stored with ``""``, and
    ``project_name=""`` must be able to select them; only ``None`` means this dimension is not filtered.
    """
    clauses: list[ColumnElement[bool]] = []
    if filters.project_name is not None:
        clauses.append(ApiCall.project_name == filters.project_name)
    if filters.providers:
        clauses.append(ApiCall.provider.in_(filters.providers))
    if filters.models:
        clauses.append(ApiCall.model.in_(filters.models))
    if filters.media_types:
        clauses.append(ApiCall.call_type.in_(filters.media_types))
    if filters.since is not None:
        clauses.append(ApiCall.started_at >= as_utc(filters.since))
    if filters.until is not None:
        clauses.append(ApiCall.started_at < as_utc(filters.until))
    clauses.extend(_view_clauses(filters.agent))
    if filters.task_ids:
        clauses.append(ApiCall.task_id.in_(filters.task_ids))
    if filters.batch_id is not None:
        clauses.append(ApiCall.task_id.in_(select(BatchTask.task_id).where(BatchTask.batch_id == filters.batch_id)))
    if filters.episode is not None:
        clauses.append(
            ApiCall.task_id.in_(
                select(Task.task_id).where(Task.script_file == episode_script_filename(filters.episode))
            )
        )
    if filters.clients:
        clauses.append(ApiCall.client.in_(filters.clients))
    if filters.updated_since is not None:
        since = as_utc(filters.updated_since)
        # Two indexed range scans (idx_api_calls_finished_at, idx_api_calls_started_at). / 两条走索引的区间扫描。
        clauses.append(or_(ApiCall.finished_at >= since, ApiCall.started_at >= since))
    return clauses


def _records_base_clauses(
    filters: UsageFilters,
    *,
    statuses: tuple[str, ...],
    segment_ids: tuple[str, ...],
) -> list[ColumnElement[bool]]:
    """Full WHERE of the record list: shared dimensions + status/shot multi-select + "pending rows with a task are hidden".

    Rows with ``status=pending`` and non-empty ``task_id`` are represented by the generation task they serve (the
    in-progress area reads the task store); showing them again in the list would duplicate. Taskless pending calls have no other representative and must stay.
    """
    clauses = usage_filter_clauses(filters)
    if statuses:
        clauses.append(ApiCall.status.in_(statuses))
    if segment_ids:
        clauses.append(ApiCall.segment_id.in_(segment_ids))
    clauses.append(or_(ApiCall.status != CallStatus.PENDING, ApiCall.task_id.is_(None)))
    return clauses


@dataclass(frozen=True)
class UsageCursor:
    """Keyset pagination position: ``(started_at, id)`` of the previous page's last row.

    Opaque to the client, which may only send it back as is, hence base64-encoded.
    """

    started_at: datetime
    id: int

    def encode(self) -> str:
        payload = json.dumps({"started_at": as_utc(self.started_at).isoformat(), "id": self.id})
        return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")

    @classmethod
    def decode(cls, raw: str) -> UsageCursor:
        try:
            payload = json.loads(base64.b64decode(raw.encode("ascii"), altchars=b"-_", validate=True))
            started_at = payload["started_at"]
            cursor_id = payload["id"]
            if not isinstance(started_at, str) or type(cursor_id) is not int or not 1 <= cursor_id <= 2**31 - 1:
                raise ValueError("Cursor field has an invalid type or range")
            return cls(started_at=as_utc(datetime.fromisoformat(started_at)), id=cursor_id)
        except (binascii.Error, LookupError, OverflowError, TypeError, UnicodeError, ValueError) as exc:
            # OverflowError: the moment has an extreme offset and converting to UTC crosses the datetime bounds; treated like a parse failure.
            raise UsageCursorError(f"Undecodable cursor: {raw!r}") from exc


@dataclass(frozen=True)
class UsageSessionCursor:
    """Keyset pagination position of the session list: ``(latest turn time, session_id)`` of the previous page's last session."""

    last_started_at: datetime
    session_id: str

    def encode(self) -> str:
        payload = json.dumps(
            {"last_started_at": as_utc(self.last_started_at).isoformat(), "session_id": self.session_id}
        )
        return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")

    @classmethod
    def decode(cls, raw: str) -> UsageSessionCursor:
        try:
            payload = json.loads(base64.b64decode(raw.encode("ascii"), altchars=b"-_", validate=True))
            last_started_at = payload["last_started_at"]
            session_id = payload["session_id"]
            if not isinstance(last_started_at, str) or not isinstance(session_id, str) or not session_id:
                raise ValueError("Cursor field has an invalid type or range")
            return cls(last_started_at=as_utc(datetime.fromisoformat(last_started_at)), session_id=session_id)
        except (binascii.Error, LookupError, OverflowError, TypeError, UnicodeError, ValueError) as exc:
            raise UsageCursorError(f"Undecodable cursor: {raw!r}") from exc


def _record_iso(value: datetime | None) -> str | None:
    """Moments in records are always output as UTC ISO strings.

    Plain ``isoformat`` will not do: SQLite's ``DateTime(timezone=True)`` comes back naive, and a string without an offset
    would be read by the frontend in the browser's local timezone; the same row would also mean different things on SQLite and PostgreSQL.
    """
    return as_utc(value).isoformat() if value is not None else None


def _record_to_dict(row: ApiCall, task_type: str | None) -> dict[str, Any]:
    """List projection of one call. ``user_id`` does not appear in the response."""
    return {
        "id": row.id,
        "project_name": row.project_name,
        "purpose": row.purpose,
        "task_id": row.task_id,
        "task_type": task_type,
        "media_type": row.call_type,
        "provider": row.provider,
        "model": row.model,
        "status": row.status,
        "error_code": row.error_code,
        "error_params": row.error_params,
        "error_message": row.error_message,
        "segment_id": row.segment_id,
        "output_path": row.output_path,
        "started_at": _record_iso(row.started_at),
        "finished_at": _record_iso(row.finished_at),
        "duration_ms": row.duration_ms,
        "cost_amount": row.cost_amount,
        "unpriced_reason": row.unpriced_reason,
        "currency": row.currency,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "cache_read_tokens": row.cache_read_tokens,
        "cache_write_5m_tokens": row.cache_write_5m_tokens,
        "cache_write_1h_tokens": row.cache_write_1h_tokens,
        "usage_tokens": row.usage_tokens,
        "image_input_tokens": row.image_input_tokens,
        "image_output_tokens": row.image_output_tokens,
        "text_input_tokens": row.text_input_tokens,
        "text_output_tokens": row.text_output_tokens,
        "resolution": row.resolution,
        "duration_seconds": row.duration_seconds,
        "aspect_ratio": row.aspect_ratio,
        "session_id": row.session_id,
        "client": row.client,
    }


def _record_detail_to_dict(row: ApiCall, task_type: str | None) -> dict[str, Any]:
    """Details carry three heavy payloads more than the list: the full prompt, the inputs and the last provider response."""
    return {
        **_record_to_dict(row, task_type),
        "prompt": row.prompt,
        "inputs": row.inputs,
        "last_provider_response": row.last_provider_response,
    }


# Truncation length of the "message" column in session details: records of the same turn share one prompt, so putting the full text in every row is pointless.
SESSION_PROMPT_PREVIEW_CHARS = 300


def _session_record_to_dict(row: ApiCall) -> dict[str, Any]:
    """Projection of one record in session details: time, the turn's user message, model, token counts and cost."""
    prompt = row.prompt
    if prompt is not None and len(prompt) > SESSION_PROMPT_PREVIEW_CHARS:
        prompt = prompt[:SESSION_PROMPT_PREVIEW_CHARS] + "…"
    return {
        "id": row.id,
        "started_at": _record_iso(row.started_at),
        "status": row.status,
        "prompt": prompt,
        "provider": row.provider,
        "model": row.model,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "cache_read_tokens": row.cache_read_tokens,
        "cache_write_5m_tokens": row.cache_write_5m_tokens,
        "cache_write_1h_tokens": row.cache_write_1h_tokens,
        "cost_amount": row.cost_amount,
        "unpriced_reason": row.unpriced_reason,
        "currency": row.currency,
    }
