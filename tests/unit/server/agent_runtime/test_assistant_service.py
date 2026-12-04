import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.agent_runtime.event_log import EventLogStore
from server.agent_runtime.service import AssistantService
from server.agent_runtime.session_actor import SessionActor
from server.agent_runtime.session_manager import ManagedSession
from server.agent_runtime.session_store import SessionMetaStore
from tests.factories import make_session_meta
from tests.fakes import FakeSDKClient


class _FakePM:
    def __init__(self, valid_project="demo"):
        self.valid_project = valid_project

    def get_project_path(self, project_name):
        if project_name != self.valid_project:
            raise FileNotFoundError(project_name)
        return Path("/tmp") / project_name


class _MultiProjectPM:
    """PM that accepts multiple valid project names, for cross-project session isolation tests."""

    def __init__(self, valid_projects):
        self.valid_projects = set(valid_projects)

    def get_project_path(self, project_name):
        if project_name not in self.valid_projects:
            raise FileNotFoundError(project_name)
        return Path(tempfile.gettempdir()) / project_name


class _FakeMetaStore:
    def __init__(self, metas=None):
        self.metas = {m.id: m for m in (metas or [])}

    async def get(self, session_id):
        return self.metas.get(session_id)

    async def list(self, project_name=None, status=None, limit=50, offset=0):
        return list(self.metas.values())

    async def delete(self, session_id):
        return self.metas.pop(session_id, None) is not None


class _FakeEventLogService:
    """No-op event log: unit tests focus on service orchestration and do not touch the real DB."""

    def __init__(self):
        self.backfilled = []

    async def ensure_backfilled(self, session_id, project_cwd):
        self.backfilled.append(session_id)


class _FakeSessionManager:
    def __init__(self):
        self.sessions = {}
        self.new_sessions = []
        self.sent = []
        self.sent_kwargs = []
        self.answered = []
        self.interrupted = []
        self.closed = []
        self.unsubscribed = []
        self.status = "running"
        self.buffer = []
        self.pending = []
        self.close_error = None

    async def send_new_session(self, project_name, prompt, **kwargs):
        self.new_sessions.append((project_name, prompt))
        return "sdk-new-id"

    async def get_status(self, session_id):
        return self.status

    async def get_pending_questions_snapshot(self, session_id):
        return list(self.pending)

    async def send_message(self, session_id, content, **kwargs):
        self.sent.append((session_id, content))
        self.sent_kwargs.append(kwargs)
        return {"queued_message": {"id": "q1", "content": [], "timestamp": "t", "state": "queued"}}

    async def answer_user_question(self, session_id, question_id, answers):
        self.answered.append((session_id, question_id, answers))

    async def interrupt_session(self, session_id):
        self.interrupted.append(session_id)
        return "interrupted"

    async def close_session(self, session_id, *, reason="session closed"):
        self.closed.append((session_id, reason))
        if self.close_error is not None:
            raise self.close_error
        self.sessions.pop(session_id, None)

    def forget_config_revision(self, session_id):
        return None

    async def shutdown_gracefully(self):
        return None


class TestAssistantService:
    @pytest.mark.asyncio
    async def test_service_init_interrupts_stale_running_sessions(self, tmp_path, db_factory):
        # Create an in-memory async store and seed data
        store = SessionMetaStore(session_factory=db_factory)

        running = await store.create("demo", "sdk-running-1")
        completed = await store.create("demo", "sdk-completed-1")
        await store.update_status(running.id, "running")
        await store.update_status(completed.id, "completed")

        service = AssistantService(project_root=tmp_path)
        # Replace the service's meta_store with our test store
        service.meta_store = store
        service.session_manager.meta_store = store

        # Manually run the interrupt logic (normally done in startup())
        await service._interrupt_stale_running_sessions()

        refreshed_running = await service.meta_store.get(running.id)
        refreshed_completed = await service.meta_store.get(completed.id)
        assert refreshed_running is not None
        assert refreshed_running.status == "interrupted"
        assert refreshed_completed is not None
        assert refreshed_completed.status == "completed"

    @pytest.mark.asyncio
    async def test_startup_waits_cleanup_and_is_idempotent(self, tmp_path, monkeypatch):
        service = AssistantService(project_root=tmp_path)
        calls = 0
        entered = asyncio.Event()
        release = asyncio.Event()

        async def fake_interrupt():
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()

        monkeypatch.setattr(service, "_interrupt_stale_running_sessions", fake_interrupt)

        startup_task = asyncio.create_task(service.startup())
        await asyncio.wait_for(entered.wait(), timeout=0.2)
        assert not startup_task.done()

        release.set()
        await asyncio.wait_for(startup_task, timeout=0.2)
        assert calls == 1

        await service.startup()
        assert calls == 1

    @pytest.mark.asyncio
    async def test_crud_and_message_validation(self, tmp_path):
        service = AssistantService(project_root=tmp_path)
        meta = make_session_meta(id="s1", status="idle")

        sm = _FakeSessionManager()
        service.pm = _FakePM(valid_project="demo")
        service.session_manager = sm
        service.meta_store = _FakeMetaStore([meta])
        service.event_log = _FakeEventLogService()

        listed = await service.list_sessions()
        assert len(listed) == 1

        fetched = await service.get_session("s1")
        assert fetched.status == "idle"
        sm.sessions["s1"] = SimpleNamespace(status="running")
        fetched_live = await service.get_session("s1")
        assert fetched_live.status == "running"

        # send_or_create — new session (no session_id)
        new_result = await service.send_or_create("demo", "hello")
        assert new_result == {"status": "accepted", "session_id": "sdk-new-id", "entry": None, "queued_message": None}
        assert len(sm.new_sessions) == 1
        assert sm.new_sessions[0][0] == "demo"

        # send_or_create — existing session
        existing_result = await service.send_or_create("demo", "world", session_id="s1")
        assert existing_result == {
            "status": "accepted",
            "session_id": "s1",
            "entry": None,
            "queued_message": {"id": "q1", "content": [], "timestamp": "t", "state": "queued"},
        }
        assert sm.sent == [("s1", "world")]

        # send_or_create — empty message raises ValueError
        with pytest.raises(ValueError, match=r"Message content must not be empty"):
            await service.send_or_create("demo", "   ")

        # send_or_create — missing session raises FileNotFoundError
        with pytest.raises(FileNotFoundError):
            await service.send_or_create("demo", "hello", session_id="missing")

        # send_or_create — project mismatch raises FileNotFoundError
        with pytest.raises(FileNotFoundError):
            await service.send_or_create("other_project", "hello", session_id="s1")

        with pytest.raises(FileNotFoundError):
            await service.answer_user_question("missing", "q1", {"a": "b"})
        await service.answer_user_question("s1", "q1", {"a": "b"})
        assert sm.answered == [("s1", "q1", {"a": "b"})]

        with pytest.raises(FileNotFoundError):
            await service.interrupt_session("missing")
        interrupted = await service.interrupt_session("s1")
        assert interrupted["session_status"] == "interrupted"

    @pytest.mark.asyncio
    async def test_send_or_create_threads_locale_into_continuation(self, tmp_path):
        """Continuation (existing session) must forward the request locale to the
        revival, which renders the language regulation for a fresh session."""
        service = AssistantService(project_root=tmp_path)
        meta = make_session_meta(id="s1", status="idle")

        sm = _FakeSessionManager()
        service.pm = _FakePM(valid_project="demo")
        service.session_manager = sm
        service.meta_store = _FakeMetaStore([meta])
        service.event_log = _FakeEventLogService()

        await service.send_or_create("demo", "world", session_id="s1", locale="en")

        assert sm.sent == [("s1", "world")]
        assert sm.sent_kwargs[0]["locale"] == "en"

    @pytest.mark.asyncio
    async def test_send_or_create_threads_locale_into_multimodal_continuation(self, tmp_path):
        """The image-bearing continuation branch (sdk_prompt is not None) must also
        forward the request locale, not just the text branch."""
        service = AssistantService(project_root=tmp_path)
        meta = make_session_meta(id="s1", status="idle")

        sm = _FakeSessionManager()
        service.pm = _FakePM(valid_project="demo")
        service.session_manager = sm
        service.meta_store = _FakeMetaStore([meta])
        service.event_log = _FakeEventLogService()

        image = SimpleNamespace(data="ZmFrZQ==", media_type="image/png")
        await service.send_or_create("demo", "hello", session_id="s1", images=[image], locale="vi")

        assert sm.sent_kwargs[0]["locale"] == "vi"
        assert [block["type"] for block in sm.sent[0][1]] == ["image", "text"]

    @pytest.mark.asyncio
    async def test_send_or_create_concurrent_same_client_key_creates_one_session(self, tmp_path):
        """Concurrent new-session requests with the same client_key should wait on each other until send_new_session completes,
        rather than each creating a session in the in-flight window and running the same prompt twice.
        """
        service = AssistantService(project_root=tmp_path)
        sm = _FakeSessionManager()
        service.pm = _FakePM(valid_project="demo")
        service.session_manager = sm
        service.meta_store = _FakeMetaStore([])
        service.event_log = _FakeEventLogService()

        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_send_new_session(project_name, prompt, **kwargs):
            entered.set()
            await release.wait()
            sm.new_sessions.append((project_name, prompt))
            return "sdk-new-id"

        sm.send_new_session = slow_send_new_session

        async def fake_find_by_client_key(session_id, client_key):
            return {"seq": 0, "type": "user", "content": []}

        async def fake_find_new_session_by_client_key(client_key):
            return None

        service.event_log_store.find_by_client_key = fake_find_by_client_key
        service.event_log_store.find_new_session_by_client_key = fake_find_new_session_by_client_key

        task1 = asyncio.create_task(service.send_or_create("demo", "hello", client_key="ck-race"))
        await asyncio.wait_for(entered.wait(), timeout=0.2)
        task2 = asyncio.create_task(service.send_or_create("demo", "hello", client_key="ck-race"))
        await asyncio.sleep(0)
        release.set()

        result1 = await task1
        result2 = await task2

        assert len(sm.new_sessions) == 1
        assert result1["session_id"] == result2["session_id"] == "sdk-new-id"

    @pytest.mark.asyncio
    async def test_send_or_create_recovers_client_key_mapping_from_db_after_restart(self, tmp_path, db_factory):
        """After the in-process idempotency map is lost on restart, a retry whose acceptance is already persisted (the new session's first entry, seq 0, carries
        the client_key) should hit the existing session via the DB fallback instead of creating another session.
        """
        from server.agent_runtime.event_log import EventLogStore, build_user_entry

        store = EventLogStore(session_factory=db_factory)

        # First acceptance (before restart): the new session's first user entry was persisted with the client_key
        accepted_entry = build_user_entry([{"type": "text", "text": "hello"}])
        await store.append("sdk-prev", [accepted_entry], client_key="ck-restart")

        service = AssistantService(project_root=tmp_path)
        sm = _FakeSessionManager()
        service.pm = _FakePM(valid_project="demo")
        service.session_manager = sm
        service.meta_store = _FakeMetaStore([])
        service.event_log = _FakeEventLogService()
        service.event_log_store = store
        assert service._new_session_client_keys == {}

        result = await service.send_or_create("demo", "hello", client_key="ck-restart")

        assert sm.new_sessions == []
        assert result["session_id"] == "sdk-prev"
        assert result["entry"] is not None
        assert result["entry"]["uuid"] == accepted_entry["uuid"]
        assert service._new_session_client_keys["ck-restart"] == "sdk-prev"

    @pytest.mark.asyncio
    async def test_send_or_create_recovers_client_key_after_lru_eviction(self, tmp_path, db_factory):
        """After the in-process LRU evicts an old key, a retry with the same key hits the original session via the DB fallback."""
        from server.agent_runtime.event_log import EventLogStore

        store = EventLogStore(session_factory=db_factory)

        service = AssistantService(project_root=tmp_path)
        sm = _FakeSessionManager()
        service.pm = _FakePM(valid_project="demo")
        service.session_manager = sm
        service.meta_store = _FakeMetaStore([])
        service.event_log = _FakeEventLogService()
        service.event_log_store = store
        service._new_session_client_keys_max = 1

        # Simulate SessionManager's acceptance persistence: the new session's first entry is written with the client_key
        async def send_new_session(project_name, prompt, *, user_entry=None, client_key=None, **kwargs):
            sid = f"sdk-{len(sm.new_sessions)}"
            sm.new_sessions.append((project_name, prompt))
            if user_entry is not None:
                await store.append_user_entry(sid, user_entry, client_key=client_key)
            return sid

        sm.send_new_session = send_new_session

        first = await service.send_or_create("demo", "hello", client_key="ck-a")
        await service.send_or_create("demo", "another", client_key="ck-b")
        assert "ck-a" not in service._new_session_client_keys

        retry = await service.send_or_create("demo", "hello", client_key="ck-a")

        assert len(sm.new_sessions) == 2
        assert retry["session_id"] == first["session_id"] == "sdk-0"

    @staticmethod
    def _make_project_scoped_service(tmp_path, store, sm, meta_store):
        """Assemble a service whose cross-project send_new_session persists meta + event log."""
        service = AssistantService(project_root=tmp_path)
        service.pm = _MultiProjectPM({"proj_a", "proj_b"})
        service.session_manager = sm
        service.meta_store = meta_store
        service.event_log = _FakeEventLogService()
        service.event_log_store = store

        async def send_new_session(project_name, prompt, *, user_entry=None, client_key=None, **kwargs):
            sid = f"sdk-{len(sm.new_sessions)}"
            sm.new_sessions.append((project_name, prompt))
            meta_store.metas[sid] = make_session_meta(id=sid, project_name=project_name)
            if user_entry is not None:
                await store.append_user_entry(sid, user_entry, client_key=client_key)
            return sid

        sm.send_new_session = send_new_session
        return service

    @pytest.mark.asyncio
    async def test_new_session_client_key_project_scoped_via_map_hit(self, tmp_path, db_factory):
        """A new-session client_key already accepted for project A, used with the same client_key to call
        send_or_create for project B (no session_id), returns a new session under project B instead of silently reattaching to A's
        session. Covers the fast path of an in-process map hit.
        """
        from server.agent_runtime.event_log import EventLogStore

        store = EventLogStore(session_factory=db_factory)

        sm = _FakeSessionManager()
        meta_store = _FakeMetaStore([])
        service = self._make_project_scoped_service(tmp_path, store, sm, meta_store)

        first = await service.send_or_create("proj_a", "hello", client_key="ck-shared")
        assert first["session_id"] == "sdk-0"
        assert service._new_session_client_keys["ck-shared"] == "sdk-0"

        second = await service.send_or_create("proj_b", "hello", client_key="ck-shared")

        assert second["session_id"] == "sdk-1"
        assert meta_store.metas["sdk-1"].project_name == "proj_b"
        assert sm.new_sessions == [("proj_a", "hello"), ("proj_b", "hello")]
        assert service._new_session_client_keys["ck-shared"] == "sdk-1"

    @pytest.mark.asyncio
    async def test_new_session_client_key_project_scoped_via_db_fallback(self, tmp_path, db_factory):
        """After clearing the in-process map (simulating a restart), the DB fallback recovery path is also project-isolated:
        project A's client_key is treated as a miss when recovering for project B, and a session is created under B.
        """
        from server.agent_runtime.event_log import EventLogStore

        store = EventLogStore(session_factory=db_factory)

        sm = _FakeSessionManager()
        meta_store = _FakeMetaStore([])
        service = self._make_project_scoped_service(tmp_path, store, sm, meta_store)

        first = await service.send_or_create("proj_a", "hello", client_key="ck-shared")
        assert first["session_id"] == "sdk-0"
        service._new_session_client_keys.clear()

        second = await service.send_or_create("proj_b", "hello", client_key="ck-shared")

        # DB fallback hits A's session but the project differs, so create B
        assert second["session_id"] == "sdk-1"
        assert meta_store.metas["sdk-1"].project_name == "proj_b"
        assert sm.new_sessions == [("proj_a", "hello"), ("proj_b", "hello")]

    @pytest.mark.asyncio
    async def test_new_session_client_key_same_project_retry_still_idempotent(self, tmp_path, db_factory):
        """Same-project idempotency does not regress: resending the same client_key in the same project still hits the original session
        and creates no duplicate (via both the map fast path and the DB fallback path).
        """
        from server.agent_runtime.event_log import EventLogStore

        store = EventLogStore(session_factory=db_factory)

        sm = _FakeSessionManager()
        meta_store = _FakeMetaStore([])
        service = self._make_project_scoped_service(tmp_path, store, sm, meta_store)

        first = await service.send_or_create("proj_a", "hello", client_key="ck-same")
        assert first["session_id"] == "sdk-0"

        hit = await service.send_or_create("proj_a", "hello", client_key="ck-same")
        assert hit["session_id"] == "sdk-0"
        assert len(sm.new_sessions) == 1

        service._new_session_client_keys.clear()
        recovered = await service.send_or_create("proj_a", "hello", client_key="ck-same")
        assert recovered["session_id"] == "sdk-0"
        assert len(sm.new_sessions) == 1

    @pytest.mark.asyncio
    async def test_send_or_create_hit_refreshes_lru_position(self, tmp_path, db_factory):
        """A hit in the in-process map refreshes the LRU position: a key hit by frequent retries is not pushed out of the cache
        just because it was inserted earlier, by keys that arrive later but are accessed only once (degrading to FIFO).
        """
        from server.agent_runtime.event_log import EventLogStore

        store = EventLogStore(session_factory=db_factory)

        service = AssistantService(project_root=tmp_path)
        sm = _FakeSessionManager()
        service.pm = _FakePM(valid_project="demo")
        service.session_manager = sm
        service.meta_store = _FakeMetaStore([])
        service.event_log = _FakeEventLogService()
        service.event_log_store = store
        service._new_session_client_keys_max = 2

        async def send_new_session(project_name, prompt, *, user_entry=None, client_key=None, **kwargs):
            sid = f"sdk-{len(sm.new_sessions)}"
            sm.new_sessions.append((project_name, prompt))
            if user_entry is not None:
                await store.append_user_entry(sid, user_entry, client_key=client_key)
            return sid

        sm.send_new_session = send_new_session

        await service.send_or_create("demo", "hello-a", client_key="ck-a")
        await service.send_or_create("demo", "hello-b", client_key="ck-b")
        assert list(service._new_session_client_keys) == ["ck-a", "ck-b"]

        # Hit ck-a (idempotent retry, no new session): ck-a should be refreshed to the most-recently-used end
        hit = await service.send_or_create("demo", "hello-a", client_key="ck-a")
        assert hit["session_id"] == "sdk-0"
        assert list(service._new_session_client_keys) == ["ck-b", "ck-a"]

        # A third key arrives and overflows the cache: the least-recently-used ck-b should be evicted, not the just-hit ck-a
        await service.send_or_create("demo", "hello-c", client_key="ck-c")

        assert "ck-a" in service._new_session_client_keys
        assert "ck-b" not in service._new_session_client_keys
        assert len(sm.new_sessions) == 3

    @pytest.mark.asyncio
    async def test_send_or_create_hit_survives_concurrent_eviction_during_db_lookup(
        self, tmp_path, monkeypatch, db_factory
    ):
        """While the hit path awaits `await find_by_client_key(...)`, the key is removed by another concurrent
        request's eviction logic: the final step that refreshes the LRU position must safely handle the key
        no longer existing (a bare move_to_end must not raise KeyError and turn an idempotent hit into an unhandled exception).
        """
        from server.agent_runtime.event_log import EventLogStore

        store = EventLogStore(session_factory=db_factory)

        service = AssistantService(project_root=tmp_path)
        sm = _FakeSessionManager()
        service.pm = _FakePM(valid_project="demo")
        service.session_manager = sm
        service.meta_store = _FakeMetaStore([])
        service.event_log = _FakeEventLogService()
        service.event_log_store = store

        async def send_new_session(project_name, prompt, *, user_entry=None, client_key=None, **kwargs):
            sid = f"sdk-{len(sm.new_sessions)}"
            sm.new_sessions.append((project_name, prompt))
            if user_entry is not None:
                await store.append_user_entry(sid, user_entry, client_key=client_key)
            return sid

        sm.send_new_session = send_new_session

        first = await service.send_or_create("demo", "hello", client_key="ck-a")
        assert "ck-a" in service._new_session_client_keys

        original_find_by_client_key = store.find_by_client_key

        async def find_by_client_key_with_concurrent_eviction(session_id, client_key):
            service._new_session_client_keys.pop(client_key, None)
            return await original_find_by_client_key(session_id, client_key)

        monkeypatch.setattr(store, "find_by_client_key", find_by_client_key_with_concurrent_eviction)

        retry = await service.send_or_create("demo", "hello", client_key="ck-a")

        assert retry["session_id"] == first["session_id"] == "sdk-0"
        assert len(sm.new_sessions) == 1
        assert service._new_session_client_keys["ck-a"] == "sdk-0"

    @pytest.mark.asyncio
    async def test_send_or_create_falls_back_when_cached_mapping_points_to_deleted_session(self, tmp_path, db_factory):
        """When the session entry the in-process map points to no longer exists (e.g. the map was not cleared after the session was deleted),
        a ghost "accepted" response (entry=None) must not be returned to the caller: the stale mapping should be cleared
        and a new session created on the normal path, instead of having the caller connect to a nonexistent session.
        """
        from server.agent_runtime.event_log import EventLogStore

        store = EventLogStore(session_factory=db_factory)

        service = AssistantService(project_root=tmp_path)
        sm = _FakeSessionManager()
        service.pm = _FakePM(valid_project="demo")
        service.session_manager = sm
        service.meta_store = _FakeMetaStore([])
        service.event_log = _FakeEventLogService()
        service.event_log_store = store
        # Simulate the session having been deleted while the in-process map was not cleared (delete_session is unaware of the map).
        service._new_session_client_keys["ck-stale"] = "sdk-deleted"

        result = await service.send_or_create("demo", "hello", client_key="ck-stale")

        assert len(sm.new_sessions) == 1
        assert result["session_id"] == "sdk-new-id"
        assert result["session_id"] != "sdk-deleted"
        assert service._new_session_client_keys["ck-stale"] == "sdk-new-id"

    @pytest.mark.asyncio
    async def test_ghost_mapping_cleanup_does_not_clobber_concurrent_fresh_mapping(self, tmp_path):
        """During ghost-mapping cleanup, while awaiting `await find_by_client_key(...)`, another concurrent request
        wrote a new valid mapping for the key: cleanup must not pop unconditionally, or it would wrongly delete the
        concurrently written mapping (even though the DB fallback could still find the right session afterwards, this
        avoidable jitter window should not be created).
        """
        service = AssistantService(project_root=tmp_path)
        service.pm = _FakePM(valid_project="demo")
        service.session_manager = _FakeSessionManager()
        service.meta_store = _FakeMetaStore([])
        service.event_log = _FakeEventLogService()

        async def find_by_client_key(session_id, client_key):
            # Simulate another concurrent request updating this key to a new valid mapping during this lookup.
            service._new_session_client_keys[client_key] = "sdk-fresh"
            return

        async def find_new_session_by_client_key(client_key):
            return None

        service.event_log_store = SimpleNamespace(
            find_by_client_key=find_by_client_key,
            find_new_session_by_client_key=find_new_session_by_client_key,
        )
        service._new_session_client_keys["ck-a"] = "sdk-deleted"

        result = await service._find_accepted_new_session("ck-a", "demo")

        # This test's fallback lookup returns None, which does not affect the point of this assertion
        assert result is None
        assert service._new_session_client_keys["ck-a"] == "sdk-fresh"

    @pytest.mark.asyncio
    async def test_recovered_mapping_does_not_overwrite_concurrent_fresher_mapping(self, tmp_path):
        """While the DB fallback recovery awaits `await find_new_session_by_client_key(...)`, the key was already
        recorded with a newer mapping by another concurrent request: the (older) session_id found here must not
        overwrite the concurrently written mapping.
        """
        service = AssistantService(project_root=tmp_path)
        service.pm = _FakePM(valid_project="demo")
        service.session_manager = _FakeSessionManager()
        service.meta_store = _FakeMetaStore([])
        service.event_log = _FakeEventLogService()

        async def find_by_client_key(session_id, client_key):
            return None

        async def find_new_session_by_client_key(client_key):
            # Simulate another concurrent request having already created a new session and recorded the mapping during this lookup.
            service._new_session_client_keys[client_key] = "sdk-fresh"
            return "sdk-old", {"seq": 0, "type": "user"}

        service.event_log_store = SimpleNamespace(
            find_by_client_key=find_by_client_key,
            find_new_session_by_client_key=find_new_session_by_client_key,
        )

        result = await service._find_accepted_new_session("ck-b", "demo")

        assert result is not None
        assert result["session_id"] == "sdk-old"
        assert service._new_session_client_keys["ck-b"] == "sdk-fresh"

    @pytest.mark.asyncio
    async def test_delete_session_closes_active_session_before_delete(self, tmp_path):
        service = AssistantService(project_root=tmp_path)
        meta = make_session_meta(id="s1")
        service.meta_store = _FakeMetaStore([meta])
        sm = _FakeSessionManager()
        sm.sessions["s1"] = SimpleNamespace()
        service.session_manager = sm

        ok = await service.delete_session("s1")
        assert ok is True
        assert sm.closed == [("s1", "session deleted")]
        assert "s1" not in sm.sessions

        missing = await service.delete_session("missing")
        assert missing is False

    @pytest.mark.asyncio
    async def test_delete_session_propagates_close_error(self, tmp_path):
        service = AssistantService(project_root=tmp_path)
        meta = make_session_meta(id="s1")
        service.meta_store = _FakeMetaStore([meta])
        sm = _FakeSessionManager()
        sm.sessions["s1"] = SimpleNamespace()
        sm.close_error = RuntimeError("close failed")
        service.session_manager = sm

        with pytest.raises(RuntimeError, match="close failed"):
            await service.delete_session("s1")

        assert "s1" in sm.sessions

    @pytest.mark.asyncio
    async def test_delete_session_waits_for_in_progress_eviction(self, tmp_path, db_factory, monkeypatch):
        meta_store = SessionMetaStore(session_factory=db_factory)
        event_log_store = EventLogStore(session_factory=db_factory)
        meta = await meta_store.create("demo", "s1")
        await event_log_store.append(meta.id, [{"type": "user", "message": {"role": "user", "content": "hi"}}])

        service = AssistantService(project_root=tmp_path)
        service.meta_store = meta_store
        service.event_log_store = event_log_store
        service.session_manager.meta_store = meta_store

        client = FakeSDKClient()
        actor = SessionActor(client_factory=lambda: client, on_message=lambda _: None)
        await actor.start()
        managed = ManagedSession(
            session_id=meta.id,
            resolved_sdk_id=meta.id,
            actor=actor,
            status="completed",
            project_name="demo",
        )
        service.session_manager.sessions[meta.id] = managed

        sdk_records = {meta.id}

        async def delete_sdk_via_store(_store, session_id, directory=None):
            sdk_records.discard(session_id)

        def delete_sdk_direct(session_id):
            sdk_records.discard(session_id)

        monkeypatch.setattr("server.agent_runtime.service.delete_session_via_store", delete_sdk_via_store)
        monkeypatch.setattr("server.agent_runtime.service.sdk_delete_session", delete_sdk_direct)

        persisting = asyncio.Event()
        release = asyncio.Event()
        real_update_status = meta_store.update_status
        status_write_hits: list[bool] = []

        async def gated_update(session_id, status):
            persisting.set()
            await release.wait()
            updated = await real_update_status(session_id, status)
            status_write_hits.append(updated)
            return updated

        monkeypatch.setattr(meta_store, "update_status", gated_update)

        eviction = asyncio.create_task(service.session_manager._evict_one(managed))
        try:
            await asyncio.wait_for(persisting.wait(), timeout=2)
            waiting_for_eviction = asyncio.Event()
            eviction_finished = service.session_manager._disconnecting[meta.id]
            wait_for_eviction = eviction_finished.wait

            async def observe_wait():
                waiting_for_eviction.set()
                return await wait_for_eviction()

            monkeypatch.setattr(eviction_finished, "wait", observe_wait)
            deletion = asyncio.create_task(service.delete_session(meta.id))
            wait_observer = asyncio.create_task(waiting_for_eviction.wait())
            try:
                done, _ = await asyncio.wait({wait_observer, deletion}, timeout=2, return_when=asyncio.FIRST_COMPLETED)
                assert wait_observer in done
                assert not deletion.done()
                assert meta.id in sdk_records
                assert await meta_store.get(meta.id) is not None
                assert await event_log_store.has_entries(meta.id) is True
            finally:
                wait_observer.cancel()
                release.set()
                await asyncio.wait_for(deletion, timeout=2)
        finally:
            release.set()
            await asyncio.wait_for(eviction, timeout=2)

        assert deletion.result() is True
        assert status_write_hits == [True]
        assert meta.id not in service.session_manager.sessions
        assert meta.id not in sdk_records
        assert await meta_store.get(meta.id) is None
        assert await event_log_store.has_entries(meta.id) is False

    def test_status_event_helpers(self, tmp_path):
        service = AssistantService(project_root=tmp_path)

        assert service._check_runtime_status_terminal({"status": "???."}, "s1") is None
        terminal_event = service._check_runtime_status_terminal({"status": "interrupted"}, "s1")
        assert terminal_event is not None
        assert terminal_event.event == "status"

        sse_event = service._sse_event("status", {"x": 1})
        assert sse_event.event == "status"
        assert sse_event.data == {"x": 1}

        payload = service._build_status_event_payload("error", "s1", None)
        assert payload["status"] == "error"
        assert payload["subtype"] == "error"
        assert payload["is_error"] is True

    def test_skill_listing_and_metadata_parsing(self, tmp_path, monkeypatch):
        service = AssistantService(project_root=tmp_path)
        service.pm = _FakePM(valid_project="demo")

        profile_root = tmp_path / "agent_runtime_profile"
        monkeypatch.setenv("ARCREEL_PROFILE_DIR", str(profile_root))
        agent_skill = profile_root / ".claude" / "skills" / "s1"
        agent_skill.mkdir(parents=True)
        (agent_skill / "SKILL.md").write_text(
            "---\nname: project-skill\ndescription: from frontmatter\n---\n# body\n",
            encoding="utf-8",
        )

        # Create a fallback skill for metadata parsing test
        fallback_skill_dir = profile_root / ".claude" / "skills" / "s2"
        fallback_skill_dir.mkdir(parents=True)
        (fallback_skill_dir / "SKILL.md").write_text(
            "first non heading line\n# heading\n",
            encoding="utf-8",
        )

        all_skills = service.list_available_skills()
        names = {item["name"] for item in all_skills}
        assert "project-skill" in names
        assert "s2" in names

        for_project = service.list_available_skills(project_name="demo")
        assert len(for_project) >= 1

        fallback = service._load_skill_metadata(fallback_skill_dir / "SKILL.md", "fallback")
        assert fallback["name"] == "fallback"
        assert fallback["description"] == "first non heading line"
