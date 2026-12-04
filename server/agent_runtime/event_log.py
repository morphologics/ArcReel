"""Session event log -- the single read source of the UI timeline.

Entries are finalized at the write point: the SDK message stream is normalized in one place on entering the log
(tool_result finalized as standalone entries, subagent messages tagged with parent_tool_use_id, stream_event kept
out of the log), so the rendering and reading sides do no semantic sniffing and no deduplication. The log is a
materialized view of the SDK transcript: old sessions that only have a transcript are rebuilt by replay on first
access (lazy generation).
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from collections.abc import Collection
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from sqlalchemy import delete as sa_delete
from sqlalchemy import exists, func, select
from sqlalchemy.exc import IntegrityError

from lib.db import safe_session_factory
from lib.db.base import DEFAULT_USER_ID, utc_now
from lib.db.models.session_event import AgentSessionEventLogEntry
from lib.db.models.session_message_link import AgentSessionUserMessageLink
from server.agent_runtime.failure_observation import build_turn_failure_observation
from server.agent_runtime.keyed_locks import KeyedLocks
from server.agent_runtime.message_serialization import utc_now_iso
from server.agent_runtime.result_status import result_indicates_error
from server.agent_runtime.turn_schema import normalize_content, stringify_content

logger = logging.getLogger(__name__)

ENTRY_TYPE_USER = "user"
ENTRY_TYPE_ASSISTANT = "assistant"
ENTRY_TYPE_TOOL_RESULT = "tool_result"
ENTRY_TYPE_SYSTEM = "system"

ENTRY_SUBTYPE_INTERRUPT = "interrupt"
ENTRY_SUBTYPE_TASK_NOTIFICATION = "task_notification"
ENTRY_SUBTYPE_QUESTION_ANSWER = "question_answer"
ENTRY_SUBTYPE_AGENT_TURN_FAILURE = "agent_turn_failure"
ENTRY_SUBTYPE_COMPACT_SUMMARY = "compact_summary"
ENTRY_SUBTYPE_SUBAGENT_OUTCOME = "subagent_outcome"

SYSTEM_SUBTYPE_SKILL_INVOCATION = "skill_invocation"

_TASK_SUBTYPES = {"task_started", "task_progress", "task_notification"}

# Recognition prefix for user messages injected by a skill. Semantic sniffing is only allowed at this one write point:
# after finalization the log stores only the skill name and arguments, and the reading and rendering sides never touch
# the injected text again.
_SKILL_INJECTION_PREFIXES = ("Base directory for this skill:", "Skill content:")

# Case variants of the subagent ownership key in SDK messages and transcript payloads; the write point normalizes them
# all to parent_tool_use_id.
_PARENT_KEY_VARIANTS = ("parent_tool_use_id", "parentToolUseID", "parentToolUseId")

# Prefix of the interrupt echo injected by the CLI. The exact wording is an internal CLI implementation detail (not a
# stable API), so prefix recognition happens only once at the write point, and the reading side does not sniff after
# finalization.
_INTERRUPT_ECHO_PREFIX = "[Request interrupted"

# Continuation summary injected by the CLI after context compaction. The transcript payload carries the structured
# marker isCompactSummary (backfilled by the adapter as is_compact_summary); the parsed result of live messages does
# not carry this marker, so it can only be recognized by the fixed wording at the start of the summary. The wording is
# an internal CLI implementation detail and is recognized only once at the write point.
_COMPACT_SUMMARY_PREFIX = "This session is being continued from a previous conversation"

_SUBAGENT_DESCRIPTION_MAX_CHARS = 200

_TASK_NOTIFICATION_RE = re.compile(r"<task-notification>\s*.*?</task-notification>", re.DOTALL)

_MODEL_COMMAND_RE = re.compile(
    r"<command-name>/model</command-name>\s*"
    r"<command-message>model</command-message>\s*"
    r"<command-args>[^<>]*</command-args>"
)
_LOCAL_COMMAND_TAGS = ("local-command-caveat", "local-command-stdout", "local-command-stderr")

_ASK_USER_QUESTION_TOOL = "askuserquestion"

_MAX_APPEND_RETRY = 16
_APPEND_BACKOFF_CAP_S = 0.05

# SQLSTATE of a PostgreSQL unique constraint violation (asyncpg exposes it via SQLAlchemy's adapter as
# exc.orig.sqlstate / pgcode).
_PG_UNIQUE_VIOLATION_SQLSTATE = "23505"

# Extended error names of a SQLite unique constraint violation: a composite primary key gives PRIMARYKEY and a plain
# unique index gives UNIQUE; for this table both mean a unique constraint violation.
_SQLITE_UNIQUE_ERRORNAMES = {"SQLITE_CONSTRAINT_UNIQUE", "SQLITE_CONSTRAINT_PRIMARYKEY"}

# Marks a copy of a user message replayed by the CLI (the entry was already written when the message was accepted), so
# the write point skips it. Lives only on the in-process message dict and is not persisted to any layer.
REPLAYED_USER_ECHO_KEY = "_replayed_user_echo"

# Event log user entry uuid carried with the replay copy: the write point uses it to write the "server message id <->
# SDK transcript entry uuid" mapping table. Like the previous key it is an in-process marker and does not go into the
# entry payload.
REPLAYED_USER_ECHO_ENTRY_UUID_KEY = "_replayed_user_echo_entry_uuid"


def _extract_parent(message: dict[str, Any]) -> str | None:
    """Normalize the subagent ownership key at the write point (case variants are only recognized here)."""
    for key in _PARENT_KEY_VARIANTS:
        parent = message.get(key)
        if isinstance(parent, str) and parent.strip():
            return parent
    return None


def _copy_parent(message: dict[str, Any], entry: dict[str, Any]) -> None:
    parent = _extract_parent(message)
    if parent:
        entry["parent_tool_use_id"] = parent


def _is_skill_injection_text(text: str) -> bool:
    return text.startswith(_SKILL_INJECTION_PREFIXES)


def _parse_skill_name_from_injection(text: str) -> str | None:
    """Extract the name from the skill base directory path in the injected first line (fallback when there is no
    preceding Skill tool_use).
    """
    first_line = text.split("\n", 1)[0].strip()
    prefix = "Base directory for this skill:"
    if not first_line.startswith(prefix):
        return None
    path = first_line[len(prefix) :].strip().replace("\\", "/").rstrip("/")
    segments = [segment for segment in path.split("/") if segment]
    if segments and segments[-1].upper() == "SKILL.MD":
        segments = segments[:-1]
    return segments[-1] if segments else None


def build_interrupt_entry(
    *,
    uuid: str | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Build the typed interrupt entry (a timeline event, goes into the log)."""
    return {
        "type": ENTRY_TYPE_SYSTEM,
        "subtype": ENTRY_SUBTYPE_INTERRUPT,
        "uuid": uuid or f"interrupt-{uuid4().hex}",
        "timestamp": timestamp or utc_now_iso(),
    }


def is_interrupt_entry(entry: dict[str, Any]) -> bool:
    return entry.get("type") == ENTRY_TYPE_SYSTEM and entry.get("subtype") == ENTRY_SUBTYPE_INTERRUPT


def _blocks_text(blocks: list[dict[str, Any]]) -> str:
    return "\n".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")


def _is_interrupt_echo(blocks: list[dict[str, Any]]) -> bool:
    """Only matches when the whole content is a single interrupt echo text block; the same words appearing mid-text are
    not mistaken for it.
    """
    if len(blocks) != 1 or blocks[0].get("type") != "text":
        return False
    return str(blocks[0].get("text") or "").strip().startswith(_INTERRUPT_ECHO_PREFIX)


def _is_local_command(blocks: list[dict[str, Any]]) -> bool:
    if len(blocks) != 1 or blocks[0].get("type") != "text":
        return False
    text = str(blocks[0].get("text") or "").strip()
    if _MODEL_COMMAND_RE.fullmatch(text):
        return True
    for tag in _LOCAL_COMMAND_TAGS:
        if text.startswith(f"<{tag}>"):
            _, closing, rest = text.partition(f"</{tag}>")
            return bool(closing) and not rest
    return False


def _is_compact_summary(message: dict[str, Any], blocks: list[dict[str, Any]]) -> bool:
    if message.get("is_compact_summary") is True:
        return True
    return _blocks_text(blocks).lstrip().startswith(_COMPACT_SUMMARY_PREFIX)


def _extract_task_notifications(blocks: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Extract all task-notification XML from the message text (one tick may batch several)."""
    text = _blocks_text(blocks)

    def _tag(xml: str, name: str) -> str:
        m = re.search(rf"<{name}>(.*?)</{name}>", xml, re.DOTALL)
        return m.group(1).strip() if m else ""

    return [
        {
            "task_id": _tag(match.group(0), "task-id"),
            "tool_use_id": _tag(match.group(0), "tool-use-id"),
            "status": _tag(match.group(0), "status"),
            "summary": _tag(match.group(0), "summary"),
        }
        for match in _TASK_NOTIFICATION_RE.finditer(text)
    ]


def _extract_structured_answers(message: dict[str, Any]) -> dict[str, str] | None:
    """Extract the answer mapping from the message-level tool_use_result (the CLI's structured tool result)."""
    tool_use_result = message.get("tool_use_result")
    if not isinstance(tool_use_result, dict):
        return None
    answers = tool_use_result.get("answers")
    if not isinstance(answers, dict) or not answers:
        return None
    return {str(k): str(v) for k, v in answers.items()}


def build_user_entry(
    content_blocks: list[dict[str, Any]],
    *,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Build the authoritative entry of a user message: the identity is assigned at send time, and it is written to the
    log when the Agent accepts the message.
    """
    return {
        "type": ENTRY_TYPE_USER,
        "content": normalize_content(content_blocks),
        "uuid": f"user-{uuid4().hex}",
        "timestamp": timestamp or utc_now_iso(),
    }


def _build_turn_failure_entry(
    *,
    assistant_message: dict[str, Any] | None,
    result_message: dict[str, Any] | None,
    project_name: str | None,
    session_id: str | None,
) -> dict[str, Any]:
    source = assistant_message if assistant_message is not None else (result_message or {})
    entry: dict[str, Any] = {
        "type": ENTRY_TYPE_SYSTEM,
        "subtype": ENTRY_SUBTYPE_AGENT_TURN_FAILURE,
        "failure": build_turn_failure_observation(
            assistant_message=assistant_message,
            result_message=result_message,
            project_name=project_name,
            session_id=session_id,
        ),
        "uuid": source.get("uuid") or f"failure-{uuid4().hex}",
        "timestamp": source.get("timestamp") or utc_now_iso(),
    }
    if assistant_message is not None:
        _copy_parent(assistant_message, entry)
    elif result_message is not None:
        _copy_parent(result_message, entry)
    return entry


def build_failure_entry(observation: dict[str, Any]) -> dict[str, Any]:
    """Finalize an already-redacted failure observation as a system event."""
    timestamp = observation.get("timestamp")
    return {
        "type": ENTRY_TYPE_SYSTEM,
        "subtype": ENTRY_SUBTYPE_AGENT_TURN_FAILURE,
        "failure": observation,
        "uuid": f"failure-{uuid4().hex}",
        "timestamp": timestamp if isinstance(timestamp, str) and timestamp else utc_now_iso(),
    }


class SdkMessageNormalizer:
    """Write-point finalizer: normalizes an SDK message dict into zero or more log entries.

    - assistant(error) -> held until the result, then finalized as a single agent_turn_failure system entry; plain
      assistant -> a single assistant entry (carrying message_id, for exact draft replacement); the tool_use_id of
      AskUserQuestion is registered in instance state for finalizing the answer; a Skill tool_use is registered in
      instance state so the injected message that arrives afterwards is finalized as a skill_invocation system entry
    - user -> the interrupt echo is finalized as a system/interrupt entry; task notification XML (one tick may batch
      several) is finalized as system/task_notification entries; the tool_result of AskUserQuestion is finalized as
      a user/question_answer entry (the structured answer comes from the message-level tool_use_result);
      skill-injected text is finalized as a skill_invocation system entry (only the skill name and arguments are
      recorded, the injected full text does not go into the log); the remaining tool_result blocks are finalized as
      standalone entries (referencing tool_use_id); remaining content is recorded as a generic user entry; SDK
      replay copies (already tagged) do not go into the log
    - system(task_*) -> typed system entries
    - result(error) -> merged with the held assistant(error) into agent_turn_failure; stream_event / others -> not
      logged

    The instance keeps cross-message linking state: Skill tool_use -> the injected user message arriving afterwards;
    AskUserQuestion tool_use -> the answering tool_result arriving afterwards. Skill state is slotted by owning
    context (parent_tool_use_id, None for the main thread) -- in the live stream, messages from the main thread and
    each subagent arrive interleaved and are linked independently. The live pipeline and lazy-generation replay
    share this class, which guarantees both paths produce the same typed entries.
    """

    def __init__(self, *, capture_failures: bool = True) -> None:
        self._capture_failures = capture_failures
        # Context -> FIFO queue of Skill tool_use metadata not yet consumed by an injected message. One context may
        # start several Skill calls concurrently (several tool_use blocks in the same assistant message); they are
        # consumed one by one in call order so a later one does not overwrite an earlier one.
        self._pending_skills: dict[str | None, list[dict[str, Any]]] = {}
        self.question_tool_use_ids: set[str] = set()
        # Messages from the main thread and several subagents arrive interleaved; wait for each one's result
        # separately by parent context, and never combine the failure objects of two execution contexts into a false
        # observation.
        self._pending_turn_failures: dict[str | None, dict[str, Any]] = {}

    def normalize(
        self,
        message: Any,
        *,
        project_name: str | None = None,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if not isinstance(message, dict):
            return []
        msg_type = message.get("type")

        if msg_type == "assistant":
            if self._capture_failures and message.get("error") is not None:
                parent = _extract_parent(message)
                self._pending_turn_failures[parent] = dict(message)
                return []
            content = normalize_content(message.get("content", []))
            for block in content:
                if (
                    block.get("type") == "tool_use"
                    and str(block.get("name") or "").strip().lower() == _ASK_USER_QUESTION_TOOL
                    and block.get("id")
                ):
                    self.question_tool_use_ids.add(str(block["id"]))
            entry: dict[str, Any] = {
                "type": ENTRY_TYPE_ASSISTANT,
                "content": content,
                "message_id": message.get("message_id"),
                "uuid": message.get("uuid") or f"entry-{uuid4().hex}",
                "timestamp": message.get("timestamp") or utc_now_iso(),
            }
            _copy_parent(message, entry)
            self._track_skill_tool_use(message, entry)
            return [entry]

        if msg_type == "result":
            if not self._capture_failures:
                return []
            parent = _extract_parent(message)
            assistant = self._pending_turn_failures.pop(parent, None)
            if str(message.get("session_status") or "") == "interrupted":
                return []
            if assistant is not None or result_indicates_error(message):
                return [
                    _build_turn_failure_entry(
                        assistant_message=assistant,
                        result_message=message,
                        project_name=project_name,
                        session_id=session_id,
                    )
                ]
            return []

        if msg_type == "user":
            return self._normalize_user(message)

        if msg_type == "system" and message.get("subtype") in _TASK_SUBTYPES:
            sys_entry: dict[str, Any] = {
                "type": ENTRY_TYPE_SYSTEM,
                "subtype": message.get("subtype"),
                "task_id": message.get("task_id"),
                "description": message.get("description", ""),
                "summary": message.get("summary"),
                "task_status": message.get("status"),
                "usage": message.get("usage"),
                "tool_use_id": message.get("tool_use_id"),
                "uuid": message.get("uuid") or f"entry-{uuid4().hex}",
                "timestamp": message.get("timestamp") or utc_now_iso(),
            }
            _copy_parent(message, sys_entry)
            return [sys_entry]

        return []

    def _normalize_user(self, message: dict[str, Any]) -> list[dict[str, Any]]:
        if message.get(REPLAYED_USER_ECHO_KEY):
            return []
        blocks = normalize_content(message.get("content", ""))
        tool_results = [b for b in blocks if b.get("type") == "tool_result"]
        timestamp = message.get("timestamp") or utc_now_iso()
        base_uuid = message.get("uuid")
        parent = _extract_parent(message)

        if not tool_results:
            if _is_compact_summary(message, blocks):
                summary_entry: dict[str, Any] = {
                    "type": ENTRY_TYPE_USER,
                    "subtype": ENTRY_SUBTYPE_COMPACT_SUMMARY,
                    "content": blocks,
                    "uuid": base_uuid or f"entry-{uuid4().hex}",
                    "timestamp": timestamp,
                }
                _copy_parent(message, summary_entry)
                return [summary_entry]
            if _is_interrupt_echo(blocks):
                return [
                    build_interrupt_entry(
                        uuid=base_uuid,
                        timestamp=message.get("timestamp"),
                    )
                ]
            if _is_local_command(blocks):
                return []
            task_infos = _extract_task_notifications(blocks)
            if task_infos:
                # A single notification (the vast majority of cases) keeps the original uuid unchanged; only when one
                # message batches several is a sequence suffix added to tell them apart, so multiple system entries
                # with the same uuid do not overwrite each other when the frontend merges/looks them up.
                multiple = len(task_infos) > 1
                notification_entries = [
                    {
                        "type": ENTRY_TYPE_SYSTEM,
                        "subtype": ENTRY_SUBTYPE_TASK_NOTIFICATION,
                        "task_id": task_info["task_id"] or None,
                        "description": "",
                        "summary": task_info["summary"] or None,
                        "task_status": task_info["status"] or None,
                        "tool_use_id": task_info["tool_use_id"] or None,
                        "uuid": (
                            f"{base_uuid}-tn{i}" if multiple and base_uuid else (base_uuid or f"entry-{uuid4().hex}")
                        ),
                        "timestamp": timestamp,
                    }
                    for i, task_info in enumerate(task_infos)
                ]
                if parent:
                    for notification_entry in notification_entries:
                        notification_entry["parent_tool_use_id"] = parent
                return notification_entries

        # tool_use_result is a message-level field (the CLI's single toolUseResult, not split by tool_use_id): only
        # when this message batches exactly one tool_result awaiting an answer can that structured answer be known to
        # belong to it; when one message batches tool_results for several questions, ownership cannot be determined,
        # so fall back to the raw text rather than mismatching the same answer to several questions.
        question_result_count = sum(
            1
            for block in tool_results
            if block.get("tool_use_id") and str(block["tool_use_id"]) in self.question_tool_use_ids
        )

        entries: list[dict[str, Any]] = []
        others: list[dict[str, Any]] = []
        tool_result_index = 0
        skill_index = 0
        for block in blocks:
            if block.get("type") == "tool_result":
                tool_use_id = block.get("tool_use_id")
                if tool_use_id and str(tool_use_id) in self.question_tool_use_ids:
                    qa_entry: dict[str, Any] = {
                        "type": ENTRY_TYPE_USER,
                        "subtype": ENTRY_SUBTYPE_QUESTION_ANSWER,
                        "tool_use_id": tool_use_id,
                        "content": stringify_content(block.get("content", "")),
                        "is_error": bool(block.get("is_error", False)),
                        "answers": _extract_structured_answers(message) if question_result_count == 1 else None,
                        "uuid": f"{base_uuid}-tr{tool_result_index}" if base_uuid else f"entry-{uuid4().hex}",
                        "timestamp": timestamp,
                    }
                    _copy_parent(message, qa_entry)
                    entries.append(qa_entry)
                    tool_result_index += 1
                    continue
                tr_entry: dict[str, Any] = {
                    "type": ENTRY_TYPE_TOOL_RESULT,
                    "tool_use_id": tool_use_id,
                    "content": block.get("content", ""),
                    "is_error": bool(block.get("is_error", False)),
                    "uuid": f"{base_uuid}-tr{tool_result_index}" if base_uuid else f"entry-{uuid4().hex}",
                    "timestamp": timestamp,
                }
                _copy_parent(message, tr_entry)
                entries.append(tr_entry)
                tool_result_index += 1
                continue
            text = block.get("text") if block.get("type") == "text" else None
            if isinstance(text, str) and _is_skill_injection_text(text.strip()):
                entries.append(self._build_skill_entry(text.strip(), timestamp, base_uuid, skill_index, parent))
                skill_index += 1
                continue
            others.append(block)
        if others:
            user_entry: dict[str, Any] = {
                "type": ENTRY_TYPE_USER,
                "content": others,
                "uuid": base_uuid or f"entry-{uuid4().hex}",
                "timestamp": timestamp,
            }
            _copy_parent(message, user_entry)
            entries.append(user_entry)
        return entries

    def _build_skill_entry(
        self,
        text: str,
        timestamp: str,
        base_uuid: Any,
        index: int,
        parent: str | None,
    ) -> dict[str, Any]:
        queue = self._pending_skills.get(parent)
        pending = queue.pop(0) if queue else {}
        if queue is not None and not queue:
            self._pending_skills.pop(parent, None)
        entry: dict[str, Any] = {
            "type": ENTRY_TYPE_SYSTEM,
            "subtype": SYSTEM_SUBTYPE_SKILL_INVOCATION,
            "skill_name": pending.get("name") or _parse_skill_name_from_injection(text),
            "skill_args": pending.get("args"),
            "tool_use_id": pending.get("tool_use_id"),
            "uuid": f"{base_uuid}-skill{index}" if base_uuid else f"entry-{uuid4().hex}",
            "timestamp": timestamp,
        }
        if parent:
            entry["parent_tool_use_id"] = parent
        return entry

    def _track_skill_tool_use(self, message: dict[str, Any], entry: dict[str, Any]) -> None:
        parent = _extract_parent(message)
        for block in entry.get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "tool_use" or block.get("name") != "Skill":
                continue
            raw_input = block.get("input")
            input_data: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}
            name = input_data.get("skill") or input_data.get("name")
            args = input_data.get("args")
            self._pending_skills.setdefault(parent, []).append(
                {
                    "tool_use_id": block.get("id"),
                    "name": name if isinstance(name, str) and name else None,
                    "args": args if isinstance(args, str) and args else None,
                }
            )


def normalize_sdk_message_to_entries(message: Any) -> list[dict[str, Any]]:
    """Finalize a single message in one go (cross-message linking for skill injection/AskUserQuestion requires holding
    an SdkMessageNormalizer instance).
    """
    return SdkMessageNormalizer().normalize(message)


def _assistant_tool_use_ids(message: Any) -> list[str]:
    """List of ids of tool_use blocks in an assistant message (anchor candidates for a subagent's sub-timeline)."""
    if not isinstance(message, dict) or message.get("type") != "assistant":
        return []
    content = message.get("content")
    if not isinstance(content, list):
        return []
    ids: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            block_id = block.get("id")
            if isinstance(block_id, str) and block_id:
                ids.append(block_id)
    return ids


def infer_subagent_outcome(
    tool_use_id: str,
    messages: list[dict[str, Any]],
    description: str | None = None,
) -> dict[str, Any] | None:
    """For a subagent whose anchoring tool_use is missing from the main thread, infer its description and terminal
    state from the sub-timeline.

    After a compaction continuation, the main thread starts from the continuation summary; subagents started before
    the summary have no anchor, and so no description from the call arguments and no tool_result. The description
    prefers the ``description`` of the call arguments in the raw payload (passed in by the caller); otherwise it
    takes the first instruction of the sub-timeline; multiple lines are merged into one and then truncated. If the
    last item is an answer that no longer calls tools, it is treated as completed and the conclusion is the answer
    text; if the last item carries an SDK error marker it is treated as failed; otherwise (stopped mid tool call) it
    is treated as stopped.
    """
    conversation = [m for m in messages if m.get("type") in (ENTRY_TYPE_USER, ENTRY_TYPE_ASSISTANT)]
    if not conversation:
        return None
    text = (description or "").strip()
    if not text:
        for message in conversation:
            if message.get("type") != ENTRY_TYPE_USER:
                continue
            text = _blocks_text(normalize_content(message.get("content", ""))).strip()
            if text:
                break
    description = " ".join(text.split())[:_SUBAGENT_DESCRIPTION_MAX_CHARS]

    last = conversation[-1]
    last_blocks = normalize_content(last.get("content", ""))
    summary: str | None = None
    if last.get("type") == ENTRY_TYPE_ASSISTANT and last.get("error") is not None:
        status = "failed"
    elif (
        last.get("type") == ENTRY_TYPE_ASSISTANT
        and not any(block.get("type") == "tool_use" for block in last_blocks)
        and _blocks_text(last_blocks).strip()
    ):
        status = "completed"
        summary = _blocks_text(last_blocks).strip()
    else:
        status = "stopped"
    return {
        "type": ENTRY_TYPE_SYSTEM,
        "subtype": ENTRY_SUBTYPE_SUBAGENT_OUTCOME,
        "tool_use_id": tool_use_id,
        "description": description,
        "task_status": status,
        "summary": summary,
        "uuid": f"subagent-outcome-{tool_use_id}",
        "timestamp": last.get("timestamp") or utc_now_iso(),
    }


def _first_driver_attr(exc: IntegrityError, *attr_names: str) -> Any:
    """Walk the ``__cause__``/``__context__`` chain of ``exc.orig`` to find the first non-None driver-side attribute
    value.

    SQLAlchemy's asyncpg adapter hangs the original driver exception on the cause of the translated exception, and
    both the unique-constraint check and the client_key conflict check need to probe driver-exposed attributes along
    this chain. The explicit ``__cause__`` (``raise ... from ...``) is preferred; when the driver or an intermediate
    layer wraps implicitly (bare ``raise``) it falls back to ``__context__``. Visited exceptions are recorded by
    ``id()`` to defend against an infinite loop if the exception chain itself has a cycle (normal propagation does
    not produce one, but a pathological construction cannot be ruled out).
    """
    err: BaseException | None = exc.orig
    seen: set[int] = set()
    while err is not None and id(err) not in seen:
        seen.add(id(err))
        for name in attr_names:
            value = getattr(err, name, None)
            if value is not None:
                return value
        err = err.__cause__ or err.__context__
    return None


def _is_unique_violation(exc: IntegrityError) -> bool:
    """Detect a unique constraint violation: the error code takes priority (PostgreSQL SQLSTATE / SQLite errorname),
    with a message substring only as a fallback.

    PostgreSQL error messages are localized by the server's lc_messages; in a non-English environment they do not
    contain "duplicate key", and substring matching would misjudge a retryable race as a real error.
    """
    sqlstate = _first_driver_attr(exc, "sqlstate", "pgcode")
    if sqlstate is not None:
        return str(sqlstate) == _PG_UNIQUE_VIOLATION_SQLSTATE
    errorname = _first_driver_attr(exc, "sqlite_errorname")
    if errorname is not None:
        return errorname in _SQLITE_UNIQUE_ERRORNAMES
    msg = str(exc.orig) if exc.orig else str(exc)
    return "UNIQUE" in msg or "duplicate key" in msg


def _is_client_key_violation(exc: IntegrityError) -> bool:
    """Detect whether the conflict is on the client_key unique index: the constraint name takes priority (not
    translated by locale); when the driver does not expose the constraint name, fall back to the error text -- both
    backends' messages include the index/column name.

    The fallback when ``exc.orig`` is None must not match against the full ``str(exc)``: SQLAlchemy's
    ``StatementError`` text includes ``[SQL: INSERT INTO ... client_key ...]``, and the column names of the INSERT
    statement itself contain "client_key", which would make any exception (including seq primary-key contention
    unrelated to client_key) look like a client_key conflict; the part after ``[SQL: ...]`` must be stripped before
    matching.
    """
    constraint = _first_driver_attr(exc, "constraint_name")
    if constraint:
        return "client_key" in str(constraint)
    msg = str(exc.orig) if exc.orig else str(exc).split("[SQL:", 1)[0]
    return "client_key" in msg


class EventLogStore:
    """Event log DB access: monotonic seq allocation (append-only) + idempotency-key duplicate check."""

    def __init__(self, *, session_factory=None, user_id: str = DEFAULT_USER_ID):
        self._session_factory = session_factory or safe_session_factory
        self._user_id = user_id

    async def append(
        self,
        session_id: str,
        entries: list[dict[str, Any]],
        *,
        client_key: str | None = None,
    ) -> list[dict[str, Any]]:
        """Append entries and return the list of authoritative entries with seq.

        seq allocation uses max+1 + retry on primary-key conflict (same pattern as DbSessionStore.append);
        ``client_key`` only matters for a single user entry, and the unique index backs up concurrent retries.
        """
        if not entries:
            return []
        for attempt in range(_MAX_APPEND_RETRY):
            try:
                return await self._append_once(session_id, entries, client_key)
            except IntegrityError as exc:
                unique_violation = _is_unique_violation(exc)
                # When client_key is None this write has no client_key value at all, so it cannot be a client_key
                # unique constraint violation -- even if _is_client_key_violation misjudges via the fallback text
                # match, it is ruled out structurally here so it does not turn off retries for ordinary seq
                # contention.
                client_key_conflict = unique_violation and client_key is not None and _is_client_key_violation(exc)
                if client_key_conflict and client_key is not None:
                    # Concurrent idempotency-key conflict: another request already wrote an entry with the same key;
                    # return its authoritative entry.
                    existing = await self.find_by_client_key(session_id, client_key)
                    if existing is not None:
                        return [existing]
                    raise
                # The table has only two unique constraints (the (session_id, seq) primary key + the client_key unique
                # index); ruling out a client_key conflict is enough to know it is seq contention, without relying on
                # driver/config-dependent error wording (different drivers' DETAIL text for primary-key conflicts does
                # not necessarily contain "seq").
                is_seq_race = unique_violation and not client_key_conflict
                if not is_seq_race or attempt == _MAX_APPEND_RETRY - 1:
                    raise
                delay = random.uniform(0, min(_APPEND_BACKOFF_CAP_S, 0.001 * (2**attempt)))
                await asyncio.sleep(delay)
        raise RuntimeError("unreachable")  # pragma: no cover

    async def _append_once(
        self,
        session_id: str,
        entries: list[dict[str, Any]],
        client_key: str | None,
    ) -> list[dict[str, Any]]:
        now_dt = utc_now()
        async with self._session_factory() as session:
            seq_start_row = await session.execute(
                select(func.coalesce(func.max(AgentSessionEventLogEntry.seq), -1) + 1).where(
                    AgentSessionEventLogEntry.session_id == session_id,
                )
            )
            seq_start = int(seq_start_row.scalar_one())
            enriched: list[dict[str, Any]] = []
            for i, entry in enumerate(entries):
                seq = seq_start + i
                session.add(
                    AgentSessionEventLogEntry(
                        session_id=session_id,
                        seq=seq,
                        entry_type=str(entry.get("type") or ""),
                        payload=entry,
                        client_key=client_key if len(entries) == 1 else None,
                        user_id=self._user_id,
                        created_at=now_dt,
                        updated_at=now_dt,
                    )
                )
                enriched.append({"seq": seq, **entry})
            await session.commit()
        return enriched

    async def append_user_entry(
        self,
        session_id: str,
        entry: dict[str, Any],
        *,
        client_key: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Idempotently append a user entry: a retry with the same idempotency key returns the existing entry and does
        not create a duplicate.

        Returns:
            (authoritative entry, whether newly written)


        Returns:
        """
        if client_key:
            existing = await self.find_by_client_key(session_id, client_key)
            if existing is not None:
                return existing, False
        appended = await self.append(session_id, [entry], client_key=client_key)
        authoritative = appended[0]
        # On an idempotency-key conflict append returns the existing entry; use the uuid to tell whether it was
        # written by this call.
        created = authoritative.get("uuid") == entry.get("uuid")
        return authoritative, created

    async def find_by_client_key(self, session_id: str, client_key: str) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            result = await session.execute(
                select(AgentSessionEventLogEntry.seq, AgentSessionEventLogEntry.payload).where(
                    AgentSessionEventLogEntry.session_id == session_id,
                    AgentSessionEventLogEntry.client_key == client_key,
                )
            )
            row = result.first()
        if row is None:
            return None
        return {"seq": int(row.seq), **row.payload}

    async def find_new_session_by_client_key(self, client_key: str) -> tuple[str, dict[str, Any]] | None:
        """Locate the accepted entry (seq 0) of a new session by idempotency key across sessions; returns (session_id,
        authoritative entry).

        The client_key unique index is partitioned by (session_id, client_key) and does not cover the acceptance of
        a new session whose session_id does not exist yet; when the in-process mapping is lost after a restart / LRU
        eviction, this query is the fallback that lets a retry hit the existing session instead of creating a
        duplicate session. It is limited to seq 0 because only a new session's first user entry lands there;
        idempotency keys of regular messages do not take part in the match.
        """
        async with self._session_factory() as session:
            result = await session.execute(
                select(
                    AgentSessionEventLogEntry.session_id,
                    AgentSessionEventLogEntry.seq,
                    AgentSessionEventLogEntry.payload,
                )
                .where(
                    AgentSessionEventLogEntry.client_key == client_key,
                    AgentSessionEventLogEntry.seq == 0,
                )
                .order_by(AgentSessionEventLogEntry.created_at)
                .limit(1)
            )
            row = result.first()
        if row is None:
            return None
        return str(row.session_id), {"seq": int(row.seq), **row.payload}

    async def list_after(self, session_id: str, after_seq: int = -1) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            result = await session.execute(
                select(AgentSessionEventLogEntry.seq, AgentSessionEventLogEntry.payload)
                .where(
                    AgentSessionEventLogEntry.session_id == session_id,
                    AgentSessionEventLogEntry.seq > after_seq,
                )
                .order_by(AgentSessionEventLogEntry.seq)
            )
            rows = result.all()
        return [{"seq": int(row.seq), **row.payload} for row in rows]

    async def record_user_message_link(
        self,
        session_id: str,
        user_entry_uuid: str,
        sdk_entry_uuid: str,
    ) -> None:
        """Record the identity mapping between a user message entry and an SDK transcript entry (idempotent).

        Recording the same entry again (a replay copy processed twice) does not create a second row and does not
        rewrite the existing mapping: once a transcript entry's identity is determined it never changes, and the
        first write is authoritative.
        """
        now_dt = utc_now()
        try:
            async with self._session_factory() as session:
                session.add(
                    AgentSessionUserMessageLink(
                        session_id=session_id,
                        user_entry_uuid=user_entry_uuid,
                        sdk_entry_uuid=sdk_entry_uuid,
                        user_id=self._user_id,
                        created_at=now_dt,
                        updated_at=now_dt,
                    )
                )
                await session.commit()
        except IntegrityError as exc:
            if not _is_unique_violation(exc):
                raise

    async def find_user_message_link(self, session_id: str, user_entry_uuid: str) -> str | None:
        """Look up the SDK transcript entry uuid from an event log user entry uuid; return None if there is no mapping."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(AgentSessionUserMessageLink.sdk_entry_uuid).where(
                    AgentSessionUserMessageLink.session_id == session_id,
                    AgentSessionUserMessageLink.user_entry_uuid == user_entry_uuid,
                )
            )
            row = result.first()
        return str(row.sdk_entry_uuid) if row is not None else None

    async def delete_session(self, session_id: str) -> None:
        async with self._session_factory() as session:
            await session.execute(
                sa_delete(AgentSessionEventLogEntry).where(AgentSessionEventLogEntry.session_id == session_id)
            )
            await session.execute(
                sa_delete(AgentSessionUserMessageLink).where(AgentSessionUserMessageLink.session_id == session_id)
            )
            await session.commit()

    async def has_entries(self, session_id: str) -> bool:
        async with self._session_factory() as session:
            result = await session.execute(select(exists().where(AgentSessionEventLogEntry.session_id == session_id)))
            return bool(result.scalar())

    async def last_entry(self, session_id: str) -> dict[str, Any] | None:
        """The last entry (used by the write-point check for adjacent interrupt deduplication)."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(AgentSessionEventLogEntry.seq, AgentSessionEventLogEntry.payload)
                .where(AgentSessionEventLogEntry.session_id == session_id)
                .order_by(AgentSessionEventLogEntry.seq.desc())
                .limit(1)
            )
            row = result.first()
        if row is None:
            return None
        return {"seq": int(row.seq), **row.payload}


class TranscriptReader(Protocol):
    """Minimal interface for reading transcripts during lazy generation (satisfied by SdkTranscriptAdapter)."""

    async def read_raw_messages(
        self,
        sdk_session_id: str | None,
        project_cwd: Path | str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def read_subagent_timelines(
        self,
        sdk_session_id: str | None,
        project_cwd: Path | str | None = None,
    ) -> dict[str, list[dict[str, Any]]]: ...

    async def read_subagent_descriptions(
        self,
        sdk_session_id: str | None,
        project_cwd: Path | str | None,
        tool_use_ids: Collection[str],
    ) -> dict[str, str]: ...


class EventLogService:
    """Event log read entry point: lazy generation + cursor listing."""

    def __init__(self, store: EventLogStore, transcript_adapter: TranscriptReader):
        self._store = store
        self._adapter = transcript_adapter
        # One lazy-generation lock per session: reclaimed automatically when no coroutine holds/waits on it, so locks
        # of empty sessions do not linger in memory
        self._backfill_locks = KeyedLocks()

    @property
    def store(self) -> EventLogStore:
        return self._store

    async def ensure_backfilled(self, session_id: str, project_cwd: Path | str | None) -> None:
        """Rebuild the log by replay on first access for old sessions that only have a transcript.

        Merges the transcript's subagent subpaths: sub-timeline entries carry the parent_tool_use_id tag and are
        inserted after the main-thread entry carrying the matching Task tool_use; within a subgroup they keep their
        own order, so no global sort is needed.
        """
        if await self._store.has_entries(session_id):
            return
        lock = self._backfill_locks.lock_for(session_id)
        async with lock:
            if await self._store.has_entries(session_id):
                return
            raw_messages = await self._adapter.read_raw_messages(session_id, project_cwd)
            try:
                subagent_groups = await self._adapter.read_subagent_timelines(session_id, project_cwd)
            except Exception:
                logger.exception("Failed to read subagent sub-timeline, skipping merge session_id=%s", session_id)
                subagent_groups = {}
            # A historical transcript only rebuilds the existing timeline; ADR 0052 explicitly forbids inferring and
            # adding failure events from it. Failure finalization only happens at the live write point.
            normalizer = SdkMessageNormalizer(capture_failures=False)
            entries: list[dict[str, Any]] = []
            project_name = Path(project_cwd).name if project_cwd is not None else None

            def _consume(message: dict[str, Any], parent_tool_use_id: str | None = None) -> None:
                if parent_tool_use_id:
                    message = {**message, "parent_tool_use_id": parent_tool_use_id}
                try:
                    for entry in normalizer.normalize(
                        message,
                        project_name=project_name,
                        session_id=session_id,
                    ):
                        # Adjacent interrupt echoes (SDK echo + race copy) are collapsed into one, matching the
                        # tail-check deduplication semantics of the live write point.
                        if is_interrupt_entry(entry) and entries and is_interrupt_entry(entries[-1]):
                            continue
                        entries.append(entry)
                except Exception:
                    # Fault tolerance: historical transcripts evolve across versions, and a single dirty record should
                    # not make lazy generation of an entire old session's history fail.
                    logger.exception("Failed to normalize history message, skipping it session_id=%s", session_id)

            for message in raw_messages:
                _consume(message)
                for tool_use_id in _assistant_tool_use_ids(message):
                    for sub_message in subagent_groups.pop(tool_use_id, []):
                        _consume(sub_message, tool_use_id)
            # Leftover groups whose anchoring tool_use is missing from the main thread (common after compaction
            # continuation) still go fully into the log: the frontend groups by parent and shows them as standalone
            # cards when there is no anchor, so no sub-timeline data is lost. Each group ends with an inferred
            # description and terminal state, which the card displays instead of always showing "stopped".
            descriptions: dict[str, str] = {}
            if subagent_groups:
                try:
                    descriptions = await self._adapter.read_subagent_descriptions(
                        session_id, project_cwd, list(subagent_groups)
                    )
                except Exception:
                    logger.exception("Failed to read subagent call description, inferring from the sub-timeline session_id=%s", session_id)
            for tool_use_id, group in subagent_groups.items():
                for sub_message in group:
                    _consume(sub_message, tool_use_id)
                outcome = infer_subagent_outcome(tool_use_id, group, descriptions.get(tool_use_id))
                if outcome is not None:
                    entries.append(outcome)
            if entries:
                await self._store.append(session_id, entries)
                # Clear the lock reference only after the write succeeds: from then on has_entries is always true, so
                # both waiters on the old lock and latecomers creating a new lock short-circuit at the second check.
                # With an empty transcript the lock is kept, otherwise a latecomer's setdefault would create a new
                # lock and replay concurrently with the old lock's waiters, filling entries twice.
                self._backfill_locks.discard(session_id)

    async def list_entries(
        self,
        session_id: str,
        project_cwd: Path | str | None,
        *,
        after_seq: int = -1,
    ) -> list[dict[str, Any]]:
        await self.ensure_backfilled(session_id, project_cwd)
        return await self._store.list_after(session_id, after_seq)

    async def resolve_user_message_anchor(
        self,
        session_id: str,
        entry_uuid: str,
        project_cwd: Path | str | None,
    ) -> str | None:
        """Resolve a user entry uuid in the event log into an entry uuid in the transcript domain.

        Two stages: the identity mapping table first, falling back to identity on a miss. The mapping table is the
        only path for the active route -- the ``user-<hex>`` minted at POST acceptance comes before the SDK assigns
        a uuid, so the two domains naturally have different names and can only be matched via the mapping. For other
        entries the uuids of the two domains are the same anyway: during lazy generation user entries take the
        transcript entry's uuid directly, and prefix-fork copying keeps the uuid unchanged, so it also holds for
        branches of branches.

        The fallback only accepts plain main-thread user entries (no subtype, no parent_tool_use_id): the uuids of
        question answers, tool_results, skill injections and similar entries are derived or finalized artifacts and
        are meaningless as anchors. The returned uuid is not checked for existence in the transcript -- an
        active-path entry whose mapping is missing reaches here and returns a uuid the transcript does not have, and
        the prefix fork then fails loud when slicing instead of silently slicing somewhere else.
        """
        linked = await self._store.find_user_message_link(session_id, entry_uuid)
        if linked is not None:
            return linked
        await self.ensure_backfilled(session_id, project_cwd)
        for entry in await self._store.list_after(session_id):
            if entry.get("uuid") != entry_uuid:
                continue
            if entry.get("type") != ENTRY_TYPE_USER or entry.get("subtype") or entry.get("parent_tool_use_id"):
                return None
            return entry_uuid
        return None
