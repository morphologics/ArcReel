"""
Assistant service orchestration using ClaudeSDKClient.
"""

import asyncio
import copy
import logging
import os
from collections import OrderedDict
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from claude_agent_sdk import (
    delete_session as sdk_delete_session,
)
from claude_agent_sdk import (
    delete_session_via_store,
    list_sessions_from_store,
)
from claude_agent_sdk import (
    list_sessions as sdk_list_sessions,
)

if TYPE_CHECKING:
    from server.routers.assistant import ImageAttachment

logger = logging.getLogger(__name__)

from fastapi import Request
from fastapi.sse import ServerSentEvent

from lib.agent.agent_profile import agent_profile_dir
from lib.agent.profile_frontmatter import FrontmatterError, parse_profile_metadata
from lib.agent.profile_manifest import VALID_CONTENT_MODES
from lib.agent.session_config import (
    AgentSessionConfig,
    MissingAgentCredentialError,
    evaluate_agent_model_capability,
    resolve_agent_session_defaults,
    resolve_switch_target,
)
from lib.config.repository import SystemSettingRepository
from lib.db.repositories.agent_credential_repo import AgentCredentialRepository
from lib.i18n import DEFAULT_LOCALE
from lib.infra.async_thread import run_sync_transaction
from lib.infra.data_root_layout import DataRootLayout
from lib.project.project_manager import ProjectManager
from server.agent_runtime.event_log import (
    EventLogService,
    EventLogStore,
    build_failure_entry,
    build_user_entry,
)
from server.agent_runtime.keyed_locks import KeyedLocks
from server.agent_runtime.models import (
    ContextUsageSnapshot,
    Heartbeat,
    LiveMessage,
    SessionMeta,
    SessionStatus,
    SubscriptionReady,
    WithdrawalIntent,
)
from server.agent_runtime.sdk_transcript_adapter import SdkTranscriptAdapter
from server.agent_runtime.session_branch import (
    BranchAnchorError,
    BranchedSession,
    SessionBranchError,
    SessionBranchService,
)
from server.agent_runtime.session_manager import SessionBusyError, SessionManager
from server.agent_runtime.session_store import SessionMetaStore


class MessageRewriteError(RuntimeError):
    """The message rewrite cannot proceed."""


class RewriteAnchorError(MessageRewriteError):
    """The anchor is not a user message in this session."""


class PendingQuestionError(MessageRewriteError):
    """The session has a pending question card; questions take priority."""


class QueuedMessagesPendingError(MessageRewriteError):
    """The session still has queued messages that have not entered the conversation: if forked now, they would keep
    running in the superseded original session.
    """


class SessionSupersededError(MessageRewriteError):
    """The session has been superseded by a rewrite; the rewrite entry point is only open to the current branch."""


class RewriteUnavailableError(MessageRewriteError):
    """Rewriting is not possible in the current deployment (transcript mirroring is not enabled)."""


class InterruptSettleTimeoutError(MessageRewriteError):
    """Timed out waiting for the running turn to be interrupted to a terminal state."""


class AssistantService:
    def __init__(self, project_root: Path):
        self.project_root = Path(project_root)
        self.layout = DataRootLayout.current()
        self.data_root = self.layout.root

        self.pm = ProjectManager(self.data_root)
        self.meta_store = SessionMetaStore()
        # Session event log: the single read source of the UI timeline. The store shares the same instance with
        # SessionManager, so the live write point (entry pipeline) and the read side (REST / SSE / lazy generation)
        # use the same table.
        self.event_log_store = EventLogStore()
        self.session_manager = SessionManager(
            project_root=self.project_root,
            meta_store=self.meta_store,
            data_root=self.data_root,
            event_log_store=self.event_log_store,
        )
        # Shared with SessionManager (lazy-cached there) so reads via the
        # adapter and writes via SDK options use the same per-user namespace.
        # None when ARCREEL_SDK_SESSION_STORE=off.
        self._session_store = self.session_manager._build_session_store()
        self.transcript_adapter = SdkTranscriptAdapter(store=self._session_store)
        self.event_log = EventLogService(self.event_log_store, self.transcript_adapter)
        self.session_branch = SessionBranchService(
            store=self._session_store,
            meta_store=self.meta_store,
            event_log=self.event_log,
            resolve_project_cwd=self._resolve_project_cwd_safe,
        )
        self._startup_lock = asyncio.Lock()
        self._startup_done = False
        # Idempotency mapping for new sessions: the client_key unique index is partitioned by (session_id, client_key)
        # and does not cover acceptance of a new session whose session_id does not exist yet -- a retry after a lost
        # response that goes down the new-session branch again would create a duplicate session and execute the same
        # prompt twice. The in-process LRU is the fast path; after a restart / eviction the event log's cross-session
        # query is the fallback (_find_accepted_new_session).
        self._new_session_client_keys: OrderedDict[str, str] = OrderedDict()
        self._new_session_client_keys_max = 256
        # Concurrent new-session requests with the same client_key are serialized here, to avoid creating duplicate
        # sessions in the in-flight window
        self._new_session_locks = KeyedLocks()
        # Concurrent rewrite requests for the same (original session, client_key) are serialized here: the fork's
        # idempotency pre-check reads the original session's superseded pointer, and without serializing the in-flight
        # window would let two requests each fork once.
        self._rewrite_locks = KeyedLocks()
        # Message acceptance lock for existing sessions: send and rewrite are mutually exclusive. A rewrite holds it
        # from the queue check until the branch is published; a send arriving meanwhile waits until it ends, sees the
        # original session has been superseded, and does not get queued into a session about to be superseded.
        self._admission_locks = KeyedLocks()
        self.stream_heartbeat_seconds = int(os.environ.get("ASSISTANT_STREAM_HEARTBEAT_SECONDS", "20"))

    async def startup(self, *, in_docker: bool = False, sandbox_enabled: bool = True) -> None:
        """Run async initialization (must be called from event loop).

        With ``sandbox_enabled=False`` the SDK SandboxSettings are turned off and Bash tool calls switch to the code
        allowlist path (see ``SessionManager.configure_sandbox_runtime``). The default ``True`` keeps macOS / Linux
        behavior unchanged.

        Run async initialization (must be called from event loop).
        """
        if self._startup_done:
            return
        async with self._startup_lock:
            if self._startup_done:
                return
            self.session_manager.configure_sandbox_runtime(
                in_docker=bool(in_docker),
                sandbox_enabled=bool(sandbox_enabled),
            )
            await self._interrupt_stale_running_sessions()
            self._startup_done = True

    async def _interrupt_stale_running_sessions(self) -> None:
        """On service restart, stale running sessions cannot safely resume."""
        interrupted_count = await self.meta_store.interrupt_running_sessions()
        if interrupted_count > 0:
            logger.warning(
                "Interrupted leftover running sessions at service startup count=%s",
                interrupted_count,
            )

    def _db_session_factory(self):
        return getattr(self.meta_store, "_session_factory", None)

    async def _ensure_session_config_initialized(self, meta: SessionMeta) -> SessionMeta:
        """An old session without the configuration fields is initialised once, on its first resume, from the currently resolvable defaults; the new-session defaults are not written back."""
        if meta.credential_id is not None or meta.model is not None or meta.reasoning_effort is not None:
            return meta
        factory = self._db_session_factory()
        if factory is None or not hasattr(self.meta_store, "update_config"):
            return meta
        sessions_map = getattr(self.session_manager, "sessions", None)
        resident = sessions_map.get(meta.id) if isinstance(sessions_map, dict) else None
        if resident is not None and (
            getattr(resident, "status", None) == "running"
            or getattr(resident, "queued_messages", None)
            or getattr(resident, "pending_questions", None)
        ):
            return meta
        async with factory() as db:
            defaults, _cap, _cred = await resolve_agent_session_defaults(db)
        if defaults.is_uninitialized:
            return meta
        updated = await self.meta_store.update_config(
            meta.id,
            credential_id=defaults.credential_id,
            model=defaults.model,
            reasoning_effort=defaults.reasoning_effort,
            clear_context_usage=True,
            only_if_uninitialized=True,
        )
        if not updated:
            return await self.meta_store.get(meta.id) or meta
        resident = sessions_map.get(meta.id) if isinstance(sessions_map, dict) else None
        if (
            resident is not None
            and getattr(resident, "status", None) != "running"
            and not getattr(resident, "queued_messages", None)
            and not getattr(resident, "pending_questions", None)
            and (
                getattr(resident, "credential_id", None) != defaults.credential_id
                or getattr(resident, "model", None) != defaults.model
                or getattr(resident, "reasoning_effort", None) != defaults.reasoning_effort
            )
        ):
            await self.session_manager.close_session(meta.id, reason="session config initialized")
        return meta.model_copy(
            update={
                "credential_id": defaults.credential_id,
                "model": defaults.model,
                "reasoning_effort": defaults.reasoning_effort,
                "context_usage": None,
            }
        )

    async def _require_session_credential_exists(self, meta: SessionMeta) -> None:
        """If the session is bound to a credential that has been deleted, block sending at once and ask the user to choose again."""
        if meta.credential_id is None:
            return
        factory = self._db_session_factory()
        if factory is None:
            return
        async with factory() as db:
            cred = await AgentCredentialRepository(db).get(meta.credential_id)
        if cred is None:
            raise MissingAgentCredentialError(meta.credential_id)

    async def _enrich_sessions(self, sessions: list[SessionMeta]) -> list[SessionMeta]:
        if not sessions:
            return sessions
        factory = self._db_session_factory()
        if factory is None:
            return sessions
        async with factory() as db:
            creds = {c.id: c for c in await AgentCredentialRepository(db).list_for_user()}
            settings = await SystemSettingRepository(db).get_all()
        enriched: list[SessionMeta] = []
        for meta in sessions:
            cred = creds.get(meta.credential_id) if meta.credential_id is not None else None
            missing = meta.credential_id is not None and cred is None
            cap = evaluate_agent_model_capability(None if missing else cred, None if missing else meta.model, settings)
            enriched.append(
                meta.model_copy(
                    update={
                        "credential_missing": missing,
                        "reasoning_efforts_known": False if missing else cap.reasoning_efforts_known,
                        "allowed_reasoning_efforts": list(cap.allowed_reasoning_efforts),
                        "hide_reasoning_effort": False if missing else cap.hide_reasoning_effort,
                    }
                )
            )
        return enriched

    async def list_sessions(
        self,
        project_name: str | None = None,
        status: SessionStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[SessionMeta]:
        """List sessions, injecting SDK summary as title when available."""
        sessions = await self.meta_store.list(project_name=project_name, status=status, limit=limit, offset=offset)
        if not sessions or not project_name:
            return await self._enrich_sessions(sessions)

        project_cwd = str(self.layout.projects_dir / project_name)
        sdk_sessions: list[Any] = []

        if self._session_store is not None and list_sessions_from_store is not None:
            try:
                sdk_sessions = await list_sessions_from_store(self._session_store, directory=project_cwd)
            except Exception:
                logger.warning(
                    "SDK list_sessions_from_store failed, titles will be empty",
                    exc_info=True,
                )
                return await self._enrich_sessions(sessions)
        elif sdk_list_sessions is not None:
            try:
                sdk_sessions = await asyncio.to_thread(
                    sdk_list_sessions, directory=project_cwd, include_worktrees=False
                )
            except Exception:
                logger.warning("SDK list_sessions failed, titles will be empty", exc_info=True)
                return await self._enrich_sessions(sessions)
        else:
            return await self._enrich_sessions(sessions)

        summary_map = {s.session_id: s.summary for s in sdk_sessions}
        titled = [s.model_copy(update={"title": summary_map.get(s.id, s.title)}) for s in sessions]
        return await self._enrich_sessions(titled)

    async def get_session(self, session_id: str) -> SessionMeta | None:
        """Get session by ID."""
        meta = await self.meta_store.get(session_id)
        if meta is None:
            return None
        if meta.credential_id is None and meta.model is None and meta.reasoning_effort is None:
            async with self._admission_locks.lock_for(session_id):
                meta = await self.meta_store.get(session_id)
                if meta is None:
                    return None
                meta = await self._ensure_session_config_initialized(meta)
        if session_id in self.session_manager.sessions:
            # Update status from live session
            managed = self.session_manager.sessions[session_id]
            meta = meta.model_copy(update={"status": managed.status})
        return (await self._enrich_sessions([meta]))[0]

    async def delete_session(self, session_id: str) -> bool:
        """Delete session and cleanup."""
        if session_id in self.session_manager.sessions:
            await self.session_manager.close_session(
                session_id,
                reason="session deleted",
            )

        if self._session_store is not None and delete_session_via_store is not None:
            # SDK derives project_key from `directory`; without it the key is
            # computed from server cwd and never matches inserted rows, so the
            # delete becomes a silent no-op. Resolve project cwd from meta.
            meta = await self.meta_store.get(session_id)
            project_cwd = str(self.layout.projects_dir / meta.project_name) if meta else None
            try:
                await delete_session_via_store(self._session_store, session_id, directory=project_cwd)
            except Exception:
                logger.warning(
                    "delete_session_via_store failed for %s",
                    session_id,
                    exc_info=True,
                )
        elif sdk_delete_session is not None:
            try:
                await run_sync_transaction(sdk_delete_session, session_id)
            except Exception:
                logger.warning("sdk delete_session failed for %s", session_id, exc_info=True)

        try:
            await self.event_log_store.delete_session(session_id)
        except Exception:
            logger.warning("Failed to delete session event log session_id=%s", session_id, exc_info=True)

        deleted = await self.meta_store.delete(session_id)
        async with self._admission_locks.lock_for(session_id):
            self.session_manager.forget_config_revision(session_id)
        return deleted

    def _prepare_content(
        self,
        content: str,
        images: list["ImageAttachment"] | None = None,
    ) -> str | list[dict[str, Any]]:
        """Message content sent to the CLI: a string for plain text; with images, a list with image blocks first and
        the text block after.
        """
        text = content.strip()
        if not text and not images:
            raise ValueError("Message content must not be empty")
        if not images:
            return text
        blocks: list[dict[str, Any]] = [self._image_block(img) for img in images]
        if text:
            blocks.append({"type": "text", "text": text})
        return blocks

    @staticmethod
    def _build_user_log_entry(content: str | list[dict[str, Any]]) -> dict[str, Any]:
        """Build the authoritative entry of a user message: the identity is assigned at send time, and it is written to
        the log when the Agent accepts it.
        """
        return build_user_entry([{"type": "text", "text": content}] if isinstance(content, str) else content)

    async def send_or_create(
        self,
        project_name: str,
        content: str,
        *,
        session_id: str | None = None,
        images: list["ImageAttachment"] | None = None,
        locale: str = DEFAULT_LOCALE,
        client_key: str | None = None,
        credential_id_provided: bool = False,
        credential_id: int | None = None,
        model_provided: bool = False,
        model: str | None = None,
        reasoning_effort_provided: bool = False,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        """Unified send: create new session or send to existing one.

        Existing session: accepted even while a turn is running; the response carries the queued message
        (``queued_message``), which is only sent down the entry stream as an entry once the Agent accepts it; for a
        retry with the same ``client_key`` whose message is already in the log, the response carries the
        authoritative entry (``entry``). A session superseded by a rewrite no longer accepts messages
        (``SessionSupersededError``). New session: returns only after the first message is written to the log, and
        the response carries the authoritative entry. The frontend renders no locally synthesized messages.

        Unified send: create new session or send to existing one.
        """
        await asyncio.to_thread(self.pm.get_project_path, project_name)  # Validate project

        if session_id:
            # Existing session
            async with self._admission_locks.lock_for(session_id):
                meta = await self.meta_store.get(session_id)
                if meta is None:
                    raise FileNotFoundError(f"session not found: {session_id}")
                if meta.project_name != project_name:
                    raise FileNotFoundError(f"session not found: {session_id}")
                if meta.superseded_by is not None:
                    raise SessionSupersededError(
                        f"session {session_id} has already been superseded by {meta.superseded_by}"
                    )
                if client_key is not None and hasattr(self.session_manager, "find_accepted_message"):
                    existing_accepted = await self.session_manager.find_accepted_message(session_id, client_key)
                    if existing_accepted is not None:
                        return self._accepted_response(session_id, existing_accepted)
                meta = await self._ensure_session_config_initialized(meta)
                await self._require_session_credential_exists(meta)
                prompt = self._prepare_content(content, images)
                # Lazy generation of an old session comes first: ensures this message comes after the history rebuilt
                # by replay.
                await self.event_log.ensure_backfilled(
                    session_id, await self._aresolve_project_cwd_safe(meta.project_name)
                )
                accepted = await self.session_manager.send_message(
                    session_id,
                    prompt,
                    meta=meta,
                    locale=locale,
                    user_entry=self._build_user_log_entry(prompt),
                    client_key=client_key,
                )
            return self._accepted_response(session_id, accepted)
        # New session
        if not client_key:
            return await self._create_new_session(
                project_name,
                content,
                images,
                locale,
                client_key,
                credential_id_provided=credential_id_provided,
                credential_id=credential_id,
                model_provided=model_provided,
                model=model,
                reasoning_effort_provided=reasoning_effort_provided,
                reasoning_effort=reasoning_effort,
            )

        existing = await self._find_accepted_new_session(client_key, project_name)
        if existing is not None:
            return existing

        # Concurrent requests with the same client_key are serialized here: while send_new_session is in flight,
        # latecomers wait for the lock instead of each creating a session, to avoid executing the same prompt twice.
        lock = self._new_session_locks.lock_for(client_key)
        async with lock:
            # Double check: while waiting for the lock, the earlier request may already have created the session for
            # the same client_key.
            existing = await self._find_accepted_new_session(client_key, project_name)
            if existing is not None:
                return existing
            result = await self._create_new_session(
                project_name,
                content,
                images,
                locale,
                client_key,
                credential_id_provided=credential_id_provided,
                credential_id=credential_id,
                model_provided=model_provided,
                model=model,
                reasoning_effort_provided=reasoning_effort_provided,
                reasoning_effort=reasoning_effort,
            )
            self._record_new_session_client_key(client_key, result["session_id"])
            return result

    async def _find_accepted_new_session(self, client_key: str, project_name: str) -> dict[str, Any] | None:
        """Locate an accepted new session by idempotency key: the in-process mapping is the fast path, with a
        cross-session event log query as the fallback -- after a process restart / LRU eviction the mapping is lost,
        and a retry whose acceptance is already persisted must still hit the existing session instead of creating a
        duplicate one (executing the same prompt twice, billing twice).

        The project of the hit session must match the caller's ``project_name``: if not, it counts as a miss
        (returns None and the caller creates a new session in the current project), without raising -- the user did
        not name any session, so when the same client_key is reused across projects the new-session intent should
        land in the current project. Both lookup paths use the same rule and check ownership before returning.
        """
        mapped_session_id = self._new_session_client_keys.get(client_key)
        if mapped_session_id is not None:
            # Idempotent retry: the first acceptance already created the session and delivered the message; return the
            # authoritative entry of that same session.
            entry = await self.event_log_store.find_by_client_key(mapped_session_id, client_key)
            if entry is None:
                # The session entry the mapping points to no longer exists (e.g. the session was deleted): the mapping
                # is invalid, so clear it and keep probing below, to avoid returning a ghost "accepted" response
                # pointing to a deleted session -- the caller would connect to a non-existent session based on it and
                # the message would be silently lost. During the await on the previous line, another concurrent
                # request may have written a newer mapping for this key; only clear it if the current value is still
                # the old value read here, to avoid clearing a concurrently written new mapping (the DB fallback query
                # locates by client_key and always hits the same authoritative session, so a wrong delete would only
                # waste a query, but exact conditions still avoid this needless churn).
                if self._new_session_client_keys.get(client_key) == mapped_session_id:
                    self._new_session_client_keys.pop(client_key, None)
            elif await self._new_session_matches_project(mapped_session_id, project_name):
                # Refresh the LRU position on a hit: otherwise a key hit by frequent retries is still evicted by
                # insertion order (not access order), degrading to FIFO. During the await on the previous line, the
                # key may have been removed by another concurrent request's eviction logic, and calling move_to_end
                # directly on a missing key raises KeyError; reuse the assignment semantics of
                # _record_new_session_client_key (insert if missing, update in place if present) and then explicitly
                # move it to the most-recently-used end, which is safe in both cases.
                self._record_new_session_client_key(client_key, mapped_session_id)
                return {"status": "accepted", "session_id": mapped_session_id, "entry": entry, "queued_message": None}
        # else: the session hit by the mapping belongs to another project -> treat as a miss and fall through to
        #       the DB fallback / create path. Do not clear the mapping: it is still valid for the original
        #       project; when a new session is later created in the current project,
        #       _record_new_session_client_key overwrites the same client_key with this project's session.
        recovered = await self.event_log_store.find_new_session_by_client_key(client_key)
        if recovered is None:
            return None
        session_id, entry = recovered
        if not await self._new_session_matches_project(session_id, project_name):
            # The session hit by the fallback belongs to another project -> treat as a miss and take the current
            # project's create path.
            return None
        # During the await on the previous line, another concurrent request may have recorded a new mapping for this
        # key; only write when there is currently no mapping or it is already the same session_id, to avoid
        # overwriting a concurrently written mapping with the (older) session_id found here.
        if self._new_session_client_keys.get(client_key) in (None, session_id):
            self._record_new_session_client_key(client_key, session_id)
        return {"status": "accepted", "session_id": session_id, "entry": entry, "queued_message": None}

    async def _new_session_matches_project(self, session_id: str, project_name: str) -> bool:
        """Whether the new session hit idempotently belongs to the calling project. The check uses the ``project_name``
        of the session meta; when the meta does not exist (error / deleted) the hit is not blocked, keeping the
        existing idempotency semantics -- a cross-project mix-up requires that the hit session's meta exists and the
        project differs.
        """
        meta = await self.meta_store.get(session_id)
        return meta is None or meta.project_name == project_name

    def _record_new_session_client_key(self, client_key: str, session_id: str) -> None:
        self._new_session_client_keys[client_key] = session_id
        self._new_session_client_keys.move_to_end(client_key)
        while len(self._new_session_client_keys) > self._new_session_client_keys_max:
            self._new_session_client_keys.popitem(last=False)

    async def _resolve_new_session_config(
        self,
        *,
        credential_id_provided: bool,
        credential_id: int | None,
        model_provided: bool,
        model: str | None,
        reasoning_effort_provided: bool,
        reasoning_effort: str | None,
    ) -> AgentSessionConfig:
        factory = self._db_session_factory()
        if factory is None:
            return AgentSessionConfig(credential_id=credential_id, model=model)
        async with factory() as db:
            defaults, _cap, _cred = await resolve_agent_session_defaults(db)
            if not (credential_id_provided or model_provided or reasoning_effort_provided):
                return defaults
            resolved = await resolve_switch_target(
                db,
                defaults,
                credential_id_provided=credential_id_provided,
                credential_id=credential_id,
                model_provided=model_provided,
                model=model,
                reasoning_effort_provided=reasoning_effort_provided,
                reasoning_effort=reasoning_effort,
            )
            return resolved.config

    async def _create_new_session(
        self,
        project_name: str,
        content: str,
        images: list["ImageAttachment"] | None,
        locale: str,
        client_key: str | None,
        *,
        credential_id_provided: bool = False,
        credential_id: int | None = None,
        model_provided: bool = False,
        model: str | None = None,
        reasoning_effort_provided: bool = False,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        """Actually create the new session and deliver the first message, without the client_key idempotency mapping
        bookkeeping.
        """
        prompt = self._prepare_content(content, images)
        config = await self._resolve_new_session_config(
            credential_id_provided=credential_id_provided,
            credential_id=credential_id,
            model_provided=model_provided,
            model=model,
            reasoning_effort_provided=reasoning_effort_provided,
            reasoning_effort=reasoning_effort,
        )
        new_sdk_session_id = await self.session_manager.send_new_session(
            project_name,
            prompt,
            locale=locale,
            user_entry=self._build_user_log_entry(prompt),
            client_key=client_key,
            credential_id=config.credential_id,
            model=config.model,
            reasoning_effort=config.reasoning_effort,
        )
        managed = self.session_manager.sessions.get(new_sdk_session_id)
        entry = managed.initial_user_log_entry if managed is not None else None
        return {"status": "accepted", "session_id": new_sdk_session_id, "entry": entry, "queued_message": None}

    @staticmethod
    def _accepted_response(session_id: str, accepted: dict[str, Any], **extra: Any) -> dict[str, Any]:
        """Acceptance response for an existing session: exactly one of the queued message and the authoritative entry
        (the entry is given when an idempotent retry hits a message already in the log).
        """
        return {
            "status": "accepted",
            "session_id": session_id,
            **extra,
            "entry": accepted.get("entry"),
            "queued_message": accepted.get("queued_message"),
        }

    # Upper limit and polling interval for waiting for the running turn to be interrupted to a terminal state: the
    # terminal state is derived by the inbox task after it receives the SDK's result message; there is no event to
    # wait on, so the status can only be observed.
    _INTERRUPT_SETTLE_TIMEOUT = 30.0
    _INTERRUPT_SETTLE_POLL = 0.05

    async def rewrite_message(
        self,
        project_name: str,
        session_id: str,
        *,
        anchor_entry_uuid: str,
        content: str,
        images: list["ImageAttachment"] | None = None,
        locale: str = DEFAULT_LOCALE,
        client_key: str | None = None,
    ) -> dict[str, Any]:
        """Rewrite the user message at the anchor in ``session_id`` and return the new session that takes over the
        rewrite.

        The orchestration order follows the cost of rejection: reject what can be rejected first (anchor, pending
        questions), do the costly steps later (interrupting the running turn, forking, dispatching) -- a rejected
        request should not already have interrupted the user's turn. Any step failing after the fork means the whole
        rewrite fails; the branch is withdrawn as a whole and the original session returns to a rewritable state.

        The response has the same shape as the send endpoint: ``client_key`` is the request-side idempotency key,
        and retries do not create a second branch session; the rewritten message is first a queued message
        (``queued_message``) in the new session and lands in the new session's log once accepted.
        """
        await asyncio.to_thread(self.pm.get_project_path, project_name)  # Validate project
        if not client_key:
            return await self._rewrite_message_once(
                project_name,
                session_id,
                anchor_entry_uuid=anchor_entry_uuid,
                content=content,
                images=images,
                locale=locale,
                client_key=None,
            )
        async with self._rewrite_locks.lock_for(f"{session_id}:{client_key}"):
            return await self._rewrite_message_once(
                project_name,
                session_id,
                anchor_entry_uuid=anchor_entry_uuid,
                content=content,
                images=images,
                locale=locale,
                client_key=client_key,
            )

    async def _rewrite_message_once(
        self,
        project_name: str,
        session_id: str,
        *,
        anchor_entry_uuid: str,
        content: str,
        images: list["ImageAttachment"] | None,
        locale: str,
        client_key: str | None,
    ) -> dict[str, Any]:
        meta = await self.meta_store.get(session_id)
        if meta is None or meta.project_name != project_name:
            raise FileNotFoundError(f"session not found: {session_id}")

        if self._session_store is None:
            raise RewriteUnavailableError(
                "message rewrite requires the DB transcript store (ARCREEL_SDK_SESSION_STORE=db)"
            )

        # The original session has been superseded: a retry with the same client_key claims its own authoritative
        # entry in the new branch; any other case is a rewrite against a voided branch and is rejected explicitly
        # rather than forking again.
        if meta.superseded_by is not None:
            replay = await self._replay_rewrite(meta.superseded_by, client_key)
            if replay is not None:
                return replay
            raise SessionSupersededError(f"session {session_id} has already been superseded by {meta.superseded_by}")

        # Content validation comes before any step with side effects: an empty message should not interrupt the
        # running turn.
        prompt = self._prepare_content(content, images)

        project_cwd = await self._aresolve_project_cwd_safe(meta.project_name)
        anchor = await self.event_log.resolve_user_message_anchor(session_id, anchor_entry_uuid, project_cwd)
        if anchor is None:
            raise RewriteAnchorError(f"anchor {anchor_entry_uuid} is not a user message of session {session_id}")

        # Questions take priority: do not rewrite while a pending question card exists. Cards live only in memory
        # (answers are handed back to the running turn via a future); after the session is evicted or the process
        # restarts the card has been cancelled with it, a cold session has no answerable question, so reading memory
        # is reading the truth.
        if await self.session_manager.get_pending_questions_snapshot(session_id):
            raise PendingQuestionError(f"session {session_id} has pending questions")
        # No new messages are accepted between the queue check and branch publication: an interrupt only stops the
        # current turn, queued messages would go on running, and the branch would not have them either
        async with self._admission_locks.lock_for(session_id):
            meta = await self.meta_store.get(session_id)
            if meta is None or meta.project_name != project_name:
                raise FileNotFoundError(f"session not found: {session_id}")
            if meta.superseded_by is not None:
                replay = await self._replay_rewrite(meta.superseded_by, client_key)
                if replay is not None:
                    return replay
                raise SessionSupersededError(
                    f"session {session_id} has already been superseded by {meta.superseded_by}"
                )
            meta = await self._ensure_session_config_initialized(meta)
            await self._require_session_credential_exists(meta)
            if self.session_manager.get_queued_messages_snapshot(session_id):
                raise QueuedMessagesPendingError(f"session {session_id} has queued messages")

            await self._settle_running_session(session_id)

            branched = await self._branch_or_reject(session_id, anchor_entry_uuid)
        new_session_id = branched.session_id
        # Once the branch is published (the superseded pointer already points to the new session), every later step is
        # within compensation scope: if a mid-way failure were not rolled back, the original session would be hidden
        # while the new session never received the rewritten message, and a retry would hit "already superseded". When
        # send_message raises it leaves no queued message and has written no entry (entries are only written when the
        # Agent accepts), so rolling back as a whole loses no data.
        try:
            new_meta = await self.meta_store.get(new_session_id)
            if branched.resumable:
                await self.event_log.ensure_backfilled(new_session_id, project_cwd)
            accepted = await self.session_manager.send_message(
                new_session_id,
                prompt,
                meta=new_meta,
                locale=locale,
                user_entry=self._build_user_log_entry(prompt),
                client_key=client_key,
                resumable=branched.resumable,
            )
        except BaseException:
            await self._discard_branch(session_id, new_session_id)
            raise

        return self._accepted_response(new_session_id, accepted, origin_session_id=session_id)

    async def _replay_rewrite(self, new_session_id: str, client_key: str | None) -> dict[str, Any] | None:
        """Idempotent replay: whether the rewrite for the given client_key has already been taken over by
        ``new_session_id``.
        """
        if not client_key:
            return None
        accepted = self.session_manager.find_queued_message_by_client_key(new_session_id, client_key)
        if accepted is None:
            entry = await self.event_log_store.find_by_client_key(new_session_id, client_key)
            if entry is None:
                return None
            accepted = {"entry": entry}
        meta = await self.meta_store.get(new_session_id)
        return self._accepted_response(
            new_session_id,
            accepted,
            origin_session_id=meta.fork_parent_session_id if meta is not None else None,
        )

    async def _settle_running_session(self, session_id: str) -> None:
        """Interrupt the running turn and wait for it to reach a terminal state -- a running session cannot fork a
        clean prefix.

        For the user it is a single action: the rewrite request includes the interrupt, there is no need to click
        stop first. The terminal state is derived by the inbox task after receiving the SDK's result message and can
        only be observed; messages at the tail of the interrupted turn come after the anchor anyway and are voided
        with the original branch, so there is no need to wait for them to be persisted.
        """
        status = await self.session_manager.interrupt_session(session_id)
        if status != "running":
            return
        deadline = asyncio.get_running_loop().time() + self._INTERRUPT_SETTLE_TIMEOUT
        while status == "running":
            if asyncio.get_running_loop().time() >= deadline:
                raise InterruptSettleTimeoutError(f"session {session_id} did not settle after interrupt")
            await asyncio.sleep(self._INTERRUPT_SETTLE_POLL)
            status = await self.session_manager.get_status(session_id) or "idle"

    async def _branch_or_reject(self, session_id: str, anchor_entry_uuid: str) -> BranchedSession:
        """Fork, and translate exceptions from the branch service back into rejection reasons the orchestration layer
        can tell apart.
        """
        try:
            return await self.session_branch.branch(session_id, anchor_entry_uuid)
        except BranchAnchorError as exc:
            # The orchestration layer's pre-check passed but slicing refused: the resolved uuid does not exist in the
            # transcript (the anchor is one just sent by the running turn that the SDK has not replayed yet), or that
            # entry carries a tool_result. Both are bad requests the caller can correct, distinct from "fork failed".
            raise RewriteAnchorError(
                f"anchor {anchor_entry_uuid} is not a forkable user message of session {session_id}"
            ) from exc
        except SessionBranchError as exc:
            meta = await self.meta_store.get(session_id)
            if meta is not None and meta.superseded_by is not None:
                # Lost to another rewrite between the pre-check and the fork (the conditional update of the pointer
                # lets only one win).
                raise SessionSupersededError(
                    f"session {session_id} has already been superseded by {meta.superseded_by}"
                ) from exc
            raise

    async def _discard_branch(self, origin_session_id: str, new_session_id: str) -> None:
        """Withdraw a branch that failed to take over the rewrite: disconnect its runtime first, then clear the data."""
        try:
            if new_session_id in self.session_manager.sessions:
                await self.session_manager.close_session(new_session_id, reason="message rewrite dispatch failed")
        except Exception:
            logger.exception("Failed to close unfinished branch session session_id=%s", new_session_id)
        try:
            # The fork itself does not write the event log, but the dispatch path may already have; clear the log
            # along with it, the same way delete_session does, to avoid leaving orphan entries after the rollback.
            await self.event_log_store.delete_session(new_session_id)
        except Exception:
            logger.exception("Failed to delete event log of unfinished branch session session_id=%s", new_session_id)
        try:
            await self.session_branch.discard(origin_session_id, new_session_id)
        except Exception:
            logger.exception("Failed to withdraw unfinished branch origin=%s new=%s", origin_session_id, new_session_id)

    @staticmethod
    def _image_block(img: "ImageAttachment") -> dict[str, Any]:
        """Build a single image content block dict."""
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": img.media_type,
                "data": img.data,
            },
        }

    async def answer_user_question(
        self,
        session_id: str,
        question_id: str,
        answers: dict[str, str],
        *,
        meta: SessionMeta | None = None,
    ) -> dict[str, Any]:
        """Submit answers for a pending AskUserQuestion."""
        if meta is None:
            meta = await self.meta_store.get(session_id)
            if meta is None:
                raise FileNotFoundError(f"session not found: {session_id}")
        await self.session_manager.answer_user_question(session_id, question_id, answers)
        return {"status": "accepted", "session_id": session_id, "question_id": question_id}

    async def withdraw_queued_message(
        self, project_name: str, session_id: str, message_id: str, *, intent: WithdrawalIntent
    ) -> dict[str, Any]:
        """Edit or delete a queued message: withdraw it from the CLI first, and only remove it from the queue if the
        withdrawal succeeds; when editing, the response returns the message content.

        When ``outcome`` is ``withdrawn`` the message has been removed from the queue (when editing, ``message`` is
        the content to put back into the input box); when it is ``accepted`` the Agent has already received this
        message and it enters the conversation as usual.
        """
        meta = await self.meta_store.get(session_id)
        if meta is None or meta.project_name != project_name:
            raise FileNotFoundError(f"session not found: {session_id}")
        # Shares the acceptance lock with sending: while a send is rebuilding the connection, "unsent" messages are
        # temporarily away from the session, so the withdrawal looks for it after the connection is set up
        async with self._admission_locks.lock_for(session_id):
            outcome, queued = await self.session_manager.withdraw_queued_message(session_id, message_id, intent)
        return {
            "session_id": session_id,
            "id": message_id,
            "outcome": outcome,
            "message": queued.to_payload() if queued is not None and intent == "edit" else None,
        }

    async def resend_queued_message(
        self, project_name: str, session_id: str, message_id: str, *, locale: str = DEFAULT_LOCALE
    ) -> dict[str, Any]:
        """Hand an "unsent" message to the CLI again, reviving the session first if needed; the response returns this
        queued message.
        """
        # Shares the acceptance lock with send and rewrite: reviving the session and sending to the CLI are not
        # interleaved with them
        async with self._admission_locks.lock_for(session_id):
            meta = await self.meta_store.get(session_id)
            if meta is None or meta.project_name != project_name:
                raise FileNotFoundError(f"session not found: {session_id}")
            meta = await self._ensure_session_config_initialized(meta)
            await self._require_session_credential_exists(meta)
            queued = await self.session_manager.resend_queued_message(session_id, message_id, meta=meta, locale=locale)
        return {"session_id": session_id, "id": message_id, "queued_message": queued.to_payload()}

    async def update_session_config(
        self,
        project_name: str,
        session_id: str,
        *,
        credential_id_provided: bool = False,
        credential_id: int | None = None,
        model_provided: bool = False,
        model: str | None = None,
        reasoning_effort_provided: bool = False,
        reasoning_effort: str | None = None,
        locale: str = DEFAULT_LOCALE,
    ) -> dict[str, Any]:
        """Switch the session's credential, main-conversation model and reasoning effort while idle and serialised, and update the default configuration for later new sessions."""
        await asyncio.to_thread(self.pm.get_project_path, project_name)
        async with self._admission_locks.lock_for(session_id):
            meta = await self.meta_store.get(session_id)
            if meta is None or meta.project_name != project_name:
                raise FileNotFoundError(f"session not found: {session_id}")
            if meta.superseded_by is not None:
                raise SessionSupersededError(
                    f"session {session_id} has already been superseded by {meta.superseded_by}"
                )
            live_status = await self.session_manager.get_status(session_id) or meta.status
            if live_status == "running":
                raise SessionBusyError(f"session {session_id} is running")
            if self.session_manager.get_queued_messages_snapshot(session_id):
                raise SessionBusyError(f"session {session_id} has queued messages")
            if await self.session_manager.get_pending_questions_snapshot(session_id):
                raise SessionBusyError(f"session {session_id} has pending questions")

            meta = await self._ensure_session_config_initialized(meta)
            factory = self._db_session_factory()
            assert factory is not None
            async with factory() as db:
                resolved = await resolve_switch_target(
                    db,
                    AgentSessionConfig(
                        credential_id=meta.credential_id,
                        model=meta.model,
                        reasoning_effort=meta.reasoning_effort,
                    ),
                    credential_id_provided=credential_id_provided,
                    credential_id=credential_id,
                    model_provided=model_provided,
                    model=model,
                    reasoning_effort_provided=reasoning_effort_provided,
                    reasoning_effort=reasoning_effort,
                )

            extra_broadcast = {
                "credential_missing": False,
                "reasoning_efforts_known": resolved.capability.reasoning_efforts_known,
                "allowed_reasoning_efforts": list(resolved.capability.allowed_reasoning_efforts),
                "hide_reasoning_effort": resolved.capability.hide_reasoning_effort,
            }
            switch_mode = await self.session_manager.switch_session_config(
                session_id,
                meta,
                target_credential_id=resolved.config.credential_id,
                target_model=resolved.config.model,
                target_reasoning_effort=resolved.config.reasoning_effort,
                locale=locale,
                extra_broadcast=extra_broadcast,
                defaults=resolved.config,
            )
            config_epoch = self.session_manager.config_epoch
            config_revision = self.session_manager.config_revision(session_id)

        try:
            updated = await self.get_session(session_id)
        except Exception:
            logger.warning("config switch committed, but re-reading the session metadata failed; falling back to the committed snapshot session_id=%s", session_id)
            updated = None
        if updated is None:
            model_or_cred_changed = (
                resolved.config.credential_id != meta.credential_id or resolved.config.model != meta.model
            )
            updated = meta.model_copy(
                update={
                    "credential_id": resolved.config.credential_id,
                    "model": resolved.config.model,
                    "reasoning_effort": resolved.config.reasoning_effort,
                    "credential_missing": False,
                    "reasoning_efforts_known": resolved.capability.reasoning_efforts_known,
                    "allowed_reasoning_efforts": list(resolved.capability.allowed_reasoning_efforts),
                    "hide_reasoning_effort": resolved.capability.hide_reasoning_effort,
                    "context_usage": None if model_or_cred_changed else meta.context_usage,
                }
            )
        return {
            "session": updated.model_dump(),
            "switch_mode": switch_mode,
            "config_epoch": config_epoch,
            "config_revision": config_revision,
            "reasoning_efforts_known": resolved.capability.reasoning_efforts_known,
            "allowed_reasoning_efforts": list(resolved.capability.allowed_reasoning_efforts),
            "hide_reasoning_effort": resolved.capability.hide_reasoning_effort,
            "reasoning_effort_reset": resolved.reasoning_effort_reset,
            "reasoning_effort_reset_from": resolved.reasoning_effort_reset_from,
        }

    async def send_queued_message_now(self, project_name: str, session_id: str, message_id: str) -> dict[str, Any]:
        """Send a queued message immediately: the Agent interrupts the current turn and handles it first.

        When ``outcome`` is ``sent`` it has been sent again with ``now`` priority and is still the same message in
        the tray; when it is ``accepted`` the Agent has already received this message, it is not resent and enters
        the conversation as usual.
        """
        meta = await self.meta_store.get(session_id)
        if meta is None or meta.project_name != project_name:
            raise FileNotFoundError(f"session not found: {session_id}")
        # Same as withdrawal: not interleaved with a send rebuilding the connection; for an "unsent" message it
        # rebuilds the connection itself, serialized just like a resend
        async with self._admission_locks.lock_for(session_id):

            async def _prepare_redelivery() -> SessionMeta:
                fresh_meta = await self.meta_store.get(session_id)
                if fresh_meta is None or fresh_meta.project_name != project_name:
                    raise FileNotFoundError(f"session not found: {session_id}")
                initialized = await self._ensure_session_config_initialized(fresh_meta)
                await self._require_session_credential_exists(initialized)
                return initialized

            outcome = await self.session_manager.send_queued_message_now(
                session_id, message_id, before_deliver=_prepare_redelivery
            )
        return {"session_id": session_id, "id": message_id, "outcome": outcome}

    async def interrupt_session(self, session_id: str, *, meta: SessionMeta | None = None) -> dict[str, Any]:
        """Interrupt a running session."""
        if meta is None:
            meta = await self.meta_store.get(session_id)
            if meta is None:
                raise FileNotFoundError(f"session not found: {session_id}")
        session_status = await self.session_manager.interrupt_session(session_id)
        return {
            "status": "accepted",
            "session_id": session_id,
            "session_status": session_status,
        }

    async def list_session_entries(
        self,
        session_id: str,
        *,
        meta: SessionMeta | None = None,
        after_seq: int = -1,
    ) -> dict[str, Any]:
        """Cold read of the event log (history replay / initial load of a non-running session)."""
        if meta is None:
            meta = await self.meta_store.get(session_id)
            if meta is None:
                raise FileNotFoundError(f"session not found: {session_id}")
        status = await self.session_manager.get_status(session_id) or meta.status
        project_cwd = await self._aresolve_project_cwd_safe(meta.project_name)
        entries = await self.event_log.list_entries(session_id, project_cwd, after_seq=after_seq)
        draft_state = (
            self.session_manager.get_draft_state(session_id) if status == "running" else {"draft": None, "rev": 0}
        )
        return {
            "session_id": session_id,
            "status": status,
            "entries": entries,
            "draft": draft_state["draft"],
            "draft_rev": draft_state["rev"],
        }

    async def stream_entry_events(
        self,
        session_id: str,
        *,
        meta: SessionMeta | None = None,
        request: Request | None = None,
        after_seq: int = -1,
    ) -> AsyncIterator[ServerSentEvent]:
        """SSE entry stream: the event ``id`` is the seq; a reconnect resumes from the cursor instead of recomputing whole frames.

        The lifetime follows the session panel: it opens by sending, in order, ``entry``×N (the backlog after the cursor),
        ``draft`` (the accumulated streaming state + the rev filter threshold), ``queue`` (a snapshot of queued messages), ``question``×N
        (open questions), the current ``status``, ``session_config`` and ``context_usage``; after that it streams live
        entry / delta / queued-message changes (``queue_upsert`` / ``queue_remove``, plus one more ``queue`` when a send-now
        reorders the tray) / question / status / session_config / context_usage. ``status`` only updates
        the state and does not close the stream; it ends when the client leaves, the subscription queue overflows or the service stops.
        When the session is not resident the stream is opened and waits all the same; a session revived by a send then pushes as usual.
        """
        stopped = self.session_manager.streams_stopped
        if stopped.is_set():
            return
        if meta is None:
            meta = await self.meta_store.get(session_id)
            if meta is None:
                raise FileNotFoundError(f"session not found: {session_id}")

        project_cwd = await self._aresolve_project_cwd_safe(meta.project_name)
        last_seq = after_seq
        async with self.session_manager.stream_messages(
            session_id, idle_timeout=self.stream_heartbeat_seconds
        ) as stream:
            ready = await anext(stream, None)
            if not isinstance(ready, SubscriptionReady):
                return
            history = asyncio.create_task(self.event_log.list_entries(session_id, project_cwd, after_seq=last_seq))
            stopping = asyncio.create_task(stopped.wait())
            try:
                await asyncio.wait((history, stopping), return_when=asyncio.FIRST_COMPLETED)
            finally:
                history.cancel()
                stopping.cancel()
                await asyncio.gather(history, stopping, return_exceptions=True)
            if stopped.is_set():
                return
            for entry in history.result():
                if stopped.is_set():
                    return
                last_seq = max(last_seq, self._entry_seq(entry))
                yield self._entry_sse_event(entry)

            if stopped.is_set():
                return
            yield self._draft_sse_event(session_id)

            # Deltas delivered twice between the snapshot and the subscription are applied idempotently by queued
            # message id; subscribing first guarantees eventual consistency
            yield self._sse_event(
                "queue",
                {"session_id": session_id, "messages": self.session_manager.get_queued_messages_snapshot(session_id)},
            )

            for question in await self.session_manager.get_pending_questions_snapshot(session_id):
                yield self._sse_event("question", {**question, "session_id": session_id})

            async with self._admission_locks.lock_for(session_id):
                fresh_meta = await self.meta_store.get(session_id) or meta
                config_epoch = getattr(self.session_manager, "config_epoch", None)
                config_revision = self.session_manager.config_revision(session_id)
                sessions_map = getattr(self.session_manager, "sessions", None)
                usage_getter = getattr(self.session_manager, "get_context_usage_snapshot", None)
                raw_initial_usage = (
                    usage_getter(session_id)
                    if callable(usage_getter) and isinstance(sessions_map, dict) and session_id in sessions_map
                    else fresh_meta.context_usage
                )
            enriched_meta = (await self._enrich_sessions([fresh_meta]))[0]

            status: SessionStatus = await self.session_manager.get_status(session_id) or enriched_meta.status
            yield self._sse_event("status", self._build_status_event_payload(status=status, session_id=session_id))

            yield self._sse_event(
                "session_config",
                {
                    "session_id": session_id,
                    "config_epoch": config_epoch,
                    "config_revision": config_revision,
                    "credential_id": enriched_meta.credential_id,
                    "model": enriched_meta.model,
                    "reasoning_effort": enriched_meta.reasoning_effort,
                    "credential_missing": enriched_meta.credential_missing,
                    "reasoning_efforts_known": enriched_meta.reasoning_efforts_known,
                    "allowed_reasoning_efforts": list(enriched_meta.allowed_reasoning_efforts),
                    "hide_reasoning_effort": enriched_meta.hide_reasoning_effort,
                },
            )

            yield self._sse_event(
                "context_usage",
                {
                    "session_id": session_id,
                    "context_usage": (
                        raw_initial_usage.model_dump(mode="json")
                        if isinstance(raw_initial_usage, ContextUsageSnapshot)
                        else None
                    ),
                },
            )

            # A result only means one turn ended and does not push a status: the session leaves running when the CLI
            # reports idle, and the inbox sends runtime_status after all of this turn's entries are broadcast.
            async for stream_event in stream:
                if request is not None and await request.is_disconnected():
                    break

                if isinstance(stream_event, Heartbeat):
                    live_status = await self.session_manager.get_status(session_id) or status
                    if live_status != status:
                        status = live_status
                        for event in self._status_change_events(status, session_id):
                            yield event
                    continue

                if not isinstance(stream_event, LiveMessage):
                    continue

                message = stream_event.message
                msg_type = message.get("type", "")

                if (
                    msg_type in ("log_entry", "log_delta", "ask_user_question", "queued_message")
                    and status != "running"
                ):
                    # Both sends and autonomous turns switch to running before producing these messages (a send
                    # registers the queued message and switches to running together): push running first, so the new
                    # turn's content and queued messages do not land under the old terminal state.
                    live_status = await self.session_manager.get_status(session_id) or status
                    if live_status == "running":
                        status = live_status
                        for event in self._status_change_events(status, session_id):
                            yield event

                if msg_type == "log_entry":
                    entry = message.get("entry")
                    if isinstance(entry, dict):
                        seq = self._entry_seq(entry)
                        if seq > last_seq:
                            last_seq = seq
                            yield self._entry_sse_event(entry)
                    continue

                if msg_type == "log_delta":
                    yield self._sse_event("delta", {k: v for k, v in message.items() if k != "type"})
                    continue

                if msg_type == "queued_message":
                    if message.get("op") == "remove":
                        # When removed because the user withdrew it, include the intent (``withdrawn``) and, when
                        # editing, the content to put back into the input box (``message``)
                        removed = {k: v for k, v in message.items() if k in ("id", "withdrawn", "message")}
                        yield self._sse_event("queue_remove", {"session_id": session_id, **removed})
                    elif message.get("op") == "reorder":
                        # A send-immediately moves the message to the front: rebroadcast the whole snapshot, and the
                        # client reorders the tray by it
                        yield self._sse_event("queue", {"session_id": session_id, "messages": message.get("messages")})
                    else:
                        yield self._sse_event(
                            "queue_upsert", {"session_id": session_id, "message": message.get("message")}
                        )
                    continue

                if msg_type == "ask_user_question":
                    yield self._sse_event(
                        "question",
                        await self._with_session_metadata(copy.deepcopy(message), session_id=session_id),
                    )
                    continue

                if msg_type == "session_config":
                    yield self._sse_event("session_config", {k: v for k, v in message.items() if k != "type"})
                    continue

                if msg_type == "context_usage":
                    yield self._sse_event("context_usage", {k: v for k, v in message.items() if k != "type"})
                    continue

                if msg_type == "runtime_status":
                    terminal = self._check_runtime_status_terminal(message, session_id)
                    if terminal is not None:
                        status = terminal.data["status"]
                        yield terminal
                    continue

    def _draft_sse_event(self, session_id: str) -> ServerSentEvent:
        return self._sse_event("draft", {"session_id": session_id, **self.session_manager.get_draft_state(session_id)})

    def _status_change_events(self, status: SessionStatus, session_id: str) -> list[ServerSentEvent]:
        """Status changes not broadcast via runtime_status. When going back to running, add a draft snapshot frame: if
        the session was revived after eviction, the new process counts delta rev from the start, so the client must
        switch to the new filter threshold.
        """
        events = [self._sse_event("status", self._build_status_event_payload(status=status, session_id=session_id))]
        if status == "running":
            events.append(self._draft_sse_event(session_id))
        return events

    async def stream_startup_failure_events(
        self,
        session_id: str,
        failure: dict[str, Any],
    ) -> AsyncIterator[ServerSentEvent]:
        """Cold-resume startup for an immediate send failed; only record the terminal state, do not write the failure
        details into history.
        """
        entry = build_failure_entry(failure)
        await self.meta_store.update_status(session_id, "error")
        yield self._sse_event("entry", entry)
        yield self._sse_event(
            "status",
            self._build_status_event_payload(status="error", session_id=session_id),
        )

    @staticmethod
    def _entry_seq(entry: dict[str, Any]) -> int:
        seq = entry.get("seq")
        return seq if isinstance(seq, int) else -1

    @staticmethod
    def _entry_sse_event(entry: dict[str, Any]) -> ServerSentEvent:
        """entry event: the SSE ``id`` field is the seq; the frontend streaming client resumes with Last-Event-ID on
        reconnect.
        """
        return ServerSentEvent(event="entry", data=entry, id=str(entry.get("seq")))

    _TERMINAL_STATUSES: ClassVar[frozenset[SessionStatus]] = frozenset(
        {"idle", "running", "completed", "error", "interrupted"}
    )

    def _check_runtime_status_terminal(self, message: dict[str, Any], session_id: str) -> ServerSentEvent | None:
        """Return a status SSE event if *message* carries a terminal runtime status."""
        runtime_status = str(message.get("status") or "").strip()
        if runtime_status in self._TERMINAL_STATUSES:
            return self._sse_event(
                "status",
                self._build_status_event_payload(
                    status=runtime_status,
                    session_id=session_id,
                    result_message=message,
                ),
            )
        return None

    @staticmethod
    def _sse_event(event: str, data: dict[str, Any]) -> ServerSentEvent:
        """Build an SSE event for FastAPI's EventSourceResponse."""
        return ServerSentEvent(event=event, data=data)

    def _resolve_project_cwd_safe(self, project_name: str) -> Path | None:
        """Resolve the project's working directory, returning None on failure.

        ``SdkTranscriptAdapter`` needs ``project_cwd`` to derive the
        per-project key when reading from the SessionStore. If the project
        directory is missing (deleted, never materialized in tests, etc.)
        we fall back to None — the store helper / SDK defaults handle that.
        """
        try:
            return self.pm.get_project_path(project_name)
        except (FileNotFoundError, ValueError):
            return None

    async def _aresolve_project_cwd_safe(self, project_name: str) -> Path | None:
        """Async entry for ``_resolve_project_cwd_safe``: probing the project directory does a stat, so offload it to a
        thread.
        """
        return await asyncio.to_thread(self._resolve_project_cwd_safe, project_name)

    @staticmethod
    def _build_status_event_payload(
        status: SessionStatus,
        session_id: str,
        result_message: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build normalized status event payload."""
        message = result_message if isinstance(result_message, dict) else {}
        subtype = message.get("subtype")
        stop_reason = message.get("stop_reason")
        is_error = bool(message.get("is_error"))

        if status == "error" and subtype is None:
            subtype = "error"
        if status == "error":
            is_error = True

        payload: dict[str, Any] = {
            "status": status,
            "subtype": subtype,
            "stop_reason": stop_reason,
            "is_error": is_error,
            "session_id": session_id,
        }
        api_error_status = message.get("api_error_status")  # SDK 0.1.76+
        if api_error_status is not None:
            payload["api_error_status"] = api_error_status
        return payload

    async def _with_session_metadata(
        self,
        payload: dict[str, Any],
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Normalize outward-facing event payloads."""
        normalized = dict(payload)
        normalized["session_id"] = session_id
        normalized.pop("sdk_session_id", None)
        return normalized

    async def shutdown(self) -> None:
        """Shutdown service gracefully."""
        await self.session_manager.shutdown_gracefully()

    # Lucide icon hint for each user-invocable skill. The display name is
    # **not** stored here — the frontend resolves it from i18n
    # ``dashboard:skill_name_<id>`` (single source of truth for skill labels
    # lives in ``frontend/src/i18n/{zh,en,vi}/dashboard.ts``).
    # ``tests/unit/test_frontend_skill_i18n.py`` cross-checks SKILL.md against
    # those keys so adding a user-invocable skill without translations fails CI.
    _SKILL_ICONS: ClassVar[dict[str, str]] = {
        "video-workflow": "clapperboard",
        "generate-storyboard": "images",
        "generate-grid": "grid-2x2",
        "generate-video": "film",
        "generate-narration-audio": "audio-lines",
        "generate-assets": "users",
        "edit-video": "scissors",
    }

    def list_available_skills(self, project_name: str | None = None) -> list[dict[str, str]]:
        """List available skills."""
        if project_name:
            self.pm.get_project_path(project_name)

        source_roots = {
            "agent": agent_profile_dir() / ".claude" / "skills",
        }

        skills: list[dict[str, str]] = []
        seen_keys: set[str] = set()

        for scope, root in source_roots.items():
            if not root.exists() or not root.is_dir():
                continue
            try:
                directories = sorted(root.iterdir())
            except OSError:
                continue

            for skill_dir in directories:
                if not skill_dir.is_dir():
                    continue
                skill_file = self._resolve_skill_entry_file(skill_dir)
                if skill_file is None:
                    continue

                try:
                    metadata = self._load_skill_metadata(skill_file, skill_dir.name)
                except OSError:
                    continue

                if metadata is None:
                    continue

                if not metadata["user_invocable"]:
                    continue

                key = f"{scope}:{metadata['name']}"
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                skill_entry: dict[str, Any] = {
                    "name": metadata["name"],
                    "description": metadata["description"],
                    "scope": scope,
                    "path": str(skill_file),
                }
                icon = self._SKILL_ICONS.get(metadata["name"])
                if icon:
                    skill_entry["icon"] = icon
                skills.append(skill_entry)

        return skills

    @staticmethod
    def _resolve_skill_entry_file(skill_dir: Path) -> Path | None:
        # content_mode variants on the profile side (SKILL.narration.md / SKILL.drama.md) are only materialized as
        # SKILL.md when synced into the project directory; the list endpoint scans the profile directly and must
        # recognize variants itself, otherwise variant-only skills like video-workflow would never be found.
        #
        # The lookup contract matches tests/unit/test_frontend_skill_i18n.py:_find_skill_md: filter files strictly
        # with is_file, enumerate valid modes explicitly via sorted(VALID_CONTENT_MODES), check that common/variant
        # are mutually exclusive and the variants are complete, and that all variants have the same
        # name/user-invocable. Invalid shapes log a warning and return None, so the list does not randomly expose a
        # broken config of some mode.
        #
        variants = [skill_dir / f"SKILL.{mode}.md" for mode in sorted(VALID_CONTENT_MODES)]
        existing = [v for v in variants if v.is_file()]
        common = skill_dir / "SKILL.md"
        if common.is_file():
            if existing:
                logger.warning("skill %s has both common and content_mode variants, skipping", skill_dir.name)
                return None
            return common
        if not existing:
            return None
        if len(existing) != len(variants):
            missing = [path.name for path in variants if path not in existing]
            logger.warning("skill %s content_mode variants are incomplete, missing %s, skipping", skill_dir.name, missing)
            return None
        try:
            metadata = [AssistantService._load_skill_metadata(v, skill_dir.name) for v in existing]
        except OSError:
            return None
        if any(item is None for item in metadata):
            return None
        identities = {(item["name"], item["user_invocable"]) for item in metadata if item is not None}
        if len(identities) > 1:
            logger.warning(
                "skill %s content_mode variants disagree on name or user-invocable, skipping; "
                "make the identity in every SKILL.<mode>.md frontmatter match",
                skill_dir.name,
            )
            return None
        return existing[0]

    @staticmethod
    def _load_skill_metadata(skill_file: Path, fallback_name: str) -> dict[str, Any] | None:
        """Load skill metadata from SKILL.md frontmatter.

        Parsed fields: name, description, user-invocable.
        """
        try:
            content = skill_file.read_text(encoding="utf-8-sig")
        except UnicodeError as exc:
            logger.warning("invalid skill encoding in %s: %s; skipping", skill_file, exc)
            return None
        if content.lstrip().startswith("---"):
            try:
                metadata = parse_profile_metadata(skill_file)
            except FrontmatterError as exc:
                logger.warning("invalid skill frontmatter in %s: %s; skipping", skill_file, exc)
                return None
            return {
                "name": metadata.name,
                "description": metadata.description,
                "user_invocable": metadata.user_invocable,
            }

        # Keep legacy body-only Skills readable; shipped profile files are required
        # to have YAML frontmatter by the static profile lint.
        name = fallback_name
        description = ""
        user_invocable = True
        for line in content.splitlines():
            text = line.strip()
            if text and not text.startswith("#"):
                description = text
                break

        return {
            "name": name,
            "description": description,
            "user_invocable": user_invocable,
        }
