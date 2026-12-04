"""Collection of an Agent session's context window under one atomic measure (Spec #4245 / Issue #4250).

Never mix the numerator and denominator of the two measures:
1. ``sdk_context_usage``: while the session is idle, the whole set is taken from the
      ``totalTokens / maxTokens / percentage`` returned by the SDK's ``get_context_usage()``; if any required field is missing or invalid the whole set is dropped.
2. ``main_turn_fallback``: while running, or when the SDK returns nothing, the whole set falls back to:
   - numerator: the input of the latest main-conversation API call (``input_tokens + cache_read_input_tokens +
          cache_creation_input_tokens``, strictly excluding sub-agent calls that carry ``parent_tool_use_id``,
          merging frames by ``message_id`` and taking the maximum of each term);
   - denominator: the same model's context window (``contextWindow`` from the SDK's ``model_usage`` first,
          falling back to the catalog entry's ``context_length``); with an unknown limit ``max_tokens`` and ``percentage``
          are both ``None``; a default window is never invented.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from lib.agent.credential_tiers import AgentPricing
from lib.catalog import query as catalog
from lib.db.base import utc_now
from server.agent_runtime.models import ContextUsageSnapshot
from server.agent_runtime.usage_extraction import RequestTokens, request_tokens


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    if value < 0:
        return None
    return int(value)


def _positive_int(value: object) -> int | None:
    parsed = _non_negative_int(value)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def _non_negative_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    if value < 0:
        return None
    return float(value)


def snapshot_from_sdk_context_usage(
    raw: object,
    *,
    fallback_model: str | None = None,
) -> ContextUsageSnapshot | None:
    """Atomically turn an SDK ``get_context_usage()`` response into a snapshot; returns ``None`` for the whole set when fields are incomplete or invalid."""
    if not isinstance(raw, Mapping):
        return None
    used_tokens = _non_negative_int(raw.get("totalTokens"))
    max_tokens = _positive_int(raw.get("maxTokens"))
    raw_percentage = _non_negative_float(raw.get("percentage"))
    if used_tokens is None or max_tokens is None or raw_percentage is None:
        return None

    raw_model = raw.get("model")
    model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else fallback_model
    percentage = round(min(max(raw_percentage, 0.0), 100.0), 2)
    return ContextUsageSnapshot(
        source="sdk_context_usage",
        model=model,
        used_tokens=used_tokens,
        max_tokens=max_tokens,
        percentage=percentage,
        updated_at=utc_now(),
    )


def snapshot_same_metrics(a: ContextUsageSnapshot | None, b: ContextUsageSnapshot | None) -> bool:
    """Compare the business fields of two snapshots (ignoring ``updated_at``), to avoid duplicate writes and broadcasts."""
    if a is b:
        return True
    if a is None or b is None:
        return False
    return (
        a.source == b.source
        and a.model == b.model
        and a.used_tokens == b.used_tokens
        and a.max_tokens == b.max_tokens
        and a.percentage == b.percentage
    )


class ContextUsageTracker:
    """Fallback-measure tracker for one live session connection.

    Tracks only the input of the main conversation's (``parent_tool_use_id is None``) latest API call,
    paired with the same model's SDK ``contextWindow`` / catalog ``context_length``.
    """

    def __init__(self, *, pricing: AgentPricing | None = None) -> None:
        self._pricing = pricing or AgentPricing()
        self._main_requests: dict[str, tuple[str, RequestTokens]] = {}
        self._latest_main_message_id: str | None = None
        self._sdk_context_windows: dict[object, int] = {}
        self._model_keys: dict[str, object] = {}

    def reset(self) -> None:
        """Clear the old numerator and the cached window (called on a model / credential switch or a session reset)."""
        self._main_requests.clear()
        self._latest_main_message_id = None
        self._sdk_context_windows.clear()

    def observe_message(self, msg: Mapping[str, Any]) -> bool:
        """Read one serialised SDK message; returns ``True`` when the main conversation's latest request input changed or the session was reset."""
        msg_type = msg.get("type")
        if msg_type == "conversation_reset":
            self.reset()
            return True
        if msg_type != "assistant":
            return False
        if msg.get("parent_tool_use_id") is not None:
            return False

        usage = msg.get("usage")
        message_id = msg.get("message_id")
        model = msg.get("model")
        if not isinstance(usage, Mapping) or not isinstance(message_id, str) or not message_id:
            return False
        if not isinstance(model, str) or not model.strip():
            return False

        tokens = request_tokens(usage)
        previous = self._main_requests.get(message_id)
        merged = tokens if previous is None else previous[1].merge_max(tokens)
        if merged.total_input <= 0:
            return False

        cleaned_model = model.strip()
        self._main_requests[message_id] = (cleaned_model, merged)
        if previous is None:
            self._latest_main_message_id = message_id
            return True
        return self._latest_main_message_id == message_id and merged.total_input != previous[1].total_input

    def observe_result_model_usage(self, model_usage: object) -> bool:
        """Record the SDK ``contextWindow`` each model reports in ``ResultMessage.model_usage``."""
        if not isinstance(model_usage, Mapping):
            return False
        updated = False
        for name, entry in model_usage.items():
            if not name or not isinstance(entry, Mapping):
                continue
            window = _positive_int(entry.get("contextWindow"))
            if window is None:
                continue
            key = self._model_key(str(name))
            if self._sdk_context_windows.get(key) != window:
                self._sdk_context_windows[key] = window
                updated = True
            canonical = entry.get("canonicalModel")
            if isinstance(canonical, str) and canonical.strip():
                canonical_key = self._model_key(canonical.strip())
                if self._sdk_context_windows.get(canonical_key) != window:
                    self._sdk_context_windows[canonical_key] = window
                    updated = True
        return updated

    def build_fallback_snapshot(self) -> ContextUsageSnapshot | None:
        """Atomically build the current snapshot under the fallback measure; returns ``None`` while there is no main-conversation call input yet."""
        if self._latest_main_message_id is None:
            return None
        record = self._main_requests.get(self._latest_main_message_id)
        if record is None:
            return None
        model, tokens = record
        used_tokens = tokens.total_input
        if used_tokens <= 0:
            return None

        max_tokens = self._resolve_context_window(model)
        percentage = (
            round(min(max((used_tokens / max_tokens) * 100.0, 0.0), 100.0), 2) if max_tokens is not None else None
        )
        return ContextUsageSnapshot(
            source="main_turn_fallback",
            model=model,
            used_tokens=used_tokens,
            max_tokens=max_tokens,
            percentage=percentage,
            updated_at=utc_now(),
        )

    def _resolve_context_window(self, model: str) -> int | None:
        key = self._model_key(model)
        sdk_window = self._sdk_context_windows.get(key)
        if sdk_window is not None and sdk_window > 0:
            return sdk_window
        entry = self._find_catalog_entry(model)
        if entry is not None and entry.context_length is not None and entry.context_length > 0:
            return entry.context_length
        return None

    def _find_catalog_entry(self, model: str):
        binding_ref = self._pricing.entry_binding_for(model)
        return catalog.find_entry(
            model,
            media_type="text",
            binding=catalog.binding_key(binding_ref, "text") if binding_ref else None,
        )

    def _model_key(self, model: str) -> object:
        key = self._model_keys.get(model)
        if key is None:
            entry = self._find_catalog_entry(model)
            key = entry.key if entry is not None else ("unlisted", model.strip().lower())
            self._model_keys[model] = key
        return key
