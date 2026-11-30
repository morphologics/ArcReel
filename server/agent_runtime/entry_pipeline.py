"""Live write-point pipeline: SDK message stream -> event log entries + streaming preview state (draft).

- Entries: normalized, then saved to the DB with an assigned seq, then broadcast as ``log_entry`` (the SSE event id
  is the seq).
- draft: server in-memory state, identified by the message ``message_id``; deltas are transient broadcast events
  (referencing message_id + block index) and not logged; when the message completes it is cleared exactly by the
  authoritative entry with the same message_id. ``rev`` increases monotonically; the first-frame snapshot on
  reconnect carries the current rev, and the client uses it to filter deltas delivered twice within the subscription
  gap; identity comparison, not content comparison.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from server.agent_runtime.event_log import (
    ENTRY_SUBTYPE_AGENT_TURN_FAILURE,
    ENTRY_TYPE_ASSISTANT,
    REPLAYED_USER_ECHO_ENTRY_UUID_KEY,
    REPLAYED_USER_ECHO_KEY,
    EventLogStore,
    SdkMessageNormalizer,
    build_interrupt_entry,
    is_interrupt_entry,
)
from server.agent_runtime.failure_observation import failure_observation_json
from server.agent_runtime.turn_schema import normalize_block

logger = logging.getLogger(__name__)

# Bounded retries for transient save failures (SQLite busy / connection jitter); the entry is given up only after
# retries are exhausted.
_APPEND_ATTEMPTS = 3
_APPEND_RETRY_BASE_S = 0.05

_T = TypeVar("_T")


def _coerce_index(value: Any) -> int | None:
    """Normalize stream event block index."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
    return None


def _safe_json_parse(value: str) -> Any | None:
    """Parse JSON string and return None when incomplete/invalid."""
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return None


class DraftAccumulator:
    """Streaming preview state: accumulates content blocks by message_id; server in-memory state, not saved to disk."""

    def __init__(self) -> None:
        self._message_id: str | None = None
        self._parent_tool_use_id: str | None = None
        self._blocks: dict[int, dict[str, Any]] = {}
        self._tool_input_json: dict[int, str] = {}
        # Monotonically increasing across messages: the rev carried by the snapshot is the delta filtering threshold
        # for reconnecting clients.
        self._rev = 0

    @property
    def message_id(self) -> str | None:
        return self._message_id

    @property
    def rev(self) -> int:
        return self._rev

    def apply_stream_event(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Handle one stream_event message and return the transient delta payload to broadcast (or None)."""
        event = message.get("event")
        if not isinstance(event, dict):
            return None
        event_type = event.get("type")

        if event_type == "message_start":
            raw_message = event.get("message")
            message_id = raw_message.get("id") if isinstance(raw_message, dict) else None
            self._reset_blocks()
            self._message_id = str(message_id) if message_id else None
            self._parent_tool_use_id = message.get("parent_tool_use_id") or None
            return None

        if self._message_id is None:
            # Orphan events without identity (message_start missing): the draft contract uses message_id as identity,
            # and increments that cannot be attributed do not enter the preview state.
            return None

        if (message.get("parent_tool_use_id") or None) != self._parent_tool_use_id:
            # Interleaved parallel streaming (multiple subagents): the preview state is a single-slot structure and
            # takes the message of the most recent message_start; increments of other streams are filtered out and
            # dropped by parent attribution, to avoid mixing them into the wrong message's draft. The full content of
            # dropped streams is saved with the authoritative entries.
            return None

        if event_type == "content_block_start":
            index = self._resolve_index(event)
            content_block = event.get("content_block")
            if not isinstance(content_block, dict):
                content_block = {"type": "text", "text": ""}
            block = normalize_block(content_block)
            self._blocks[index] = block
            return self._delta_payload("block_start", index, {"block": copy.deepcopy(block)})

        if event_type == "content_block_delta":
            delta = event.get("delta")
            if not isinstance(delta, dict):
                return None
            delta_type = delta.get("type")

            if delta_type == "text_delta":
                chunk = delta.get("text")
                if not isinstance(chunk, str) or chunk == "":
                    return None
                index = self._resolve_index(event)
                block = self._ensure_block(index, "text")
                block["type"] = "text"
                block["text"] = f"{block.get('text', '')}{chunk}"
                return self._delta_payload("text_delta", index, {"text": chunk})

            if delta_type == "thinking_delta":
                chunk = delta.get("thinking")
                if not isinstance(chunk, str) or chunk == "":
                    return None
                index = self._resolve_index(event)
                block = self._ensure_block(index, "thinking")
                block["type"] = "thinking"
                block["thinking"] = f"{block.get('thinking', '')}{chunk}"
                return self._delta_payload("thinking_delta", index, {"thinking": chunk})

            if delta_type == "input_json_delta":
                chunk = delta.get("partial_json")
                if not isinstance(chunk, str) or chunk == "":
                    return None
                index = self._resolve_index(event)
                block = self._ensure_block(index, "tool_use")
                block["type"] = "tool_use"
                if not isinstance(block.get("input"), dict):
                    block["input"] = {}
                updated_json = f"{self._tool_input_json.get(index, '')}{chunk}"
                self._tool_input_json[index] = updated_json
                parsed = _safe_json_parse(updated_json)
                if isinstance(parsed, dict):
                    block["input"] = parsed
                return self._delta_payload("input_json_delta", index, {"partial_json": chunk})

        return None

    def clear_for_message(self, message_id: Any) -> bool:
        """After the authoritative entry is saved, clear the corresponding draft exactly by the same message_id."""
        if not message_id or message_id != self._message_id:
            return False
        self._reset_blocks()
        self._message_id = None
        self._parent_tool_use_id = None
        return True

    def clear(self) -> None:
        """Turn end (result / interrupt): the preview state is discarded with memory."""
        self._reset_blocks()
        self._message_id = None
        self._parent_tool_use_id = None

    def snapshot(self) -> dict[str, Any] | None:
        """First-frame snapshot on reconnect: the current accumulated state (None when there is no active draft).

        ``tool_json`` carries the raw partial JSON accumulated for each tool_use block; reconnecting clients use it
        as the prefix to continue appending later input_json_delta, otherwise the bare suffix would never parse.
        """
        if self._message_id is None or not self._blocks:
            return None
        ordered = [copy.deepcopy(self._blocks[index]) for index in sorted(self._blocks)]
        return {
            "message_id": self._message_id,
            "parent_tool_use_id": self._parent_tool_use_id,
            "content": ordered,
            "rev": self._rev,
            "tool_json": dict(self._tool_input_json),
        }

    def _reset_blocks(self) -> None:
        self._blocks.clear()
        self._tool_input_json.clear()

    def _resolve_index(self, event: dict[str, Any]) -> int:
        index = _coerce_index(event.get("index"))
        if index is not None:
            return index
        if not self._blocks:
            return 0
        return max(self._blocks.keys())

    def _ensure_block(self, index: int, block_type: str) -> dict[str, Any]:
        block = self._blocks.get(index)
        if isinstance(block, dict):
            return block
        if block_type == "tool_use":
            block = {"type": "tool_use", "id": None, "name": "", "input": {}}
        elif block_type == "thinking":
            block = {"type": "thinking", "thinking": ""}
        else:
            block = {"type": "text", "text": ""}
        self._blocks[index] = block
        return block

    def _delta_payload(self, delta_type: str, index: int, extra: dict[str, Any]) -> dict[str, Any]:
        self._rev += 1
        return {
            "message_id": self._message_id,
            "parent_tool_use_id": self._parent_tool_use_id,
            "delta_type": delta_type,
            "block_index": index,
            "rev": self._rev,
            **extra,
        }


class SessionEntryPipeline:
    """One per session: consumes inbox messages and produces log entry writes and log_entry / log_delta broadcasts."""

    def __init__(
        self,
        store: EventLogStore,
        *,
        session_id_provider: Callable[[], str | None],
        broadcast: Callable[[dict[str, Any]], None],
        project_name_provider: Callable[[], str | None] | None = None,
    ) -> None:
        self._store = store
        self._session_id_provider = session_id_provider
        self._project_name_provider = project_name_provider or (lambda: None)
        self._broadcast = broadcast
        # One finalizer per session: cross-message associations (Skill tool_use -> injected message; AskUserQuestion
        # question registration -> answer finalization) live as long as the session
        self._normalizer = SdkMessageNormalizer()
        self.draft = DraftAccumulator()
        # Critical section for the interrupt tail-check dedup: the SDK echo (inbox task) and the synthesized interrupt
        # on the terminal path (actor done callback) may write concurrently, so check+insert must be mutually
        # exclusive.
        self._interrupt_lock = asyncio.Lock()

    async def handle_message(self, msg_dict: dict[str, Any]) -> None:
        """Write-point entry. Failures are only logged and do not interrupt the session; the timeline is repaired by
        replay rebuilding.
        """
        try:
            await self._handle(msg_dict)
        except Exception:
            logger.exception(
                "Event log write-point handling failed session_id=%s msg_type=%s",
                self._session_id_provider(),
                msg_dict.get("type"),
            )

    async def _handle(self, msg_dict: dict[str, Any]) -> None:
        session_id = self._session_id_provider()
        if not session_id:
            return
        msg_type = msg_dict.get("type")

        if msg_type == "stream_event":
            delta = self.draft.apply_stream_event(msg_dict)
            if delta is not None:
                self._broadcast({"type": "log_delta", "session_id": session_id, **delta})
            return

        if msg_type == "result":
            entries = self._normalizer.normalize(
                msg_dict,
                project_name=self._project_name_provider(),
                session_id=session_id,
            )
            await self._append_normalized(session_id, entries)
            # Turn end: drafts not replaced by authoritative entries (interrupt/error) are discarded with memory.
            self.draft.clear()
            # The interrupt result is a timeline event: when the SDK echo is absent, result finalizes it as a
            # fallback, and the tail-check dedup ensures only one remains alongside an echo already logged. Must be
            # broadcast before log_turn_complete, otherwise the entry stream breaks at the terminal state and live
            # subscribers lose the interrupt entry.
            if str(msg_dict.get("session_status") or "") == "interrupted":
                appended = await self._append_interrupt_deduped(session_id, build_interrupt_entry())
                for entry in appended:
                    self._broadcast({"type": "log_entry", "session_id": session_id, "entry": entry})
            # Marker that all entries of this turn have been saved and broadcast (in inbox serial order): the entry
            # stream produces its terminal state from it, preventing the raw result broadcast from arriving before the
            # last log_entry.
            self._broadcast({"type": "log_turn_complete", "session_id": session_id})
            return

        if msg_dict.get(REPLAYED_USER_ECHO_KEY):
            # Replay copies produce no entries (the finalizer returns empty directly), but they are the only place
            # carrying the transcript entry identity: save the identity mapping here, then discard as usual.
            await self._record_user_message_link(session_id, msg_dict)
            return

        entries = self._normalizer.normalize(
            msg_dict,
            project_name=self._project_name_provider(),
            session_id=session_id,
        )
        if msg_type == "assistant" and msg_dict.get("error") is not None:
            self.draft.clear_for_message(msg_dict.get("message_id"))
        if not entries:
            return
        await self._append_normalized(session_id, entries)

    async def _record_user_message_link(self, session_id: str, msg_dict: dict[str, Any]) -> None:
        """Save the mapping "server user message id <-> SDK transcript entry uuid".

        Skipped when either id is absent (the entry has not been assigned an identity yet, or the SDK did not
        include a uuid on the replay copy): the mapping is an optional enhancement for locating message-rewrite
        anchors; missing it only means that message cannot be used as a rewrite anchor, without affecting the
        timeline itself. Save failures are likewise only logged.
        """
        entry_uuid = msg_dict.get(REPLAYED_USER_ECHO_ENTRY_UUID_KEY)
        sdk_entry_uuid = msg_dict.get("uuid")
        if not entry_uuid or not sdk_entry_uuid:
            return
        try:
            await self._store.record_user_message_link(session_id, str(entry_uuid), str(sdk_entry_uuid))
        except Exception:
            logger.exception(
                "Failed to persist the user message identity mapping session_id=%s user_entry_uuid=%s",
                session_id,
                entry_uuid,
            )

    async def _append_normalized(self, session_id: str, entries: list[dict[str, Any]]) -> None:
        if not entries:
            return
        for entry in entries:
            if entry.get("type") == "system" and entry.get("subtype") == ENTRY_SUBTYPE_AGENT_TURN_FAILURE:
                failure = entry.get("failure")
                if isinstance(failure, dict):
                    logger.warning("agent turn failure failure_observation=%s", failure_observation_json(failure))
        if len(entries) == 1 and is_interrupt_entry(entries[0]):
            appended = await self._append_interrupt_deduped(session_id, entries[0])
        else:
            appended = await self._append_with_retry(session_id, entries)
        for entry in appended:
            self._broadcast({"type": "log_entry", "session_id": session_id, "entry": entry})
        for entry in appended:
            if entry.get("type") == ENTRY_TYPE_ASSISTANT and self.draft.clear_for_message(entry.get("message_id")):
                break

    async def append_user_entry(self, entry: dict[str, Any], *, client_key: str | None = None) -> None:
        """A queued message was accepted by the Agent: write the user entry and broadcast it; the entry is placed after
        output produced earlier.

        Failures are only logged and do not interrupt the session; the timeline is repaired by replay rebuilding.
        """
        session_id = self._session_id_provider()
        if not session_id:
            return
        try:
            authoritative, _created = await self._retrying(
                lambda: self._store.append_user_entry(session_id, entry, client_key=client_key)
            )
        except Exception:
            logger.exception("Failed to write the user entry to the event log session_id=%s entry_uuid=%s", session_id, entry.get("uuid"))
            return
        self._broadcast({"type": "log_entry", "session_id": session_id, "entry": authoritative})

    async def append_interrupt(self) -> list[dict[str, Any]]:
        """Direct write point for the interrupt action (terminal path: fills in when the SDK echo no longer arrives via
        the inbox).

        Shares the tail-check dedup with the SDK echo: adjacent interrupt races produce only one entry.
        """
        session_id = self._session_id_provider()
        if not session_id:
            return []
        appended = await self._append_interrupt_deduped(session_id, build_interrupt_entry())
        for entry in appended:
            self._broadcast({"type": "log_entry", "session_id": session_id, "entry": entry})
        return appended

    async def _append_interrupt_deduped(self, session_id: str, entry: dict[str, Any]) -> list[dict[str, Any]]:
        async with self._interrupt_lock:
            tail = await self._store.last_entry(session_id)
            if tail is not None and is_interrupt_entry(tail):
                return []
            return await self._append_with_retry(session_id, [entry])

    async def _append_with_retry(self, session_id: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return await self._retrying(lambda: self._store.append(session_id, entries))

    @staticmethod
    async def _retrying(operation: Callable[[], Awaitable[_T]]) -> _T:
        """Save with bounded retries: transient DB errors do not leave a permanent hole in the append-only log."""
        for attempt in range(_APPEND_ATTEMPTS):
            try:
                return await operation()
            except Exception:
                if attempt == _APPEND_ATTEMPTS - 1:
                    raise
                await asyncio.sleep(_APPEND_RETRY_BASE_S * (attempt + 1))
        raise RuntimeError("unreachable")  # pragma: no cover
