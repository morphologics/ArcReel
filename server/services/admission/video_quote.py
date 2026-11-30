"""Video generation precheck: fold the whole-batch admission verdict of one request into a per-unit quote, without
creating tasks.

The quote and the actual submission read the same admission: for reference-to-video the requested duration option
and cost come from the admission ticket itself; for storyboard mode the quote uses the same video request facts
admission used, priced at the script's planned duration. After the precheck the user confirms the duration options,
and the actual submission carries the ``confirmed_request_durations`` the quote gave, so admission will not ask to
confirm the same option again; if the projection changed between the two calls (model switched, planned duration
edited), admission asks for confirmation again as usual.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from lib.db import async_session_factory
from lib.generation.batch_admission import (
    DURATION_CONFIRMATION_CODE,
    REFERENCE_OVERFLOW_CODE,
    BatchAdmission,
    UnitAdmissionTicket,
)
from lib.generation.generation_result import GenerationProblem
from lib.generation.video_request_facts import (
    VideoRequestCostFacts,
    VideoRequestFacts,
    VideoRequestFactsFailure,
    end_frame_duration_failure,
)
from server.services.admission.cost_estimation import quote_video_request


class VideoQuoteOutcome(StrEnum):
    """What will happen to this unit on actual submission."""

    #: Will be enqueued for generation (units whose duration option changes, after the confirmed option is carried
    #: along).
    GENERATE = "generate"
    REUSE = "reuse"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class VideoUnitQuote:
    """Precheck verdict for one video unit."""

    unit_id: str
    outcome: VideoQuoteOutcome
    script_duration_seconds: int | None = None
    request_duration_seconds: int | None = None
    cost: Mapping[str, object] | None = None
    problems: tuple[GenerationProblem, ...] = ()

    @property
    def priced_cost(self) -> tuple[float, str] | None:
        """``(amount, currency)`` in the quote; ``None`` when no price can be given (no quote, or an unpriced quote
        with amount ``None``).
        """

        amount = self.cost.get("amount") if self.cost is not None else None
        currency = self.cost.get("currency") if self.cost is not None else None
        if not isinstance(amount, (int, float)) or isinstance(amount, bool) or not isinstance(currency, str):
            return None
        return float(amount), currency

    @property
    def unpriced(self) -> bool:
        """Will be enqueued but cannot be priced: the Agent must truthfully tell the user that this unit's cost is
        unknown and must not treat it as 0.
        """

        return self.outcome is VideoQuoteOutcome.GENERATE and self.priced_cost is None

    @property
    def tier_changed(self) -> bool:
        """The requested duration option differs from the script's planned duration: the result will be longer or
        shorter than planned, and the cost is computed from the requested option.
        """

        return (
            self.script_duration_seconds is not None
            and self.request_duration_seconds is not None
            and self.request_duration_seconds != self.script_duration_seconds
        )

    def to_payload(self) -> dict[str, object]:
        return {
            "unit_id": self.unit_id,
            "outcome": self.outcome.value,
            "script_duration_seconds": self.script_duration_seconds,
            "request_duration_seconds": self.request_duration_seconds,
            "tier_changed": self.tier_changed,
            "unpriced": self.unpriced,
            "estimated_cost": dict(self.cost) if self.cost is not None else None,
            "problems": [problem.model_dump(mode="json") for problem in self.problems],
        }


@dataclass(frozen=True, slots=True)
class VideoQuoteSheet:
    """Quote of one ``generate_videos`` precheck."""

    units: tuple[VideoUnitQuote, ...] = field(default_factory=tuple)

    @property
    def submittable(self) -> bool:
        """The whole batch can be enqueued when submitted with the confirmed duration options."""

        blocked = [unit for unit in self.units if unit.outcome is VideoQuoteOutcome.BLOCKED]
        return not blocked or (
            any(unit.outcome is VideoQuoteOutcome.GENERATE for unit in self.units)
            and all(all(problem.code == REFERENCE_OVERFLOW_CODE for problem in unit.problems) for unit in blocked)
        )

    @property
    def confirmed_request_durations(self) -> dict[str, int]:
        """Duration confirmations carried as is on actual submission: only units whose option changes and that will be
        enqueued.
        """

        return {
            unit.unit_id: unit.request_duration_seconds
            for unit in self.units
            if unit.outcome is VideoQuoteOutcome.GENERATE and unit.tier_changed and unit.request_duration_seconds
        }

    @property
    def unpriced_count(self) -> int:
        """Number of units that will be enqueued but cannot be priced."""

        return sum(1 for unit in self.units if unit.unpriced)

    @property
    def estimated_total(self) -> dict[str, float] | None:
        """Total cost of the priced part of the units to be enqueued, separated by currency.

        When some units cannot be priced, the total only includes the priced part, and the number of unpriced units
        is in :attr:`unpriced_count`; when no unit is priced at all it is ``None`` (no total can be given), not to
        be confused with the empty total of "no units to charge".
        """

        total: dict[str, float] = {}
        for unit in self.units:
            if unit.outcome is not VideoQuoteOutcome.GENERATE or unit.priced_cost is None:
                continue
            amount, currency = unit.priced_cost
            total[currency] = round(total.get(currency, 0.0) + amount, 6)
        if not total and self.unpriced_count:
            return None
        return total

    def to_payload(self) -> dict[str, object]:
        return {
            "submittable": self.submittable,
            "units": [unit.to_payload() for unit in self.units],
            "estimated_total": self.estimated_total,
            "unpriced_count": self.unpriced_count,
            "confirmed_request_durations": self.confirmed_request_durations,
        }

    def summary(self, log: Sequence[str] = ()) -> str:
        lines = [*log, "Pre-check complete, no tasks were queued.", *(f"- {unit.unit_id}: {_unit_line(unit)}" for unit in self.units)]
        total = self.estimated_total
        unpriced = self.unpriced_count
        if total is None:
            lines.append(f"Estimated total: {unpriced} units are unpriced, so no total can be given; tell the user honestly that the cost is unknown.")
        else:
            if total:
                amounts = ", ".join(f"{amount:g} {currency}" for currency, amount in total.items())
                lines.append(f"Estimated total: {amounts}" + (" (priced units only)" if unpriced else ""))
            if unpriced:
                lines.append(f"{unpriced} more units are unpriced; the total above does not include their cost, tell the user honestly.")
        if not self.submittable:
            lines.append("Some units are blocked: fix them according to each unit's problems, then pre-check or submit again.")
        elif self.confirmed_request_durations:
            lines.append(
                "After the user confirms the units whose duration option changed, submit with confirmed_request_durations="
                f"{json.dumps(self.confirmed_request_durations, ensure_ascii=False)} and the duration options will not need confirming again."
            )
        return "\n".join(lines)


def _unit_line(unit: VideoUnitQuote) -> str:
    if unit.outcome is VideoQuoteOutcome.REUSE:
        return "a usable video already exists, reused, no charge"
    if unit.outcome is VideoQuoteOutcome.BLOCKED:
        return "blocked: " + "; ".join(f"{problem.code} ({problem.detail})" for problem in unit.problems)
    request = f"{unit.request_duration_seconds}s" if unit.request_duration_seconds is not None else "option pending"
    script = f"{unit.script_duration_seconds}s" if unit.script_duration_seconds is not None else "not written"
    tier = f"requested {request} (scripted {script}, duration option changed)" if unit.tier_changed else f"requested {request}"
    cost = unit.cost
    if cost is None:
        price = "unpriced (no quote available for this request)"
    elif cost.get("amount") is None:
        price = f"unpriced (reason: {cost.get('unpriced_reason')})"
    else:
        price = f"estimated {cost.get('amount')} {cost.get('currency')}"
    return f"{tier}, {price}"


def _own_problems(ticket: UnitAdmissionTicket) -> tuple[GenerationProblem, ...]:
    """Gaps other than the duration confirmation: confirming the duration option is exactly what the quote hands to the
    user, so it does not count as blocked.
    """

    return tuple(problem for problem in ticket.problems if problem.code != DURATION_CONFIRMATION_CODE)


def _positive_seconds(value: object) -> int | None:
    """Seconds from the script or projection: positive integers are taken as is; anything else (missing, dirty values,
    booleans) counts as unpriceable.
    """

    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else None


def _script_duration(ticket: UnitAdmissionTicket) -> int | None:
    return _positive_seconds((ticket.projection or {}).get("planned_duration"))


def quote_sheet(
    admission: BatchAdmission | None,
    *,
    reused_ids: Sequence[str] = (),
    storyboard_durations: Mapping[str, object] | None = None,
    storyboard_costs: Mapping[str, Mapping[str, object] | None] | None = None,
) -> VideoQuoteSheet:
    """Fold the whole-batch admission into a quote.

    The admission ticket of reference-to-video carries its own projection (planned duration, requested option and
    cost); storyboard-mode tickets do not: the requested option is the script's planned duration, and the cost is
    computed beforehand by :func:`quote_storyboard_video_units` and passed in.
    """

    units: list[VideoUnitQuote] = [VideoUnitQuote(unit_id, VideoQuoteOutcome.REUSE) for unit_id in reused_ids]
    for ticket in admission.tickets if admission is not None else ():
        problems = _own_problems(ticket)
        if storyboard_durations is not None and ticket.unit_id in storyboard_durations:
            script_duration = _positive_seconds(storyboard_durations[ticket.unit_id])
            request_duration = script_duration
            cost = (storyboard_costs or {}).get(ticket.unit_id)
        else:
            script_duration = _script_duration(ticket)
            request_duration = ticket.request_duration_seconds
            cost = ticket.request_cost
        units.append(
            VideoUnitQuote(
                unit_id=ticket.unit_id,
                outcome=VideoQuoteOutcome.BLOCKED if problems else VideoQuoteOutcome.GENERATE,
                script_duration_seconds=script_duration,
                request_duration_seconds=request_duration,
                cost=cost,
                problems=problems,
            )
        )
    return VideoQuoteSheet(units=tuple(units))


async def quote_storyboard_video_units(
    facts_by_unit: Mapping[str, VideoRequestFacts | VideoRequestFactsFailure | None],
    durations: Mapping[str, object],
    *,
    aspect_ratio: str,
) -> dict[str, dict[str, object] | None]:
    """Per-unit quote for storyboard mode: by the script's planned duration, using the same video request facts as
    admission.

    ``aspect_ratio`` is the aspect ratio the video request is sent with. When the facts do not hold or the unit has
    no planned duration, no price can be given and ``None`` is recorded; units the price table cannot compute get a
    quote amount of ``None`` with an unpriced reason.
    """

    costs: dict[str, dict[str, object] | None] = {}
    for unit_id, value in durations.items():
        facts = facts_by_unit[unit_id]
        duration = _positive_seconds(value)
        if not isinstance(facts, VideoRequestFacts) or duration is None or end_frame_duration_failure(facts, duration):
            costs[unit_id] = None
            continue
        quote = await quote_video_request(
            VideoRequestCostFacts(facts, duration, aspect_ratio=aspect_ratio, has_first_frame=True),
            async_session_factory,
        )
        costs[unit_id] = quote.to_payload() if quote is not None else None
    return costs


__all__ = [
    "VideoQuoteOutcome",
    "VideoQuoteSheet",
    "VideoUnitQuote",
    "quote_sheet",
    "quote_storyboard_video_units",
]
