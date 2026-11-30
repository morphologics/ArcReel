"""Prefix fork: copy the part of a session transcript before the anchor under a new session_id.

"Feeding an assembled prefix to SDK resume" is an unofficial usage; its risks and knowledge are contained in this module
(see ``docs/adr/0058``). It only depends on the SessionStore protocol's ``load`` / ``append`` / ``list_subkeys`` and
doesn't touch SQL -- seq allocation and summary fold are maintained by the store itself.

Entry uuids are kept as is: both the unique index and the SDK materialization directory are scoped by session_id, so
the same uuid across sessions never collides; the parentUuid chain, sidechain independent graphs and cross-references
need no remapping.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from claude_agent_sdk import SessionKey, SessionListSubkeysKey, SessionStoreEntry

SUBAGENT_SUBPATH_ROOT = "subagents/"
SUBAGENT_LEAF_PREFIX = "agent-"

# Conversation entry types: a prefix containing none of them is treated as empty. Transcripts often start with
# non-conversation metadata lines like file-history-snapshot, so a non-zero line count does not mean there is a conversation.
_CONVERSATION_ENTRY_TYPES = frozenset({"user", "assistant"})


class InvalidAnchorError(ValueError):
    """The anchor is not a user message on the original session's main timeline."""


class SessionStoreLike(Protocol):
    """The subset of SessionStore used by this module."""

    async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None: ...

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None: ...

    async def list_subkeys(self, key: SessionListSubkeysKey) -> list[str]: ...

    async def delete(self, key: SessionKey) -> None: ...


@dataclass(frozen=True, slots=True)
class PrefixCopyResult:
    """Copy result. ``entries_copied == 0`` means an empty prefix; the new session has no transcript to resume."""

    entries_copied: int
    subagent_subpaths: tuple[str, ...]


async def copy_session_prefix(
    store: SessionStoreLike,
    *,
    project_key: str,
    session_id: str,
    anchor_uuid: str,
    new_session_id: str,
) -> PrefixCopyResult:
    """Copy the entries of ``session_id`` before the anchor under ``new_session_id``.

    ``anchor_uuid`` points to a user message on the original session's main timeline; the slice does **not** include
    that message itself -- the semantics are "go back to before this message was sent". Since the anchor is fixed at a
    user message boundary, the previous turn is always fully closed, which guarantees tool_use / tool_result pairing and
    the integrity of subagent sub-timelines.

    Subagent sub-timelines hit by the prefix come along whole: agent ids are collected from ``toolUseResult.agentId``
    of tool_results in the prefix and the corresponding subpaths are copied in full. Subpaths are matched by the last
    segment ``agent-<id>``, as the SDK itself does -- it may be ``subagents/agent-<id>`` or nested under
    ``subagents/workflows/<runId>/``.
    """
    main_entries = await store.load({"project_key": project_key, "session_id": session_id}) or []
    prefix = _prefix_before_anchor(main_entries, anchor_uuid)

    if not any(_entry_type(entry) in _CONVERSATION_ENTRY_TYPES for entry in prefix):
        return PrefixCopyResult(entries_copied=0, subagent_subpaths=())

    origin = {"sessionId": session_id, "messageUuid": anchor_uuid}
    rebound = [_rebind(entry, new_session_id=new_session_id, origin=origin) for entry in prefix]
    # Re-stamp the timestamp of the last entry: the SDK's own fork does the same, for leaf-node detection on resume.
    rebound[-1] = {**rebound[-1], "timestamp": _now_iso()}

    await store.append({"project_key": project_key, "session_id": new_session_id}, rebound)
    copied = len(rebound)

    carried: list[str] = []
    wanted = {f"{SUBAGENT_LEAF_PREFIX}{agent_id}" for agent_id in _prefix_agent_ids(prefix)}
    if wanted:
        for subpath in await store.list_subkeys({"project_key": project_key, "session_id": session_id}):
            if not _matches_subagent(subpath, wanted):
                continue
            sub_entries = await store.load({"project_key": project_key, "session_id": session_id, "subpath": subpath})
            if not sub_entries:
                continue
            await store.append(
                {"project_key": project_key, "session_id": new_session_id, "subpath": subpath},
                [_rebind(entry, new_session_id=new_session_id, origin=origin) for entry in sub_entries],
            )
            carried.append(subpath)
            copied += len(sub_entries)

    return PrefixCopyResult(entries_copied=copied, subagent_subpaths=tuple(carried))


def _prefix_before_anchor(entries: list[SessionStoreEntry], anchor_uuid: str) -> list[SessionStoreEntry]:
    for index, entry in enumerate(entries):
        if entry.get("uuid") != anchor_uuid:
            continue
        if _entry_type(entry) != "user":
            raise InvalidAnchorError(f"anchor {anchor_uuid} is a {_entry_type(entry)!r} entry, not a user message")
        if _carries_tool_result(entry):
            # The transcript also writes tool receipts as type:"user" entries, and those with mixed-in text can't be told apart from
            # real user messages by entry type. Using one as the anchor would leave the paired tool_use dangling at the end of the
            # prefix, so it is rejected as an invalid anchor.
            raise InvalidAnchorError(f"anchor {anchor_uuid} carries tool results, not a plain user message")
        return entries[:index]
    raise InvalidAnchorError(f"anchor {anchor_uuid} is not on the main timeline of session")


def _carries_tool_result(entry: SessionStoreEntry) -> bool:
    message = entry.get("message")
    if not isinstance(message, dict):
        return False
    content = message.get("content")
    if not isinstance(content, list):
        return False
    return any(isinstance(block, dict) and block.get("type") == "tool_result" for block in content)


def _matches_subagent(subpath: str, wanted_leaves: set[str]) -> bool:
    return subpath.startswith(SUBAGENT_SUBPATH_ROOT) and subpath.rsplit("/", 1)[-1] in wanted_leaves


def _prefix_agent_ids(prefix: list[SessionStoreEntry]) -> set[str]:
    agent_ids: set[str] = set()
    for entry in prefix:
        tool_use_result = entry.get("toolUseResult")
        if not isinstance(tool_use_result, dict):
            continue
        agent_id = tool_use_result.get("agentId")
        if isinstance(agent_id, str) and agent_id:
            agent_ids.add(agent_id)
    return agent_ids


def _rebind(entry: SessionStoreEntry, *, new_session_id: str, origin: dict[str, str]) -> SessionStoreEntry:
    """Rewrite entry ownership.

    ``sessionId`` is only rewritten when the original entry has it; ``forkedFrom`` is only added on transcript lines --
    ``agent_metadata`` entries in subagent subpaths are written by the SDK verbatim as .meta.json sidecar files, and
    extra fields would end up there too.
    """
    rebound = entry.copy()
    if "sessionId" in rebound:
        rebound["sessionId"] = new_session_id
    if entry.get("uuid"):
        # SessionStoreEntry only declares type/uuid/timestamp; the transcript's other fields pass through as is per SDK convention, and a TypedDict can't declare such extension keys
        rebound["forkedFrom"] = origin  # pyright: ignore[reportGeneralTypeIssues]  # SessionStoreEntry 只声明 type/uuid/timestamp，transcript 的其余字段按 SDK 约定原样透传，TypedDict 无法声明这类扩展键
    return rebound


# The type of historical payloads is not guaranteed to be a string; treat it as object when reading.
def _entry_type(entry: Mapping[str, object]) -> str:
    entry_type = entry.get("type")
    return entry_type if isinstance(entry_type, str) else ""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")
