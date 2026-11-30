"""Tests for SessionManager cleanup, LRU eviction, and patrol loop."""

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from server.agent_runtime.session_actor import SessionActor
from server.agent_runtime.session_manager import (
    ManagedSession,
    SessionCapacityError,
    SessionManager,
)
from server.agent_runtime.session_store import SessionMetaStore
from tests.fakes import FakeSDKClient, session_state_message


def _make_manager(tmp_path: Path) -> SessionManager:
    """Create a SessionManager with a real MetaStore for testing."""
    return SessionManager(
        project_root=tmp_path,
        meta_store=SessionMetaStore(),
    )


def _make_managed(session_id: str = "s1", status="idle") -> tuple[ManagedSession, FakeSDKClient]:
    """Build a ManagedSession wrapped around a started SessionActor + FakeSDKClient.

    Returned tuple: (managed, client) so tests can assert on ``client.disconnected``.
    """
    client = FakeSDKClient()

    @asynccontextmanager
    async def _factory():
        async with client as c:
            yield c

    actor = SessionActor(client_factory=_factory, on_message=lambda msg: None)
    managed = ManagedSession(session_id=session_id, actor=actor, status=status, project_name="demo")
    managed.last_activity = time.monotonic()
    return managed, client


async def _start(managed: ManagedSession) -> ManagedSession:
    """Start the actor attached to *managed*. Call from an async test."""
    await managed.actor.start()
    return managed


class TestCloseSession:
    async def test_close_waits_for_in_progress_eviction(self, tmp_path, db_factory, monkeypatch):
        meta_store = SessionMetaStore(session_factory=db_factory)
        meta = await meta_store.create("demo", "s1")
        mgr = SessionManager(project_root=tmp_path, meta_store=meta_store)
        managed, client = _make_managed(meta.id, status="completed")
        managed.resolved_sdk_id = meta.id
        await _start(managed)
        mgr.sessions[meta.id] = managed

        persisting = asyncio.Event()
        release = asyncio.Event()
        real_update_status = meta_store.update_status

        async def gated_update(session_id, status):
            persisting.set()
            await release.wait()
            return await real_update_status(session_id, status)

        monkeypatch.setattr(meta_store, "update_status", gated_update)

        eviction = asyncio.create_task(mgr._evict_one(managed))
        try:
            await asyncio.wait_for(persisting.wait(), timeout=2)
            waiting_for_eviction = asyncio.Event()
            eviction_finished = mgr._disconnecting[meta.id]
            wait_for_eviction = eviction_finished.wait

            async def observe_wait():
                waiting_for_eviction.set()
                return await wait_for_eviction()

            monkeypatch.setattr(eviction_finished, "wait", observe_wait)
            closer = asyncio.create_task(mgr.close_session(meta.id, reason="session deleted"))
            wait_observer = asyncio.create_task(waiting_for_eviction.wait())
            try:
                done, _ = await asyncio.wait({wait_observer, closer}, timeout=2, return_when=asyncio.FIRST_COMPLETED)
                assert wait_observer in done
                assert not closer.done()
                assert meta.id in mgr.sessions
            finally:
                wait_observer.cancel()
                release.set()
                await asyncio.wait_for(closer, timeout=2)
        finally:
            release.set()
            await asyncio.wait_for(eviction, timeout=2)

        assert meta.id not in mgr.sessions
        assert client.disconnected is True
        persisted = await meta_store.get(meta.id)
        assert persisted is not None
        assert persisted.status == "completed"

    async def test_close_removes_session_and_lock(self, tmp_path):
        mgr = _make_manager(tmp_path)
        managed, client = _make_managed("s1")
        await _start(managed)
        mgr.sessions["s1"] = managed
        mgr._connect_locks["s1"] = asyncio.Lock()

        await mgr.close_session("s1")

        assert "s1" not in mgr.sessions
        assert "s1" not in mgr._connect_locks
        assert client.disconnected is True

    async def test_close_cancels_cleanup_task(self, tmp_path):
        mgr = _make_manager(tmp_path)
        managed, _ = _make_managed("s1")
        await _start(managed)
        managed._cleanup_task = asyncio.create_task(asyncio.sleep(9999))
        mgr.sessions["s1"] = managed

        await mgr.close_session("s1")

        assert managed._cleanup_task.cancelled()

    async def test_close_cancels_process_task(self, tmp_path):
        """_evict_one drains the inbox processor so _process_task finishes."""
        mgr = _make_manager(tmp_path)
        managed, _ = _make_managed("s1")
        await _start(managed)
        managed._process_task = asyncio.create_task(mgr._process_inbox(managed))
        mgr.sessions["s1"] = managed

        await mgr.close_session("s1")

        assert managed._process_task.done()

    async def test_close_noop_for_missing_session(self, tmp_path):
        """Closing an unregistered session is a no-op: it does not raise and does not touch other sessions."""
        mgr = _make_manager(tmp_path)
        managed, client = _make_managed("s1")
        await _start(managed)
        mgr.sessions["s1"] = managed

        try:
            await mgr.close_session("nonexistent")

            assert "s1" in mgr.sessions
            assert client.disconnected is False
        finally:
            await mgr.close_session("s1")


class TestConfigReading:
    async def test_get_cleanup_delay_default(self, tmp_path):
        mgr = _make_manager(tmp_path)
        with patch("server.agent_runtime.session_manager.async_session_factory") as mock_factory:
            mock_session = AsyncMock()
            mock_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_factory.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("server.agent_runtime.session_manager.ConfigService") as MockSvc:
                MockSvc.return_value.get_setting = AsyncMock(return_value="300")
                result = await mgr._get_cleanup_delay()
        assert result == 300

    async def test_get_max_concurrent_default(self, tmp_path):
        mgr = _make_manager(tmp_path)
        with patch("server.agent_runtime.session_manager.async_session_factory") as mock_factory:
            mock_session = AsyncMock()
            mock_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_factory.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("server.agent_runtime.session_manager.ConfigService") as MockSvc:
                MockSvc.return_value.get_setting = AsyncMock(return_value="5")
                result = await mgr._get_max_concurrent()
        assert result == 5


class _CleanupTimerGate:
    """替换整个进程的 ``asyncio.sleep``，拦截正数延迟：记录延迟秒数，由调用方显式触发到期。

    patch 期间任何协程的正数等待都会进入本闸门，用例以 ``delays`` 断言只有清理定时器在等。
    """

    def __init__(self) -> None:
        self.delays: list[float] = []
        self.waiting = asyncio.Event()
        self._expired = asyncio.Event()
        self._real_sleep = asyncio.sleep

    async def sleep(self, delay: float) -> None:
        if delay <= 0:
            await self._real_sleep(delay)
            return
        self.delays.append(delay)
        self.waiting.set()
        await self._expired.wait()

    def expire(self) -> None:
        self._expired.set()


class TestCleanup:
    async def test_cleanup_disconnects_after_delay(self, tmp_path):
        """会话在配置的延迟到期前保持连接，到期后断开并移除。"""
        mgr = _make_manager(tmp_path)
        managed, client = _make_managed("s1", status="completed")
        await _start(managed)
        mgr.sessions["s1"] = managed
        timer = _CleanupTimerGate()

        try:
            with (
                patch.object(mgr, "_get_cleanup_delay", new_callable=AsyncMock, return_value=60),
                patch("asyncio.sleep", new=timer.sleep),
            ):
                mgr._schedule_cleanup("s1")
                cleanup_task = managed._cleanup_task
                assert cleanup_task is not None

                await asyncio.wait_for(timer.waiting.wait(), timeout=5.0)
                assert timer.delays == [60]
                assert "s1" in mgr.sessions
                assert client.disconnected is False

                timer.expire()
                await asyncio.wait_for(cleanup_task, timeout=5.0)

            assert "s1" not in mgr.sessions
            assert client.disconnected is True
        finally:
            timer.expire()
            await mgr.close_session("s1")

    async def test_cleanup_skips_if_session_resumed(self, tmp_path):
        """会话在清理延迟到期前恢复为 running 则跳过。"""
        mgr = _make_manager(tmp_path)
        managed, client = _make_managed("s1", status="completed")
        await _start(managed)
        mgr.sessions["s1"] = managed
        timer = _CleanupTimerGate()

        try:
            with (
                patch.object(mgr, "_get_cleanup_delay", new_callable=AsyncMock, return_value=60),
                patch("asyncio.sleep", new=timer.sleep),
            ):
                mgr._schedule_cleanup("s1")
                cleanup_task = managed._cleanup_task
                assert cleanup_task is not None

                await asyncio.wait_for(timer.waiting.wait(), timeout=5.0)
                managed.status = "running"
                timer.expire()
                await asyncio.wait_for(cleanup_task, timeout=5.0)

            assert "s1" in mgr.sessions
            assert client.disconnected is False
        finally:
            timer.expire()
            managed.status = "idle"
            await mgr.close_session("s1")

    async def test_cleanup_cancels_previous_task(self, tmp_path):
        """Scheduling multiple times should cancel the old cleanup task."""
        mgr = _make_manager(tmp_path)
        managed, _ = _make_managed("s1", status="completed")
        await _start(managed)
        mgr.sessions["s1"] = managed

        try:
            with patch.object(mgr, "_get_cleanup_delay", new_callable=AsyncMock, return_value=9999):
                mgr._schedule_cleanup("s1")
                first_task = managed._cleanup_task
                mgr._schedule_cleanup("s1")
                second_task = managed._cleanup_task

            assert first_task is not second_task
            await asyncio.sleep(0)
            assert first_task.cancelled()
            second_task.cancel()
        finally:
            await mgr.close_session("s1")

    async def test_result_alone_neither_settles_nor_schedules_cleanup(self, tmp_path):
        """A result only marks the end of one turn: the session is still running, no cleanup is scheduled, wait for the CLI to report idle."""
        mgr = _make_manager(tmp_path)
        managed, _ = _make_managed("s1", status="running")
        await _start(managed)
        mgr.sessions["s1"] = managed

        result_msg = {"type": "result", "subtype": "success", "is_error": False}

        try:
            with (
                patch.object(mgr, "_schedule_cleanup") as mock_schedule,
                patch.object(mgr.meta_store, "update_status", new_callable=AsyncMock),
            ):
                await mgr._finalize_turn(managed, result_msg)

            mock_schedule.assert_not_called()
            assert managed.status == "running"
        finally:
            await mgr.close_session("s1")

    async def test_cleanup_task_cancelled_on_new_schedule(self, tmp_path):
        """The cleanup task in error state should be cancelled when rescheduled."""
        mgr = _make_manager(tmp_path)
        managed, _ = _make_managed("s1", status="error")
        await _start(managed)
        mgr.sessions["s1"] = managed

        try:
            with patch.object(mgr, "_get_cleanup_delay", new_callable=AsyncMock, return_value=9999):
                mgr._schedule_cleanup("s1")
                first_task = managed._cleanup_task
                managed.status = "completed"
                mgr._schedule_cleanup("s1")
                second_task = managed._cleanup_task

            assert first_task is not second_task
            await asyncio.sleep(0)
            assert first_task.cancelled()
            second_task.cancel()
        finally:
            await mgr.close_session("s1")


class TestEnsureCapacity:
    async def test_under_limit_no_eviction(self, tmp_path):
        """No eviction while the active count is below the limit."""
        mgr = _make_manager(tmp_path)
        managed, _ = _make_managed("s1")
        await _start(managed)
        mgr.sessions["s1"] = managed

        try:
            with patch.object(mgr, "_get_max_concurrent", new_callable=AsyncMock, return_value=5):
                await mgr._ensure_capacity()

            assert "s1" in mgr.sessions
        finally:
            await mgr.close_session("s1")

    async def test_evicts_oldest_non_running(self, tmp_path):
        """Over the limit, evict the non-running session that has been inactive the longest."""
        mgr = _make_manager(tmp_path)
        old, old_client = _make_managed("s_old", status="idle")
        await _start(old)
        old.last_activity = time.monotonic() - 100
        new, new_client = _make_managed("s_new", status="idle")
        await _start(new)
        new.last_activity = time.monotonic()
        mgr.sessions["s_old"] = old
        mgr.sessions["s_new"] = new

        try:
            with patch.object(mgr, "_get_max_concurrent", new_callable=AsyncMock, return_value=2):
                await mgr._ensure_capacity()

            assert "s_old" not in mgr.sessions
            assert old_client.disconnected is True
            assert "s_new" in mgr.sessions
            assert new_client.disconnected is False
        finally:
            await mgr.close_session("s_old")
            await mgr.close_session("s_new")

    async def test_skips_session_once_cli_reports_work_before_the_inbox_runs(self, tmp_path):
        """The CLI started a turn on its own and the frame reporting running has been read, but the inbox has not processed it yet: the session is already in progress and must not be disconnected."""
        mgr = _make_manager(tmp_path)
        busy, busy_client = _make_managed("s_busy", status="idle")
        await _start(busy)
        mgr._make_actor_message_callback([busy])(session_state_message("running"))
        busy.last_activity = time.monotonic() - 100
        quiet, quiet_client = _make_managed("s_quiet", status="idle")
        await _start(quiet)
        quiet.last_activity = time.monotonic()
        mgr.sessions["s_busy"] = busy
        mgr.sessions["s_quiet"] = quiet

        try:
            with patch.object(mgr, "_get_max_concurrent", new_callable=AsyncMock, return_value=2):
                await mgr._ensure_capacity()

            assert busy_client.disconnected is False
            assert quiet_client.disconnected is True
        finally:
            await mgr.close_session("s_busy")
            await mgr.close_session("s_quiet")

    async def test_evicts_completed_session_when_no_idle(self, tmp_path):
        """With no idle session, sessions in completed/error/interrupted state should be evicted."""
        mgr = _make_manager(tmp_path)
        completed, completed_client = _make_managed("s_completed", status="completed")
        await _start(completed)
        completed.last_activity = time.monotonic() - 50
        running, running_client = _make_managed("s_running", status="running")
        await _start(running)
        running.last_activity = time.monotonic()
        mgr.sessions["s_completed"] = completed
        mgr.sessions["s_running"] = running

        try:
            with patch.object(mgr, "_get_max_concurrent", new_callable=AsyncMock, return_value=2):
                await mgr._ensure_capacity()

            assert "s_completed" not in mgr.sessions
            assert completed_client.disconnected is True
            assert "s_running" in mgr.sessions
            assert running_client.disconnected is False
        finally:
            await mgr.close_session("s_completed")
            await mgr.close_session("s_running")

    async def test_all_running_raises_capacity_error(self, tmp_path):
        """When all sessions are running, SessionCapacityError should be raised."""
        mgr = _make_manager(tmp_path)
        managed_list: list[ManagedSession] = []
        for i in range(3):
            m, _ = _make_managed(f"s{i}", status="running")
            await _start(m)
            managed_list.append(m)
            mgr.sessions[f"s{i}"] = m

        try:
            with (
                patch.object(mgr, "_get_max_concurrent", new_callable=AsyncMock, return_value=3),
                pytest.raises(SessionCapacityError, match="sessions in progress"),
            ):
                await mgr._ensure_capacity()
        finally:
            for i in range(3):
                await mgr.close_session(f"s{i}")

    async def test_capacity_error_message_includes_count(self, tmp_path):
        """The error message should include the current number of running sessions."""
        mgr = _make_manager(tmp_path)
        for i in range(3):
            m, _ = _make_managed(f"s{i}", status="running")
            await _start(m)
            mgr.sessions[f"s{i}"] = m

        try:
            with (
                patch.object(mgr, "_get_max_concurrent", new_callable=AsyncMock, return_value=3),
                pytest.raises(SessionCapacityError, match="3 sessions"),
            ):
                await mgr._ensure_capacity()
        finally:
            for i in range(3):
                await mgr.close_session(f"s{i}")


class TestPatrolLoop:
    async def test_patrol_cleans_stale_session(self, tmp_path):
        """The patrol should clean up timed-out non-running sessions."""
        mgr = _make_manager(tmp_path)
        managed, client = _make_managed("s1", status="completed")
        await _start(managed)
        managed.last_activity = time.monotonic() - 1000
        mgr.sessions["s1"] = managed

        try:
            with patch.object(mgr, "_get_cleanup_delay", new_callable=AsyncMock, return_value=60):
                await mgr._patrol_once()

            assert "s1" not in mgr.sessions
            assert client.disconnected is True
        finally:
            await mgr.close_session("s1")

    async def test_patrol_skips_running(self, tmp_path):
        """The patrol should not clean up running sessions."""
        mgr = _make_manager(tmp_path)
        managed, client = _make_managed("s1", status="running")
        await _start(managed)
        mgr.sessions["s1"] = managed

        try:
            with patch.object(mgr, "_get_cleanup_delay", new_callable=AsyncMock, return_value=60):
                await mgr._patrol_once()

            assert "s1" in mgr.sessions
            assert client.disconnected is False
        finally:
            await mgr.close_session("s1")

    async def test_patrol_skips_recent_session(self, tmp_path):
        """The patrol should not clean up recently active sessions."""
        mgr = _make_manager(tmp_path)
        managed, client = _make_managed("s1", status="completed")
        await _start(managed)
        managed.last_activity = time.monotonic()
        mgr.sessions["s1"] = managed

        try:
            with patch.object(mgr, "_get_cleanup_delay", new_callable=AsyncMock, return_value=600):
                await mgr._patrol_once()

            assert "s1" in mgr.sessions
            assert client.disconnected is False
        finally:
            await mgr.close_session("s1")


_RESULT = {"type": "result", "subtype": "success", "is_error": False}


async def _feed(mgr: SessionManager, managed: ManagedSession, *frames: dict) -> None:
    """Feed message frames through the real read callback and inbox processing; returns once processed."""
    managed.resolved_sdk_id = managed.session_id
    on_message = mgr._make_actor_message_callback([managed])
    for frame in frames:
        on_message(frame)
    managed._inbox.put_nowait(None)
    await mgr._process_inbox(managed)


class TestNotIdleSessionProtection:
    @pytest.mark.parametrize("state", ["running", "requires_action"])
    async def test_idle_cleanup_spares_session_after_result_until_cli_reports_idle(self, tmp_path, state):
        """After a turn's result the CLI is still working (background subagents alive, one more turn owed): the session is not idle and must not be disconnected."""
        mgr = _make_manager(tmp_path)
        managed, client = _make_managed("s1")
        await _start(managed)
        mgr.sessions["s1"] = managed

        try:
            with patch.object(mgr, "_get_cleanup_delay", new_callable=AsyncMock, return_value=0):
                await _feed(mgr, managed, session_state_message(state), _RESULT)
                await mgr._cleanup_idle("s1")

            assert "s1" in mgr.sessions
            assert client.disconnected is False
        finally:
            await mgr.close_session("s1")

    async def test_cli_reporting_idle_starts_idle_cleanup(self, tmp_path):
        mgr = _make_manager(tmp_path)
        managed, client = _make_managed("s1")
        await _start(managed)
        mgr.sessions["s1"] = managed

        actor_task = managed.actor.task
        assert actor_task is not None
        try:
            with patch.object(mgr, "_get_cleanup_delay", new_callable=AsyncMock, return_value=0):
                await _feed(mgr, managed, session_state_message("running"), _RESULT, session_state_message("idle"))
                # Cleanup disconnecting the CLI means the actor exits; shield makes a timeout only report failure without also cancelling the actor
                await asyncio.wait_for(asyncio.shield(actor_task), timeout=1.0)

            assert client.disconnected is True
        finally:
            await mgr.close_session("s1")

    async def test_capacity_rejects_rather_than_evicting_a_session_that_is_not_idle(self, tmp_path):
        mgr = _make_manager(tmp_path)
        managed, client = _make_managed("s1")
        await _start(managed)
        mgr.sessions["s1"] = managed
        await _feed(mgr, managed, session_state_message("running"), _RESULT)

        try:
            with (
                patch.object(mgr, "_get_max_concurrent", new_callable=AsyncMock, return_value=1),
                pytest.raises(SessionCapacityError),
            ):
                await mgr._ensure_capacity()

            assert "s1" in mgr.sessions
            assert client.disconnected is False
        finally:
            await mgr.close_session("s1")

    async def test_capacity_evicts_idle_session_before_older_one_that_is_not_idle(self, tmp_path):
        mgr = _make_manager(tmp_path)
        busy, busy_client = _make_managed("s_busy")
        await _start(busy)
        mgr.sessions["s_busy"] = busy
        await _feed(mgr, busy, session_state_message("running"), _RESULT)
        busy.last_activity = time.monotonic() - 100
        quiet, quiet_client = _make_managed("s_quiet")
        await _start(quiet)
        mgr.sessions["s_quiet"] = quiet

        try:
            with patch.object(mgr, "_get_max_concurrent", new_callable=AsyncMock, return_value=2):
                await mgr._ensure_capacity()

            assert quiet_client.disconnected is True
            assert busy_client.disconnected is False
        finally:
            await mgr.close_session("s_busy")
            await mgr.close_session("s_quiet")

    async def test_patrol_spares_stale_session_that_is_not_idle(self, tmp_path):
        mgr = _make_manager(tmp_path)
        managed, client = _make_managed("s1", status="completed")
        await _start(managed)
        mgr.sessions["s1"] = managed
        await _feed(mgr, managed, session_state_message("running"), _RESULT)
        managed.last_activity = time.monotonic() - 1000

        try:
            with patch.object(mgr, "_get_cleanup_delay", new_callable=AsyncMock, return_value=60):
                await mgr._patrol_once()

            assert "s1" in mgr.sessions
            assert client.disconnected is False
        finally:
            await mgr.close_session("s1")

    async def test_patrol_counts_idle_time_from_when_cli_reported_idle(self, tmp_path):
        """Background work ran longer than twice the cleanup delay: when the CLI reports idle, the patrol must not evict it immediately based on the activity time before it started."""
        mgr = _make_manager(tmp_path)
        managed, client = _make_managed("s1", status="completed")
        await _start(managed)
        mgr.sessions["s1"] = managed

        try:
            with patch.object(mgr, "_get_cleanup_delay", new_callable=AsyncMock, return_value=60):
                await _feed(mgr, managed, session_state_message("running"), _RESULT)
                managed.last_activity = time.monotonic() - 1000
                await _feed(mgr, managed, session_state_message("idle"))
                await mgr._patrol_once()

            assert "s1" in mgr.sessions
            assert client.disconnected is False
        finally:
            await mgr.close_session("s1")

    async def test_cli_exit_settles_the_session_and_releases_protection(self, tmp_path):
        """On CLI exit there will be no more idle report: the session still settles to a terminal state and must not hold a slot forever."""
        mgr = _make_manager(tmp_path)
        managed, client = _make_managed("s1")
        await _start(managed)
        actor_task = managed.actor.task
        assert actor_task is not None
        actor_task.add_done_callback(mgr._make_actor_done_callback(managed))
        mgr.sessions["s1"] = managed
        managed.resolved_sdk_id = "s1"
        on_message = mgr._make_actor_message_callback([managed])
        on_message(session_state_message("running"))

        client.close_stream()
        await asyncio.wait_for(mgr._process_inbox(managed), timeout=1.0)
        assert managed.status == "error"

        with patch.object(mgr, "_get_cleanup_delay", new_callable=AsyncMock, return_value=0):
            await mgr._cleanup_idle("s1")
        assert "s1" not in mgr.sessions
