"""Branch session service: the single entry point for message rewriting (see ``docs/adr/0058``).

Given the original session and an anchor (a user message in that session), copy the transcript prefix before the
anchor under a new session_id, mark the original session superseded and record a pointer to the new session. The
caller only gets a new session_id ready to take the first input, unaware of how the prefix was assembled.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from lib.agent.agent_session_store import make_project_key
from lib.agent.agent_session_store.prefix_fork import InvalidAnchorError, SessionStoreLike, copy_session_prefix
from server.agent_runtime.event_log import EventLogService
from server.agent_runtime.session_store import SessionMetaStore

logger = logging.getLogger(__name__)


class SessionBranchError(RuntimeError):
    """The branch session could not be created."""


class BranchAnchorError(SessionBranchError):
    """The anchor is not a forkable user message in this session.

    Kept separate from the other failures because it is a bad request the caller can correct: the event log cannot
    resolve the anchor, or the resolved uuid is not found in the transcript / carries a tool_result and is refused
    by slicing.
    """


@dataclass(frozen=True, slots=True)
class BranchedSession:
    """Branch result: a prepared new session waiting for its first input.

    When ``resumable`` is true the prefix is persisted, start with ``resume=session_id``; when false the prefix is
    empty (the first message was rewritten) and the new session is a brand-new session, started with ``session_id=``
    presetting that id -- in both paths this field is the session identity.
    """

    session_id: str
    resumable: bool


class SessionBranchService:
    """Collapse "fork at a given user message" into a single call."""

    def __init__(
        self,
        *,
        store: SessionStoreLike | None,
        meta_store: SessionMetaStore,
        event_log: EventLogService,
        resolve_project_cwd: Callable[[str], Path | None],
    ) -> None:
        self._store = store
        self._meta_store = meta_store
        self._event_log = event_log
        self._resolve_project_cwd = resolve_project_cwd

    async def branch(self, session_id: str, anchor_user_entry_uuid: str) -> BranchedSession:
        """Fork ``session_id`` at ``anchor_user_entry_uuid`` and return the new session.

        ``anchor_user_entry_uuid`` is the uuid of that user entry in the event log, resolved from the event log into
        a transcript-domain anchor; if it cannot be resolved it is refused -- the anchor must be a user message of
        this session itself. This service is unaware of the difference between the two uuid domains.
        """
        store = self._store
        if store is None:
            raise SessionBranchError(
                "session branching requires the DB transcript store (ARCREEL_SDK_SESSION_STORE=db)"
            )

        meta = await self._meta_store.get(session_id)
        if meta is None:
            raise SessionBranchError(f"session {session_id} not found")

        project_cwd = await asyncio.to_thread(self._resolve_project_cwd, meta.project_name)
        if project_cwd is None:
            raise SessionBranchError(f"project {meta.project_name} of session {session_id} is unavailable")

        anchor_uuid = await self._event_log.resolve_user_message_anchor(session_id, anchor_user_entry_uuid, project_cwd)
        if anchor_uuid is None:
            raise BranchAnchorError(f"anchor {anchor_user_entry_uuid} is not a user message of session {session_id}")

        # The SDK uses session_id as a path component and checks the UUID shape; a non-UUID is silently treated as no
        # such session, so the new id must be a canonical uuid4 string.
        new_session_id = str(uuid4())
        project_key = make_project_key(project_cwd)
        # From here until the pointer is written is one transition that either holds entirely or is rolled back
        # entirely: each store append commits on its own, a failure midway leaves half a transcript, and transcript
        # rows are visible to the store's session enumeration without depending on the metadata row.
        try:
            copied = await copy_session_prefix(
                store,
                project_key=project_key,
                session_id=session_id,
                anchor_uuid=anchor_uuid,
                new_session_id=new_session_id,
            )
            # Create the new session row before writing the pointer, so the pointer always points to an existing
            # session. The fork lineage is persisted with the row: it is an immutable fact at branch time, the inverse
            # of "who superseded the original session" expressed by superseded_by; the latter can be rewritten by a
            # deletion takeover, the former cannot.
            await self._meta_store.create(
                meta.project_name,
                new_session_id,
                fork_parent_session_id=session_id,
                fork_anchor_uuid=anchor_uuid,
                credential_id=meta.credential_id,
                model=meta.model,
                reasoning_effort=meta.reasoning_effort,
            )
            if not await self._meta_store.mark_superseded(session_id, new_session_id):
                raise SessionBranchError(f"session {session_id} has already been superseded by another branch")
        except InvalidAnchorError as exc:
            raise BranchAnchorError(
                f"anchor {anchor_user_entry_uuid} is not a user message of session {session_id}: {exc}"
            ) from exc
        except BaseException:
            await self._discard(store, project_key, session_id, new_session_id)
            raise

        logger.info(
            "branch session: origin=%s new=%s entries=%d subagents=%d",
            session_id,
            new_session_id,
            copied.entries_copied,
            len(copied.subagent_subpaths),
        )
        return BranchedSession(session_id=new_session_id, resumable=copied.entries_copied > 0)

    async def discard(self, origin_session_id: str, new_session_id: str) -> None:
        """Roll back a published branch so the original session can be rewritten again.

        Used by the orchestration layer to clean up when "the branch is built but the rewritten message failed to
        dispatch": that step failing means the whole rewrite failed, and the branch should not remain -- if the
        original session's superseded pointer is not withdrawn, the user can never rewrite it again, and the idle
        new session would replace it in the session list.
        """
        store = self._store
        if store is None:
            return
        meta = await self._meta_store.get(new_session_id)
        project_cwd = (
            await asyncio.to_thread(self._resolve_project_cwd, meta.project_name) if meta is not None else None
        )
        project_key = make_project_key(project_cwd) if project_cwd is not None else None
        await self._discard(store, project_key, origin_session_id, new_session_id)

    async def _discard(
        self, store: SessionStoreLike, project_key: str | None, origin_session_id: str, new_session_id: str
    ) -> None:
        """Roll back a half-built branch: clear the original session's pointer and the new session's transcript and
        metadata row.

        Failures of the cleanup itself are only logged and do not mask the original error that triggered the
        rollback. Withdraw the pointer before deleting data: if the pointer was already persisted (e.g. cancelled
        right after commit), keeping it would make the original session point to a session about to disappear, and
        it would vanish from the session list itself.
        """
        try:
            await self._meta_store.clear_superseded(origin_session_id, new_session_id)
        except Exception:
            logger.exception("failed to discard superseded pointer of session %s", origin_session_id)
        if project_key is None:
            # The metadata row is gone, so the project_key the transcript belongs to cannot be located; the remaining
            # rows become orphaned data and can only be traced through the log.
            logger.warning("cannot locate transcript of incomplete branch %s: project key unresolved", new_session_id)
        else:
            try:
                await store.delete({"project_key": project_key, "session_id": new_session_id})
            except Exception:
                logger.exception("failed to discard transcript of incomplete branch %s", new_session_id)
        try:
            await self._meta_store.delete(new_session_id)
        except Exception:
            logger.exception("failed to discard metadata of incomplete branch %s", new_session_id)
