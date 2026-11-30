"""Usage metering for Agent sessions: take usage per request, and fill in calls not visible in the stream by diffing
``model_usage`` per turn (docs/adr/0102).

- In-stream requests: usage comes from ``AssistantMessage.usage``, deduplicated by ``message_id`` (with partial
  message streaming the same request appears in several frames; each item takes the maximum across frames); requests
  of subagents (with ``parent_tool_use_id``) are counted too. usage is always interpreted the Anthropic way:
  ``input_tokens`` excludes cache; cache writes use the 5-minute and 1-hour split of ``cache_creation``, and only
  when there is just a total is all of it counted at the 5-minute tier.
- Out-of-stream calls: at the end of each turn, take this turn's ``model_usage`` increment over the diff baseline
  and subtract, per model, the total of the in-stream requests; the items with a positive difference are combined
  into one request.
- The diff baseline is kept per session: a new session starts from zero; when resuming a session, the first result
  after the resume is the starting point and that turn records no difference; it is zeroed when the session is
  reset; when a model's cumulative value drops, this turn's value is taken as that model's single-turn value.

Keys of ``model_usage`` and ``AssistantMessage.model`` are treated as the same model when they map to the same model
entry (docs/adr/0105) or the same normalized name; records take the model name of the in-stream request, and only
the difference takes the ``model_usage`` key.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from typing import Any

from arcreel_catalog_core import normalize_model_name
from lib.catalog import query as catalog

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RequestTokens:
    """Token usage of one API request; the items do not overlap: total input = uncached input + cache reads + both
    cache write tiers.
    """

    uncached_input: int = 0
    cache_read: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    output: int = 0

    @property
    def total_input(self) -> int:
        return self.uncached_input + self.cache_read + self.cache_write_5m + self.cache_write_1h

    @property
    def is_empty(self) -> bool:
        return self == _ZERO

    def __add__(self, other: RequestTokens) -> RequestTokens:
        return RequestTokens(**{f.name: getattr(self, f.name) + getattr(other, f.name) for f in fields(self)})

    def merge_max(self, other: RequestTokens) -> RequestTokens:
        """Two frames of the same request: each item takes the larger value (placeholder values are updated by later
        frames).
        """
        return RequestTokens(**{f.name: max(getattr(self, f.name), getattr(other, f.name)) for f in fields(self)})

    def surplus_over(self, other: RequestTokens) -> RequestTokens:
        """The part of each item exceeding ``other``; items that fall short count as 0."""
        return RequestTokens(**{f.name: max(getattr(self, f.name) - getattr(other, f.name), 0) for f in fields(self)})

    def covers(self, other: RequestTokens) -> bool:
        """Every item is no less than ``other``: the cumulative value has not dropped."""
        return all(getattr(self, f.name) >= getattr(other, f.name) for f in fields(self))


_ZERO = RequestTokens()


@dataclass(frozen=True)
class ModelTurnUsage:
    """Usage of one model in one turn: ``requests`` are the individual requests, and the difference from out-of-stream
    calls is combined into one of them.
    """

    model: str
    requests: tuple[RequestTokens, ...]

    @property
    def total(self) -> RequestTokens:
        total = _ZERO
        for request in self.requests:
            total += request
        return total


def _count(source: Mapping[str, Any], key: str) -> int:
    """One token count in usage; 0 when missing or not a number; negative counts as 0 and is logged."""
    value = source.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return 0
    if value < 0:
        logger.warning("Agent usage %s is negative (%s), counting it as 0", key, value)
        return 0
    return int(value)


def request_tokens(usage: Mapping[str, Any]) -> RequestTokens:
    """Interpret one ``AssistantMessage.usage`` the Anthropic way."""
    cache_write = _count(usage, "cache_creation_input_tokens")
    split = usage.get("cache_creation")
    write_5m, write_1h = cache_write, 0
    if isinstance(split, Mapping):
        write_1h = _count(split, "ephemeral_1h_input_tokens")
        # The part where the split falls short of the total (the gateway only gives the total) is counted at the
        # 5-minute tier.
        write_5m = max(_count(split, "ephemeral_5m_input_tokens"), cache_write - write_1h)
    return RequestTokens(
        uncached_input=_count(usage, "input_tokens"),
        cache_read=_count(usage, "cache_read_input_tokens"),
        cache_write_5m=write_5m,
        cache_write_1h=write_1h,
        output=_count(usage, "output_tokens"),
    )


def _model_usage_tokens(entry: Mapping[str, Any]) -> RequestTokens:
    """One cumulative value from ``model_usage``; it has no two-tier split of cache writes, so the total is counted at
    the 5-minute tier.
    """
    return RequestTokens(
        uncached_input=_count(entry, "inputTokens"),
        cache_read=_count(entry, "cacheReadInputTokens"),
        cache_write_5m=_count(entry, "cacheCreationInputTokens"),
        output=_count(entry, "outputTokens"),
    )


def _parse_model_usage(raw: object) -> dict[str, RequestTokens] | None:
    if not isinstance(raw, Mapping):
        return None
    return {str(name): _model_usage_tokens(entry) for name, entry in raw.items() if name and isinstance(entry, Mapping)}


class TurnUsageMeter:
    """Usage metering for one session connection. ``resumed`` true means a cold start of a resumed session: the CLI's
    cumulative values carry earlier spending.
    """

    def __init__(self, *, resumed: bool) -> None:
        self._baseline: dict[str, RequestTokens] | None = None if resumed else {}
        # In-stream requests of this turn: message_id -> (model name, usage), in order of first appearance.
        self._pending: dict[str, tuple[str, RequestTokens]] = {}
        # Requests already booked: frames appearing later are not counted again; usage growth is filled in by the
        # difference.
        self._settled: set[str] = set()
        self._model_keys: dict[str, object] = {}

    def observe(self, msg: Mapping[str, Any]) -> None:
        """Take in one message: an assistant message records the usage of the request it belongs to; on session reset
        the diff baseline is zeroed.
        """
        msg_type = msg.get("type")
        if msg_type == "conversation_reset":
            self._baseline = {}
            return
        if msg_type != "assistant":
            return
        usage = msg.get("usage")
        message_id = msg.get("message_id")
        model = msg.get("model")
        if not isinstance(usage, Mapping) or not isinstance(message_id, str) or not message_id:
            return
        if not isinstance(model, str) or not model or message_id in self._settled:
            return
        tokens = request_tokens(usage)
        previous = self._pending.get(message_id)
        self._pending[message_id] = (model, tokens if previous is None else previous[1].merge_max(tokens))

    def close_turn(self, model_usage: object) -> list[ModelTurnUsage]:
        """End of a turn: return the usage of each request for every model with usage this turn, and advance the diff
        baseline to this turn's cumulative values.

        ``model_usage`` is the field of the same name in this turn's result; without that field no difference is
        computed and the baseline stays unchanged.
        """
        groups: dict[object, tuple[str, list[RequestTokens]]] = {}
        for model, tokens in self._pending.values():
            groups.setdefault(self._model_key(model), (model, []))[1].append(tokens)
        self._settled.update(self._pending)
        self._pending.clear()

        current = _parse_model_usage(model_usage)
        if current is not None:
            if self._baseline is not None:
                for name, total in current.items():
                    self._add_gap(groups, name, self._turn_delta(name, total, self._baseline.get(name, _ZERO)))
            self._baseline = current

        return [
            ModelTurnUsage(model=model, requests=tuple(requests))
            for model, requests in groups.values()
            if any(not request.is_empty for request in requests)
        ]

    def _add_gap(self, groups: dict[object, tuple[str, list[RequestTokens]]], name: str, delta: RequestTokens) -> None:
        key = self._model_key(name)
        model, requests = groups.get(key, (name, []))
        streamed = _ZERO
        for request in requests:
            streamed += request
        # Cache writes in model_usage are a two-tier total (booked at the 5-minute tier), compared against the sum of
        # the two tiers in the stream.
        streamed = replace(streamed, cache_write_5m=streamed.cache_write_5m + streamed.cache_write_1h, cache_write_1h=0)
        gap = delta.surplus_over(streamed)
        if gap.is_empty:
            return
        groups[key] = (model, [*requests, gap])

    @staticmethod
    def _turn_delta(name: str, total: RequestTokens, baseline: RequestTokens) -> RequestTokens:
        if total.covers(baseline):
            return total.surplus_over(baseline)
        logger.info("Agent model_usage cumulative value dropped, counting this round's value as a single round model=%s", name)
        return total

    def _model_key(self, model: str) -> object:
        """Identity of one model: the entry when one can be matched, otherwise the normalized name."""
        key = self._model_keys.get(model)
        if key is None:
            entry = catalog.find_entry(model, media_type="text")
            key = entry.key if entry is not None else normalize_model_name(model)
            self._model_keys[model] = key
        return key
