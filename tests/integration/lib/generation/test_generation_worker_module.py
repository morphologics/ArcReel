import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from lib.db.models.api_call import ApiCall
from lib.generation.generation_worker import (
    _ORPHAN_RESCAN_LEASE_LOST_MULT,
    DEFAULT_PROVIDER,
    GenerationWorker,
    _extract_provider,
    _read_int_env,
)
from lib.project.task_project_claim import revoke_task_project_claims
from lib.script.script_editor import ScriptEditError
from tests.factories import activate_reference_project
from tests.fakes import bind_safe_session_factory, bind_session_factory
from tests.integration.lib.generation.worker_support import (
    FakeWorkerQueue,
    capacity_table,
    db_queue,
    seed_running_task,
    stub_executors,
    task_status,
    use_worker_project,
)


async def _fixed_projection(_task) -> str:
    return "test"


class TestReadIntEnv:
    def test_default_when_unset(self, monkeypatch):
        monkeypatch.delenv("ARCREEL_INT", raising=False)
        assert _read_int_env("ARCREEL_INT", 3, minimum=1) == 3

    def test_default_when_bad(self, monkeypatch):
        monkeypatch.setenv("ARCREEL_INT", "bad")
        assert _read_int_env("ARCREEL_INT", 3, minimum=1) == 3

    def test_minimum_enforced(self, monkeypatch):
        monkeypatch.setenv("ARCREEL_INT", "0")
        assert _read_int_env("ARCREEL_INT", 3, minimum=2) == 2


@pytest.fixture
async def patch_empty_db(db_factory, monkeypatch):
    """Swap the global async_session_factory for an empty in-memory database, isolating the real database.

    _extract_provider without project_name uses the async_session_factory imported at worker module level to resolve the
    global default provider via ConfigResolver, while video enqueue derivation and request projection late-import global
    names from ``lib.db`` inside the function; without isolation they read the real dev database, and once this machine
    has another ready provider configured, the fallback assertions get polluted.
    """
    bind_session_factory(monkeypatch, db_factory)
    monkeypatch.setattr("lib.generation.generation_worker.async_session_factory", db_factory)
    return db_factory


class TestExtractProvider:
    """_extract_provider is a thin projection of the resolution chain: dispatch by task_type, take .provider_id."""

    @pytest.mark.usefixtures("patch_empty_db")
    async def test_video_payload_identity_is_advisory_only(self):
        """Shot video claiming ignores the old identity in the enqueue payload; with no current config it only falls back to the
        rate-limit default.
        """
        task = {"payload": {"video_provider_i2v": "ark/doubao-seedance-2-0-260128"}, "task_type": "video"}
        assert await _extract_provider(task) == DEFAULT_PROVIDER

    async def test_image_payload_provider(self):
        """Payload carries a historical image_provider -> the projection picks it up."""
        task = {
            "payload": {"image_provider": "gemini-vertex", "image_model": "gemini-3.1-flash-image"},
            "task_type": "storyboard",
        }
        assert await _extract_provider(task) == "gemini-vertex"

    @pytest.mark.usefixtures("patch_empty_db")
    async def test_default_when_unresolvable(self):
        """No project, no payload, no global provider configured -> fall back to DEFAULT_PROVIDER (rate limiting only).

        The global DB must be isolated (patch_empty_db); otherwise it reads the real dev database, and when this machine has
        another ready provider configured auto-resolve returns that provider instead of DEFAULT_PROVIDER, polluting the
        assertion with the local environment.
        """
        task = {"payload": {}}
        assert await _extract_provider(task) == DEFAULT_PROVIDER

    async def test_project_level_video_backend(self, monkeypatch):
        """Project-level video_backend takes precedence over the global default."""
        use_worker_project(monkeypatch, {"video_backend": "ark/doubao-seedance-2-0-260128"})
        task = {"payload": {}, "project_name": "demo", "task_type": "video"}
        assert await _extract_provider(task) == "ark"

    async def test_project_level_image_t2i(self, monkeypatch):
        """The image projection takes the project-level image_provider_t2i via the representative generation_type=t2i."""
        use_worker_project(monkeypatch, {"image_provider_t2i": "gemini-vertex/imagen-3"})
        task = {"payload": {}, "project_name": "demo", "task_type": "storyboard"}
        assert await _extract_provider(task) == "gemini-vertex"

    async def test_reference_video_routes_to_video_lane(self, monkeypatch):
        """The reference_video task_type must resolve video_backend via the video lane, not the image slot.

        The project configures a video_backend (ark) and an image_provider_t2i (gemini-vertex) from different providers.
        reference_video belongs to the video lane, so the claim-time provider projection must take ark; if misjudged as the
        image lane (reading the image slot because task_type != "video"), it would get an image-only provider, and the
        worker on the video lane would immediately mark the task with video_max==0 as "provider does not support video
        generation".
        """
        use_worker_project(
            monkeypatch,
            {
                "video_backend": "ark/doubao-seedance-2-0-260128",
                "image_provider_t2i": "gemini-vertex/imagen-3",
            },
        )
        task = {"payload": {}, "project_name": "demo", "task_type": "reference_video"}
        assert await _extract_provider(task) == "ark"

    async def test_reference_video_prefers_r2v_bucket_provider(self, monkeypatch):
        """When the video-unit-level state cannot be read, fall back to the current r2v config, not the enqueue-time pin in the
        payload.
        """
        use_worker_project(
            monkeypatch,
            {
                "video_backend": "ark/doubao-seedance-2-0-260128",
                "video_provider_r2v": "dashscope/happyhorse-1.1-r2v",
            },
        )
        task = {
            "payload": {"video_provider_r2v": "ark/doubao-seedance-2-0-260128"},
            "project_name": "demo",
            "task_type": "reference_video",
        }
        assert await _extract_provider(task) == "dashscope"

    @pytest.mark.parametrize(
        ("text", "expected_provider"),
        [("@[A] 走进房间", "dashscope"), ("空镜头", "ark")],
    )
    async def test_reference_video_routes_by_hydrated_reference_bucket(
        self, tmp_path, monkeypatch, text, expected_provider
    ):
        """The reference_video projection buckets by the reference images actually available for the unit now: with images ->
        r2v bucket provider, a degraded shot without reference images -> i2v bucket provider, consistent with the bucket
        choice of the execution layer's degradation.
        """
        (tmp_path / "characters").mkdir()
        (tmp_path / "characters" / "A.png").write_bytes(b"image")
        project = activate_reference_project(
            tmp_path,
            {
                "video_provider_i2v": "ark/doubao-seedance-2-0-260128",
                "video_provider_r2v": "dashscope/happyhorse-1.1-r2v",
                "video_generate_audio": True,
                "characters": {"A": {"description": "x", "character_sheet": "characters/A.png"}},
            },
        )
        script = {"video_units": [{"unit_id": "E1U1", "text": text}]}
        pm_cls = type(
            "PM",
            (),
            {
                "load_project": lambda self, name: project,
                "load_script": lambda self, name, filename: script,
                "get_project_path": lambda self, name: tmp_path,
            },
        )
        for target in (
            "lib.generation.generation_worker.get_project_manager",
            "lib.project.project_manager.get_project_manager",
        ):
            monkeypatch.setattr(target, pm_cls)
        task = {
            "payload": {"script_file": "ep1.json"},
            "project_name": "demo",
            "task_type": "reference_video",
            "resource_id": "E1U1",
        }
        assert await _extract_provider(task) == expected_provider

    async def test_reference_video_claim_uses_frozen_task_script_locator(self, tmp_path, monkeypatch):
        project = {
            "video_provider_i2v": "ark/doubao-seedance-2-0-260128",
            "video_provider_r2v": "dashscope/happyhorse-1.1-r2v",
            "video_generate_audio": True,
            "characters": {"A": {"character_sheet": "characters/A.png"}},
        }
        (tmp_path / "characters").mkdir()
        (tmp_path / "characters" / "A.png").write_bytes(b"image")
        scripts = {
            "stale.json": {"video_units": [{"unit_id": "E1U1", "text": "空镜头"}]},
            "frozen.json": {"video_units": [{"unit_id": "E1U1", "text": "@[A] 走进房间"}]},
        }
        pm_cls = type(
            "PM",
            (),
            {
                "load_project": lambda self, name: project,
                "load_script": lambda self, name, filename: scripts[filename],
                "get_project_path": lambda self, name: tmp_path,
            },
        )
        for target in (
            "lib.generation.generation_worker.get_project_manager",
            "lib.project.project_manager.get_project_manager",
        ):
            monkeypatch.setattr(target, pm_cls)
        task = {
            "payload": {"script_file": "stale.json"},
            "script_file": "frozen.json",
            "project_name": "demo",
            "task_type": "reference_video",
            "resource_id": "E1U1",
        }

        assert await _extract_provider(task) == "dashscope"

    async def test_reference_video_script_read_failure_falls_back_to_r2v(self, monkeypatch):
        """When reading the script fails, the projection falls back to the r2v representative bucket and does not bubble up to
        block claiming.
        """

        def _load_script(self, name, filename):
            raise ScriptEditError("broken")

        project = {
            "video_provider_i2v": "ark/doubao-seedance-2-0-260128",
            "video_provider_r2v": "dashscope/happyhorse-1.1-r2v",
        }
        pm_cls = type("PM", (), {"load_project": lambda self, name: project, "load_script": _load_script})
        for target in (
            "lib.generation.generation_worker.get_project_manager",
            "lib.project.project_manager.get_project_manager",
        ):
            monkeypatch.setattr(target, pm_cls)
        task = {
            "payload": {"script_file": "ep1.json"},
            "project_name": "demo",
            "task_type": "reference_video",
            "resource_id": "E1U1",
        }
        assert await _extract_provider(task) == "dashscope"

    async def test_deleted_project_load_failure_falls_back_not_raises(self, monkeypatch):
        """Leftover task pointing at a deleted/unreadable project: even if load_project raises, it must fall back to
        DEFAULT_PROVIDER and never bubble up to block the claim loop (otherwise one bad task would take down the whole
        worker).
        """

        def _raising_pm():
            def _load(self, name):
                raise FileNotFoundError(name)

            return type("PM", (), {"load_project": _load})()

        for target in (
            "lib.generation.generation_worker.get_project_manager",
            "lib.project.project_manager.get_project_manager",
        ):
            monkeypatch.setattr(target, _raising_pm)
        task = {"payload": {}, "project_name": "deleted-proj", "task_type": "video"}
        assert await _extract_provider(task) == DEFAULT_PROVIDER


class TestExtractProviderAlignsWithExecution:
    """M5 projection alignment: the provider_id the worker gets matches the execution layer's resolution for the same
    project/payload.
    """

    async def test_image_alignment(self, monkeypatch):
        from lib.config.resolver import ConfigResolver
        from lib.db import async_session_factory
        from lib.video_runtime.image_resolution import ImageRuntime

        project = {"image_provider_t2i": "openai/gen-1", "image_provider_i2i": "openai/edit-1"}
        use_worker_project(monkeypatch, project)
        task = {"payload": {}, "project_name": "demo", "task_type": "storyboard"}

        worker_provider = await _extract_provider(task)
        resolved, _ = await ImageRuntime(ConfigResolver(async_session_factory)).read_identity(
            project, "t2i", payload={}
        )
        assert worker_provider == resolved.provider_id == "openai"

    async def test_video_alignment(self, monkeypatch):
        from lib.config.resolver import ConfigResolver
        from lib.db import async_session_factory
        from lib.video_runtime.resolution import VideoRuntime

        project = {"video_backend": "ark/doubao-seedance-2-0-260128"}
        use_worker_project(monkeypatch, project)
        task = {"payload": {}, "project_name": "demo", "task_type": "video"}

        worker_provider = await _extract_provider(task)
        read = await VideoRuntime(ConfigResolver(async_session_factory)).read_bucket(project, "i2v", payload={})
        assert worker_provider == read.snapshot.provider_id == "ark"


class TestExecuteTaskPollTimeout:
    """At dispatch, read the global poll timeout once and pass it down in the task dict; only the two video lanes need it."""

    @pytest.fixture
    def patch_settings_db(self, db_factory, monkeypatch):
        @contextlib.asynccontextmanager
        async def _safe_session_factory():
            async with db_factory() as session:
                yield session

        bind_safe_session_factory(monkeypatch, _safe_session_factory)
        return db_factory

    @staticmethod
    def _capture_dispatch(monkeypatch) -> dict[str, Any]:
        captured: dict[str, Any] = {}

        async def _fake_execute(task: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            captured.update(task)
            return {"ok": True}

        monkeypatch.setattr(stub_executors, "generation", _fake_execute)
        return captured

    @staticmethod
    async def _dispatch(task: dict[str, Any]) -> None:
        worker = GenerationWorker(
            queue=FakeWorkerQueue(), executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )
        await worker._process_task({"task_id": "poll-timeout", **task}, claimed_provider_id="ark")

    @pytest.mark.parametrize("task_type", ["video", "reference_video"])
    async def test_video_lanes_carry_configured_timeout(self, patch_settings_db, monkeypatch, task_type):
        from lib.config.service import ConfigService

        async with patch_settings_db() as session:
            await ConfigService(session).set_video_poll_timeout_seconds(7200)
            await session.commit()

        captured = self._capture_dispatch(monkeypatch)
        await self._dispatch({"task_type": task_type})

        assert captured["video_poll_timeout_seconds"] == 7200

    @pytest.mark.usefixtures("patch_settings_db")
    async def test_defaults_when_setting_absent(self, monkeypatch):
        captured = self._capture_dispatch(monkeypatch)
        await self._dispatch({"task_type": "video"})

        assert captured["video_poll_timeout_seconds"] == 3600

    @pytest.mark.usefixtures("patch_settings_db")
    async def test_non_video_lane_is_not_stamped(self, monkeypatch):
        captured = self._capture_dispatch(monkeypatch)
        await self._dispatch({"task_type": "storyboard"})

        assert "video_poll_timeout_seconds" not in captured


class TestGenerationWorker:
    @pytest.mark.asyncio
    async def test_process_task_success_and_failure(self, monkeypatch):
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _fake_execute(task, **_kwargs):
            return {"ok": task["task_id"]}

        monkeypatch.setattr(
            stub_executors,
            "generation",
            _fake_execute,
        )
        await worker._process_task({"task_id": "t1"}, claimed_provider_id="test")
        assert queue.succeeded == [("t1", {"ok": "t1"})]

        async def _raise(_task, **_kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(stub_executors, "generation", _raise)
        await worker._process_task({"task_id": "t2"}, claimed_provider_id="test")
        assert queue.failed
        assert queue.failed[0][0] == "t2"

    @pytest.mark.asyncio
    async def test_reused_video_result_reaches_the_normal_succeeded_terminal_state(self, monkeypatch):
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )
        reused = {
            "version": 2,
            "file_path": "videos/scene_E1S01.mp4",
            "resource_type": "videos",
            "resource_id": "E1S01",
            "reused_existing": True,
        }

        async def _fake_execute(_task, *, claimed_provider_id):
            assert claimed_provider_id
            return reused

        monkeypatch.setattr(stub_executors, "generation", _fake_execute)

        await worker._process_task({"task_id": "task-reuse", "task_type": "video"}, claimed_provider_id="test")

        assert queue.succeeded == [("task-reuse", reused)]
        assert queue.failed == []

    @pytest.mark.asyncio
    async def test_process_reference_task_requeues_when_execution_provider_changes(self, monkeypatch, worker_db):
        """When the execution entry resolves a different provider, do not submit on the old slot; refresh the projection and
        requeue for re-claiming.
        """

        from lib.generation.generation_queue import DispatchProviderChanged

        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _changed(_task, *, claimed_provider_id):
            assert claimed_provider_id == "ark"
            raise DispatchProviderChanged(claimed_provider_id="ark", actual_provider_id="minimax")

        monkeypatch.setattr(stub_executors, "generation", _changed)
        await seed_running_task(worker_db, "ref-provider-changed", task_type="reference_video", resource_id="E1U1")

        await worker._process_task(
            {"task_id": "ref-provider-changed", "task_type": "reference_video"},
            claimed_provider_id="ark",
        )

        assert queue.persisted_providers == [("ref-provider-changed", "minimax")]
        assert await task_status(worker_db, "ref-provider-changed") == "queued"
        assert queue.succeeded == []
        assert queue.failed == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failed_rows", [1, 0])
    @pytest.mark.parametrize("requeue_write_failed", [False, True])
    async def test_process_reference_task_closes_terminal_state_when_provider_requeue_fails(
        self, monkeypatch, worker_db, failed_rows: int, requeue_write_failed: bool
    ):
        from lib.generation.generation_queue import DispatchProviderChanged

        class Queue(FakeWorkerQueue):
            @property
            def session_factory(self):
                if requeue_write_failed:
                    raise OSError("queue write unavailable")
                return super().session_factory

        async def no_wait(_delay):
            pass

        queue = Queue(failed_rows=failed_rows)
        worker = GenerationWorker(
            queue=queue,
            executor=stub_executors.execute,
            resume_executor=stub_executors.execute_resume,
            write_backoff=no_wait,
        )

        async def _changed(_task, *, claimed_provider_id):
            raise DispatchProviderChanged(claimed_provider_id=claimed_provider_id, actual_provider_id="minimax")

        monkeypatch.setattr(stub_executors, "generation", _changed)

        await worker._process_task(
            {"task_id": "ref-provider-changed", "task_type": "reference_video"},
            claimed_provider_id="ark",
        )

        assert queue.succeeded == []
        assert queue.failed == [
            (
                "ref-provider-changed",
                '[dispatch_provider_requeue_failed] {"actual_provider_id": "minimax", "claimed_provider_id": "ark"}',
            )
        ]
        # When the terminal write hits 0 rows the task stays as is and is not re-judged as interrupted
        assert queue.interrupted == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("affected", "expected"), [(1, True), (0, False)])
    async def test_requeue_single_task_reports_guarded_update_result(self, monkeypatch, affected: int, expected: bool):
        from contextlib import asynccontextmanager

        class _Result:
            rowcount = affected

        class _Session:
            async def execute(self, _statement):
                return _Result()

            async def commit(self):
                return None

        @asynccontextmanager
        async def _session_factory():
            yield _Session()

        bind_safe_session_factory(monkeypatch, _session_factory)

        assert (
            await GenerationWorker(
                queue=FakeWorkerQueue(), executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
            )._requeue_single_task("candidate")
            is expected
        )

    @pytest.mark.asyncio
    async def test_requeue_single_task_reports_database_failure(self, monkeypatch):
        def _session_factory() -> contextlib.AbstractAsyncContextManager[object]:
            raise RuntimeError("database unavailable")

        bind_safe_session_factory(monkeypatch, _session_factory)

        with pytest.raises(RuntimeError, match="database unavailable"):
            await GenerationWorker(
                queue=FakeWorkerQueue(),
                executor=stub_executors.execute,
                resume_executor=stub_executors.execute_resume,
                write_backoff=lambda _: asyncio.sleep(0),
            )._requeue_single_task("running")

    @pytest.mark.asyncio
    async def test_process_task_script_edit_error_encodes_key_and_params(self, monkeypatch):
        """When apply_unit_video_assets raises via the async task queue (not the upload_unit_video sync route), error_message
        is stored as a translatable [key] {params} structure rather than the fixed Chinese of str(exc), so the task status
        API rendering by Accept-Language does not leak Chinese to en/vi users; params must be stored too so the rendering side
        can restore the full translation placeholder substitution (e.g. kind/type_name of resolve_items).
        """
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _raise_script_edit_error(_task, **_kwargs):
            raise ScriptEditError(
                "segments must be a list, got dict",
                key="script_edit_items_not_list",
                kind="segments",
                type_name="dict",
            )

        monkeypatch.setattr(
            stub_executors,
            "generation",
            _raise_script_edit_error,
        )
        await worker._process_task({"task_id": "t_script_edit"}, claimed_provider_id="test")
        assert queue.failed
        assert queue.failed[0] == (
            "t_script_edit",
            '[script_edit_items_not_list] {"kind": "segments", "type_name": "dict"}',
        )

    @pytest.mark.parametrize("during_backoff", [False, True])
    async def test_task_whose_project_was_deleted_after_its_last_write_does_not_succeed(self, during_backoff):
        """执行器产出后删除项目，任务不能在首次写库或重试时再报成功。"""

        class Queue(FakeWorkerQueue):
            async def mark_task_succeeded(self, task_id, result, **kwargs):
                if during_backoff and not revoked:
                    raise OSError("database busy")
                return await super().mark_task_succeeded(task_id, result, **kwargs)

        revoked = False

        async def backoff(_delay):
            nonlocal revoked
            revoke_task_project_claims(["t_deleted"])
            revoked = True

        async def execute(task, **_kwargs):
            if not during_backoff:
                revoke_task_project_claims([task["task_id"]])
            return {"ok": True}

        queue = Queue()
        worker = GenerationWorker(
            queue=queue, executor=execute, resume_executor=stub_executors.execute_resume, write_backoff=backoff
        )
        await worker._process_task({"task_id": "t_deleted", "project_name": "demo"}, claimed_provider_id="test")
        assert queue.succeeded == []
        assert queue.failed == [("t_deleted", "[project_deleted_during_task]")]

    @pytest.mark.asyncio
    async def test_process_task_script_edit_error_unregistered_key_falls_back(self, monkeypatch):
        """The two registrations (translation keys in errors.py, the worker encoding table task_failure.FAILURE_CODE_KEYS) are
        kept in sync by convention, not checked at runtime; when a new raise site forgets to register, the KeyError that
        encode_failure throws for an unregistered key must not interrupt mark_task_failed, otherwise the task would hang in
        running instead of reaching a terminal state.
        """
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _raise_unregistered(_task, **_kwargs):
            raise ScriptEditError("尚未登记的错误", key="script_edit_not_yet_registered")

        monkeypatch.setattr(
            stub_executors,
            "generation",
            _raise_unregistered,
        )
        await worker._process_task({"task_id": "t_unregistered"}, claimed_provider_id="test")
        assert queue.failed
        assert queue.failed[0] == ("t_unregistered", "[script_edit_error]")

    @pytest.mark.asyncio
    async def test_process_task_script_edit_error_circular_params_falls_back(self, monkeypatch):
        """When params contain a circular reference json.dumps raises ValueError (not TypeError); the same degradation path
        must catch this branch too, otherwise the serialization failure still interrupts mark_task_failed and the task hangs
        in running.
        """
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _raise_circular_params(_task, **_kwargs):
            circular: dict[str, Any] = {}
            circular["self"] = circular
            raise ScriptEditError(
                "generated_assets must be a dict",
                key="script_edit_generated_assets_invalid",
                circular=circular,
            )

        monkeypatch.setattr(
            stub_executors,
            "generation",
            _raise_circular_params,
        )
        await worker._process_task({"task_id": "t_circular"}, claimed_provider_id="test")
        assert queue.failed
        assert queue.failed[0] == ("t_circular", "[script_edit_error]")

    @pytest.mark.asyncio
    async def test_process_task_executor_cancelled_error_lands_cancelled(self, worker_db):
        """Executor raises CancelledError (process-level interruption): the task does not stay running; it lands cancelled and
        the error is re-raised.
        """
        await seed_running_task(worker_db, "tc", task_type="storyboard", media_type="image")

        async def _cancelled(_task, *, claimed_provider_id):
            raise asyncio.CancelledError

        worker = GenerationWorker(
            queue=db_queue(worker_db),
            provider_projection=_fixed_projection,
            executor=_cancelled,
            resume_executor=stub_executors.execute_resume,
        )
        with pytest.raises(asyncio.CancelledError):
            await worker._process_task({"task_id": "tc", "media_type": "image"}, claimed_provider_id="test")

        assert await task_status(worker_db, "tc") == "cancelled"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", ["succeeded", "failed"])
    async def test_process_task_zero_row_terminal_write_leaves_task_untouched(self, worker_db, outcome: str):
        """Terminal write hits 0 rows (task no longer running): the write has no effect and the task is not re-judged as
        cancelled.
        """
        # Row is queued: the terminal-write guard only lets running through, while the interruption fallback would flip queued
        # to cancelled
        await seed_running_task(worker_db, "t0rows", status="queued", started_at=None)

        async def _execute(_task, *, claimed_provider_id):
            if outcome == "failed":
                raise RuntimeError("boom")
            return {"result": "ok"}

        worker = GenerationWorker(
            queue=db_queue(worker_db),
            provider_projection=_fixed_projection,
            executor=_execute,
            resume_executor=stub_executors.execute_resume,
        )
        await worker._process_task({"task_id": "t0rows", "media_type": "video"}, claimed_provider_id="test")

        assert await task_status(worker_db, "t0rows") == "queued"

    @pytest.mark.asyncio
    async def test_stop_waits_for_running_task_to_finish_as_succeeded(self, concurrent_session_factory, monkeypatch):
        """Service shutdown does not cancel running tasks: stop waits for them to finish, the task lands succeeded, and stays
        running throughout shutdown.
        """
        bind_safe_session_factory(monkeypatch, concurrent_session_factory)
        worker_db = concurrent_session_factory
        await seed_running_task(
            worker_db, "shutdown-run", task_type="storyboard", media_type="image", status="queued", provider_id="ark"
        )
        started = asyncio.Event()
        draining = asyncio.Event()
        release = asyncio.Event()

        async def _execute(_task, *, claimed_provider_id):
            execution = asyncio.current_task()
            assert execution is not None
            add_done_callback = execution.add_done_callback

            def observe_drain(callback, **kwargs):
                add_done_callback(callback, **kwargs)
                draining.set()

            monkeypatch.setattr(execution, "add_done_callback", observe_drain)
            started.set()
            await release.wait()
            return {"ok": True}

        worker = GenerationWorker(
            queue=db_queue(worker_db),
            provider_projection=_fixed_projection,
            executor=_execute,
            resume_executor=stub_executors.execute_resume,
        )
        worker.heartbeat_interval = 0.01
        worker.poll_interval = 0.01
        await worker.start()
        await asyncio.wait_for(started.wait(), timeout=3)
        worker.stop_admission()
        stopping = asyncio.create_task(worker.stop())
        try:
            await asyncio.wait_for(draining.wait(), timeout=3)
            assert await task_status(worker_db, "shutdown-run") == "running"
            assert not stopping.done()
        finally:
            release.set()
            await asyncio.wait_for(stopping, timeout=3)
        assert await task_status(worker_db, "shutdown-run") == "succeeded"

    @pytest.mark.asyncio
    async def test_drain_finished_tasks_absorbs_cancelled_error(self):
        """An interrupted execution is drained: no raise, removed from the occupancy ledger, and the drain side lands the
        terminal state as fallback.
        """
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _long():
            await asyncio.sleep(10)

        t = asyncio.create_task(_long())
        t.cancel()
        # Drive to done(cancelled), swallowing the cancellation result
        await asyncio.gather(t, return_exceptions=True)
        assert t.cancelled()
        worker._slots.register("test", "video", "tid", t)

        # Check .cancelled() synchronously: no await, no CancelledError, the task has already been removed by drain.
        await worker._drain_finished_tasks()
        assert worker._slots.occupied("test", "video") == 0
        # When the subtask has no chance to land its own terminal state, the drain side lands it as fallback.
        assert queue.interrupted == ["tid"]

    @pytest.mark.asyncio
    async def test_drain_finished_tasks_drains_success_and_failure(self):
        """Non-interruption path: a successful task goes through .result() without exception, a failed task through the
        except branch; neither triggers the fallback.
        """
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _ok():
            return "done"

        async def _boom():
            raise RuntimeError("boom")

        ok_t = asyncio.create_task(_ok())
        boom_t = asyncio.create_task(_boom())
        await asyncio.gather(ok_t, boom_t, return_exceptions=True)
        worker._slots.register("test", "image", "ok", ok_t)
        worker._slots.register("test", "video", "boom", boom_t)

        await worker._drain_finished_tasks()
        assert worker._slots.occupied("test", "image") == 0
        assert worker._slots.occupied("test", "video") == 0
        assert queue.interrupted == []

    @pytest.mark.asyncio
    async def test_drain_fallback_terminal_write_failure_does_not_propagate(self):
        """When the drain-side fallback terminal write itself raises, only warn and do not bubble up (do not kill the main loop)."""

        class _RaisingQueue(FakeWorkerQueue):
            async def mark_task_interrupted(self, task_id):
                raise RuntimeError("db down")

        queue = _RaisingQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _long():
            await asyncio.sleep(10)

        t = asyncio.create_task(_long())
        t.cancel()
        # Drive to done(cancelled), swallowing the cancellation result
        await asyncio.gather(t, return_exceptions=True)
        assert t.cancelled()
        worker._slots.register("test", "video", "tid", t)

        # The fallback error is swallowed by except; drain does not raise and the task is still removed
        await worker._drain_finished_tasks()
        assert worker._slots.occupied("test", "video") == 0

    @pytest.mark.asyncio
    async def test_drain_lands_cancelled_when_interruption_hits_before_process_task_try(self, monkeypatch):
        """Interruption before _process_task enters try (the coroutine has not started running yet): the drain side lands the
        terminal state as fallback.
        """
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue,
            executor=stub_executors.execute,
            resume_executor=stub_executors.execute_resume,
        )
        worker.heartbeat_interval = 0.01
        worker.poll_interval = 0.01

        async def _execute(_task, **_kwargs):
            raise AssertionError("execute 不应被调用：打断在协程开始执行之前就到")

        monkeypatch.setattr(stub_executors, "generation", _execute)

        t = asyncio.create_task(
            worker._process_task({"task_id": "tid", "media_type": "video"}, claimed_provider_id="test"),
            name="generation-video-tid",
        )
        worker._slots.register("test", "video", "tid", t)
        t.cancel()

        await worker.start()
        await asyncio.wait_for(queue.claim_after_interruption.wait(), timeout=2.0)

        # _process_task had no chance to land the terminal state (interrupted before try) -> drain-side fallback
        assert queue.interrupted == ["tid"]
        # The main loop is still alive
        assert worker._main_task is not None
        assert not worker._main_task.done()

        await asyncio.wait_for(worker.stop(), timeout=2.0)

    @pytest.mark.asyncio
    async def test_run_loop_survives_inflight_task_interruption(self, monkeypatch):
        """A single execution is interrupted: the task lands in a terminal state, but the worker main loop does not exit; only
        an explicit stop exits it.
        """
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )
        worker.heartbeat_interval = 0.01
        worker.poll_interval = 0.01

        started = asyncio.Event()

        async def _block(_task, **_kwargs):
            started.set()
            await asyncio.sleep(10)

        monkeypatch.setattr(stub_executors, "generation", _block)

        t = asyncio.create_task(
            worker._process_task({"task_id": "tid", "media_type": "video"}, claimed_provider_id="test"),
            name="generation-video-tid",
        )
        worker._slots.register("test", "video", "tid", t)

        await worker.start()
        # Make sure _process_task has entered execute (_extract_provider is done)
        await started.wait()

        t.cancel()
        await asyncio.wait_for(queue.claim_after_interruption.wait(), timeout=2.0)

        # After _process_task lands its own terminal state, the drain side falls back once more; the guard makes the second
        # time side-effect free
        assert set(queue.interrupted) == {"tid"}
        # The main loop is still alive after absorbing CancelledError
        assert worker._main_task is not None
        assert not worker._main_task.done()

        await asyncio.wait_for(worker.stop(), timeout=2.0)
        assert worker._main_task is None
        assert queue.released

    @pytest.mark.asyncio
    async def test_run_loop_survives_consecutive_interruptions_and_keeps_claiming(self, monkeypatch):
        """After several inflight executions are interrupted in a row, the main loop stays alive and can keep claiming new
        tasks.
        """

        class _GatedQueue(FakeWorkerQueue):
            def __init__(self):
                super().__init__()
                self.allow_new = False
                self.new_dispatched = False

            async def claim_next_task(self, media_type, **_kwargs):
                if self.allow_new and not self.new_dispatched and media_type == "image":
                    self.new_dispatched = True
                    return {
                        "task_id": "fresh-img",
                        "task_type": "gen_image",
                        "media_type": "image",
                        "payload": {"image_provider": "gemini-aistudio"},
                    }
                return None

        queue = _GatedQueue()
        worker = GenerationWorker(
            queue=queue,
            capacity=capacity_table({"gemini-aistudio": {"image": 5, "video": 3}}),
            executor=stub_executors.execute,
            resume_executor=stub_executors.execute_resume,
        )
        worker.heartbeat_interval = 0.01
        worker.poll_interval = 0.01

        release = asyncio.Event()
        fresh_started = asyncio.Event()
        entered: set[str] = set()
        all_entered = asyncio.Event()

        async def _block(task, **_kwargs):
            entered.add(task["task_id"])
            if task["task_id"] == "fresh-img":
                fresh_started.set()
            if set(vid_ids) <= entered:
                all_entered.set()
            await release.wait()
            return {"ok": True}

        monkeypatch.setattr(stub_executors, "generation", _block)

        vid_ids = ["vid-0", "vid-1", "vid-2"]
        running: list[asyncio.Task] = []
        for tid in vid_ids:
            t = asyncio.create_task(
                worker._process_task({"task_id": tid, "media_type": "video"}, claimed_provider_id="test"),
                name=f"generation-video-{tid}",
            )
            worker._slots.register("gemini-aistudio", "video", tid, t)
            running.append(t)

        await worker.start()
        await all_entered.wait()

        for t in running:
            t.cancel()
        await asyncio.gather(*running, return_exceptions=True)

        # Main loop alive + all three tasks in a terminal state
        assert worker._main_task is not None
        assert not worker._main_task.done()
        assert set(vid_ids) <= set(queue.interrupted)

        # After the interruptions it can still claim and dispatch new tasks
        queue.allow_new = True
        await asyncio.wait_for(fresh_started.wait(), timeout=2.0)
        assert queue.new_dispatched is True
        assert "fresh-img" in worker._slots.active_task_ids()

        # Wrap-up: release fresh-img, then stop normally
        release.set()
        await asyncio.wait_for(worker.stop(), timeout=2.0)
        assert queue.released

    @pytest.mark.asyncio
    async def test_start_stop_run_loop_releases_lease(self):
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )
        worker.heartbeat_interval = 0.01
        worker.poll_interval = 0.01

        await worker.start()
        await asyncio.sleep(0.05)
        await worker.stop()

        assert queue.released
        assert worker._main_task is None

    @pytest.mark.asyncio
    async def test_run_loop_survives_lease_renewal_error_and_keeps_claiming(self):
        """续约 lease 时连接池超时之类的错误只让这一轮失败，主循环继续续约、继续认领。"""

        class _FlakyLeaseQueue(FakeWorkerQueue):
            def __init__(self):
                super().__init__()
                self.renewals = 0
                self.claims = 0
                self.claimed_after_error = asyncio.Event()

            async def acquire_or_renew_worker_lease(self, name, owner_id, ttl_seconds):
                self.renewals += 1
                if self.renewals == 2:
                    raise TimeoutError("QueuePool limit reached")
                return True

            async def claim_next_task(self, media_type, **_kwargs):
                self.claims += 1
                if self.renewals > 2:
                    self.claimed_after_error.set()
                return

        queue = _FlakyLeaseQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )
        worker.heartbeat_interval = 0.01
        worker.poll_interval = 0.01

        await worker.start()
        await asyncio.wait_for(queue.claimed_after_error.wait(), timeout=2.0)
        assert worker._main_task is not None
        assert not worker._main_task.done()
        assert not queue.released
        await worker.stop()

        assert queue.released

    @pytest.mark.asyncio
    async def test_cycle_error_after_claim_rescans_orphans_and_settles_claimed_task(self):
        """认领之后、登记进槽位之前抛错：这条 running 行由下一次持有 lease 时的孤儿重扫收口。"""

        class _ClaimOnceQueue(FakeWorkerQueue):
            def __init__(self):
                super().__init__()
                self.orphan_scans = 0
                self.settled = asyncio.Event()
                self._pending = [{"task_id": "img-stuck", "task_type": "gen_image", "media_type": "image"}]

            async def claim_next_task(self, media_type, **_kwargs):
                if not self._pending:
                    return None
                task = self._pending.pop()
                # Claiming sets the row to running: the later orphan scan sees it in the database.
                self._orphans.append({**task, "status": "running"})
                return task

            async def list_orphan_tasks_on_start(self):
                self.orphan_scans += 1
                return [t for t in self._orphans if t["task_id"] not in {tid for tid, _ in self.failed}]

            async def mark_task_failed(self, task_id, error):
                result = await super().mark_task_failed(task_id, error)
                self.settled.set()
                return result

        projections = 0

        async def _flaky_projection(_task) -> str:
            nonlocal projections
            projections += 1
            if projections == 1:
                raise TimeoutError("QueuePool limit reached")
            return "test"

        async def _settle(*, taskless_started_before: datetime | None) -> int:
            return 0

        queue = _ClaimOnceQueue()
        worker = GenerationWorker(
            queue=queue,
            capacity=capacity_table({"test": {"image": 1}}),
            provider_projection=_flaky_projection,
            lanes=("image",),
            executor=stub_executors.execute,
            resume_executor=stub_executors.execute_resume,
            settle_interrupted_calls=_settle,
        )
        worker.heartbeat_interval = 0.01
        worker.poll_interval = 0.01

        await worker.start()
        try:
            await asyncio.wait_for(queue.settled.wait(), timeout=2.0)
        finally:
            await worker.stop()

        assert queue.orphan_scans >= 2, "出错后下一次持有 lease 时应重扫孤儿"
        assert [tid for tid, _ in queue.failed] == ["img-stuck"]
        assert "[restart_lost_image]" in queue.failed[0][1]

    @pytest.mark.asyncio
    async def test_claim_tasks_dispatches_to_correct_pool(self, monkeypatch):
        """Tasks are dispatched to the correct provider slot."""

        class _ClaimableQueue(FakeWorkerQueue):
            def __init__(self):
                super().__init__()
                self._tasks = [
                    {
                        "task_id": "img1",
                        "task_type": "gen_image",
                        "media_type": "image",
                        "payload": {"image_provider": "gemini-aistudio"},
                    },
                    {
                        "task_id": "vid1",
                        "task_type": "gen_video",
                        "media_type": "video",
                        "payload": {"video_provider_i2v": "ark/doubao-seedance-2-0-260128"},
                    },
                ]

            async def claim_next_task(self, media_type, **_kwargs):
                for i, t in enumerate(self._tasks):
                    if t["media_type"] == media_type:
                        return self._tasks.pop(i)
                return None

        queue = _ClaimableQueue()
        worker = GenerationWorker(
            queue=queue,
            capacity=capacity_table({"gemini-aistudio": {"image": 3, "video": 2}, "ark": {"image": 0, "video": 2}}),
            executor=stub_executors.execute,
            resume_executor=stub_executors.execute_resume,
        )

        async def _fake_execute(task, **_kwargs):
            return {"ok": True}

        monkeypatch.setattr(
            stub_executors,
            "generation",
            _fake_execute,
        )

        claimed = await worker._claim_tasks()
        assert claimed
        assert worker._slots.occupied("gemini-aistudio", "image") == 1
        assert worker._slots.occupied("ark", "video") == 1
        assert worker._slots.active_task_ids() == {"img1", "vid1"}

        # Wait for tasks to complete
        await asyncio.gather(*worker._slots.all_active_tasks(), return_exceptions=True)

    # ------------------------------------------------------------------
    # _pool_full_providers
    # ------------------------------------------------------------------
    def test_pool_full_providers_sources_from_occupancy_with_cap_guard(self):
        """The pool-full blacklist source = providers with occupancy; the cap==0 guard short-circuits running occupancy on a
        downgraded lane.

        In the new design the blacklist source is ``occupied_providers``; providers without occupancy never reach the
        ``cap > 0`` guard, so the only reachable case for the guard is "occupied + cap==0" (a reload while running
        downgrades a lane to unsupported). Such providers must *not* enter the blacklist: their running tasks are drained by
        the main loop, and new tasks take the cap==0 fail-fast in ``_claim_tasks`` rather than being silently dropped by SQL.
        """
        loop = asyncio.new_event_loop()
        dummy = loop.create_future()
        dummy.set_result(None)

        worker = GenerationWorker(
            queue=FakeWorkerQueue(),
            capacity=capacity_table(
                {
                    "full": {"image": 1, "video": 0},
                    "roomy": {"image": 2, "video": 0},
                    "downgraded": {"image": 0, "video": 0},
                }
            ),
            executor=stub_executors.execute,
            resume_executor=stub_executors.execute_resume,
        )
        # All three providers have occupancy on the image lane -> all enter occupied_providers and all reach the guard
        worker._slots.register("full", "image", "t-full", dummy)
        worker._slots.register("roomy", "image", "t-roomy", dummy)
        worker._slots.register("downgraded", "image", "t-down", dummy)

        full_image = worker._pool_full_providers("image")
        assert "full" in full_image, "cap>0 且占满应进黑名单"
        assert "roomy" not in full_image, "cap>0 但有空不进黑名单"
        # Key point: the guard really runs; downgraded has occupancy -> reaches the cap>0 guard -> short-circuit excluded.
        # A literal port of the old test (a cap==0 provider with no occupancy) would not be in occupied_providers at all,
        # the guard would never run a single line, and the test would "pass falsely".
        assert "downgraded" not in full_image, "cap==0 守卫必须短路，不让降级 lane 进黑名单"

        # The video lane has no occupancy at all -> blacklist is empty (cannot be "full" without occupancy)
        assert worker._pool_full_providers("video") == frozenset()
        loop.close()


class _CountingProjection:
    """Stand-in that derives the provider from the project's current state: returns ``current`` and records the derived
    tasks.
    """

    def __init__(self, current: str) -> None:
        self.current = current
        self.calls: list[str] = []

    async def __call__(self, task: dict[str, Any]) -> str:
        self.calls.append(task["task_id"])
        return self.current


async def _seed_queued(
    factory, task_id: str, *, media_type: str, task_type: str, provider_id: str | None, order: int
) -> None:
    await seed_running_task(
        factory,
        task_id,
        task_type=task_type,
        media_type=media_type,
        resource_id=f"E1U{order}",
        status="queued",
        started_at=None,
        queued_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=order),
        provider_id=provider_id,
    )


async def _task_row(factory, task_id: str) -> dict[str, Any]:
    from lib.db.models.task import Task

    async with factory() as session:
        row = await session.get(Task, task_id)
        assert row is not None
        return {"status": row.status, "provider_id": row.provider_id, "queued_at": row.queued_at}


# (media_type, task_type): representative tasks for the image, audio and video media types; video also covers
# reference-to-video.
_MEDIA_TASKS = [
    pytest.param("image", "storyboard", id="image"),
    pytest.param("audio", "tts", id="audio"),
    pytest.param("video", "video", id="video"),
    pytest.param("video", "reference_video", id="reference_video"),
]


class _GatedExecution:
    """Execution stand-in: releases executions only after the claim cycle ends, recording the claim slot each execution
    receives.

    In-memory database sessions share one connection; if an execution's write interleaves with the next claim in the
    same cycle, that claim's rollback undoes it too; the release handshake makes them happen one after the other. When
    ``drift_to`` is given, a claim slot different from it raises as execution-entry drift.
    """

    def __init__(self, *, drift_to: str | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self._drift_to = drift_to
        self._released = asyncio.Event()

    async def __call__(self, task: dict[str, Any], *, claimed_provider_id: str) -> dict[str, Any]:
        from lib.generation.generation_queue import ensure_dispatch_provider

        await self._released.wait()
        self.calls.append((task["task_id"], claimed_provider_id))
        if self._drift_to is not None:
            ensure_dispatch_provider(claimed_provider_id, self._drift_to)
        return {"ok": True}

    async def cycle(self, worker: GenerationWorker, *, keep: tuple[asyncio.Future[Any], ...] = ()) -> None:
        """Run one claim cycle, release and wait for the executions dispatched this cycle (``keep`` is the placeholder occupancy
        the test registered itself).
        """
        await worker._claim_tasks()
        self._released.set()
        await asyncio.gather(*[t for t in worker._slots.all_active_tasks() if t not in keep])
        await worker._drain_finished_tasks()
        self._released.clear()


class TestClaimByRecordedProvider:
    """Image, audio and video claiming only uses the provider recorded at enqueue time for pool-full filtering and slot
    ownership; the project's current state is checked by the execution entry.
    """

    @staticmethod
    def _worker(queue, projection, limits: dict[str, dict[str, int]], media_type: str) -> GenerationWorker:
        return GenerationWorker(
            queue=queue,
            capacity=capacity_table(limits),
            provider_projection=projection,
            lanes=(media_type,),
            executor=stub_executors.execute,
            resume_executor=stub_executors.execute_resume,
        )

    @pytest.mark.parametrize(("media_type", "task_type"), _MEDIA_TASKS)
    @pytest.mark.parametrize("queued", [5, 50])
    async def test_full_pool_claim_cycle_projects_no_queued_task(
        self, worker_db, media_type: str, task_type: str, queued: int
    ):
        projection = _CountingProjection("ark")
        worker = self._worker(db_queue(worker_db), projection, {"ark": {media_type: 1}}, media_type)
        occupier = asyncio.get_running_loop().create_future()
        worker._slots.register("ark", media_type, "running", occupier)
        for n in range(queued):
            await _seed_queued(
                worker_db, f"task-{n}", media_type=media_type, task_type=task_type, provider_id="ark", order=n
            )
        try:
            claimed = await worker._claim_tasks()
        finally:
            occupier.cancel()

        assert claimed is False
        assert projection.calls == []
        assert {(await _task_row(worker_db, f"task-{n}"))["status"] for n in range(queued)} == {"queued"}

    @pytest.mark.parametrize(("media_type", "task_type"), _MEDIA_TASKS)
    async def test_claim_runs_recorded_provider_without_projecting(
        self, monkeypatch, worker_db, media_type: str, task_type: str
    ):
        execution = _GatedExecution()
        monkeypatch.setattr(stub_executors, "generation", execution)
        projection = _CountingProjection("minimax")
        worker = self._worker(db_queue(worker_db), projection, {"ark": {media_type: 1}}, media_type)
        await _seed_queued(
            worker_db, "task-recorded", media_type=media_type, task_type=task_type, provider_id="ark", order=0
        )

        await execution.cycle(worker)

        assert projection.calls == []
        assert execution.calls == [("task-recorded", "ark")]
        assert (await _task_row(worker_db, "task-recorded"))["status"] == "succeeded"

    @pytest.mark.parametrize(("media_type", "task_type"), _MEDIA_TASKS)
    async def test_legacy_task_without_recorded_provider_is_projected_once_and_recorded(
        self, monkeypatch, worker_db, media_type: str, task_type: str
    ):
        execution = _GatedExecution()
        monkeypatch.setattr(stub_executors, "generation", execution)
        projection = _CountingProjection("minimax")
        worker = self._worker(db_queue(worker_db), projection, {"minimax": {media_type: 1}}, media_type)
        await _seed_queued(
            worker_db, "task-legacy", media_type=media_type, task_type=task_type, provider_id=None, order=0
        )

        await execution.cycle(worker)

        assert projection.calls == ["task-legacy"]
        assert execution.calls == [("task-legacy", "minimax")]
        row = await _task_row(worker_db, "task-legacy")
        assert (row["status"], row["provider_id"]) == ("succeeded", "minimax")

    @pytest.mark.parametrize(("media_type", "task_type"), _MEDIA_TASKS)
    async def test_legacy_task_projected_into_full_pool_is_recorded_and_not_projected_again(
        self, monkeypatch, worker_db, media_type: str, task_type: str
    ):
        execution = _GatedExecution()
        monkeypatch.setattr(stub_executors, "generation", execution)
        projection = _CountingProjection("minimax")
        worker = self._worker(
            db_queue(worker_db), projection, {"minimax": {media_type: 1}, "ark": {media_type: 1}}, media_type
        )
        occupier = asyncio.get_running_loop().create_future()
        worker._slots.register("minimax", media_type, "running", occupier)
        await _seed_queued(
            worker_db, "task-legacy", media_type=media_type, task_type=task_type, provider_id=None, order=0
        )
        await _seed_queued(
            worker_db, "task-ready", media_type=media_type, task_type=task_type, provider_id="ark", order=1
        )
        try:
            for _cycle in range(2):
                await execution.cycle(worker, keep=(occupier,))
        finally:
            occupier.cancel()

        assert projection.calls == ["task-legacy"]
        legacy = await _task_row(worker_db, "task-legacy")
        assert (legacy["status"], legacy["provider_id"]) == ("queued", "minimax")
        assert execution.calls == [("task-ready", "ark")]

    @pytest.mark.parametrize(("media_type", "task_type"), _MEDIA_TASKS)
    async def test_recorded_provider_that_no_longer_supports_the_media_is_projected_once_and_recorded(
        self, monkeypatch, worker_db, media_type: str, task_type: str
    ):
        """The recorded provider dropped that media capability while queued: derive once from the current state and write
        back; the task is not judged provider_unsupported_media.
        """
        execution = _GatedExecution()
        monkeypatch.setattr(stub_executors, "generation", execution)
        projection = _CountingProjection("minimax")
        worker = self._worker(
            db_queue(worker_db), projection, {"custom": {media_type: 0}, "minimax": {media_type: 1}}, media_type
        )
        await _seed_queued(
            worker_db, "task-stale", media_type=media_type, task_type=task_type, provider_id="custom", order=0
        )

        await execution.cycle(worker)

        assert projection.calls == ["task-stale"]
        assert execution.calls == [("task-stale", "minimax")]
        row = await _task_row(worker_db, "task-stale")
        assert (row["status"], row["provider_id"]) == ("succeeded", "minimax")

    @pytest.mark.parametrize(("media_type", "task_type"), _MEDIA_TASKS)
    async def test_provider_edited_while_queued_is_requeued_by_execution_entry_then_runs_on_new_slot(
        self, monkeypatch, worker_db, media_type: str, task_type: str
    ):
        """The project changed provider: claiming still takes the recorded slot; the execution entry detects the drift, updates
        the record and requeues in place, and the next cycle uses the new slot.
        """
        execution = _GatedExecution(drift_to="grok")
        monkeypatch.setattr(stub_executors, "generation", execution)
        projection = _CountingProjection("grok")
        worker = self._worker(
            db_queue(worker_db), projection, {"ark": {media_type: 1}, "grok": {media_type: 1}}, media_type
        )
        await _seed_queued(
            worker_db, "task-edited", media_type=media_type, task_type=task_type, provider_id="ark", order=1
        )
        # A task queued after it that already records the new provider: after the requeue the edited task is still ahead of
        # it and gets the new slot first.
        await _seed_queued(
            worker_db, "task-later", media_type=media_type, task_type=task_type, provider_id="grok", order=2
        )
        queued_at = (await _task_row(worker_db, "task-edited"))["queued_at"]
        occupier = asyncio.get_running_loop().create_future()
        worker._slots.register("grok", media_type, "running", occupier)

        try:
            await execution.cycle(worker, keep=(occupier,))
        finally:
            occupier.cancel()
        await worker._drain_finished_tasks()

        assert await _task_row(worker_db, "task-edited") == {
            "status": "queued",
            "provider_id": "grok",
            "queued_at": queued_at,
        }

        await execution.cycle(worker)

        assert execution.calls == [("task-edited", "ark"), ("task-edited", "grok")]
        assert projection.calls == []
        assert (await _task_row(worker_db, "task-edited"))["status"] == "succeeded"
        assert (await _task_row(worker_db, "task-later"))["status"] == "queued"


class TestOrphanOnceAndLeaseFlap:
    """One-off orphan scan + lease flap threshold."""

    def _build_worker(self) -> tuple[GenerationWorker, FakeWorkerQueue, list[int]]:
        """Build a worker; returns (worker, queue, scan_count). scan_count records the number of scans."""
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )
        scan_count: list[int] = []

        async def _spy_scan():
            scan_count.append(1)

        # Replace the orphan scan entry with a spy, to assert the scan count precisely
        worker._recovery.handle_orphans = _spy_scan
        return worker, queue, scan_count

    @pytest.mark.asyncio
    async def test_orphan_scanned_once_on_first_lease_acquire(self):
        worker, _, scan_count = self._build_worker()
        worker._owns_lease = True
        worker._orphan_handled_once = False

        # Simulate that guard in the main loop
        if worker._owns_lease and not worker._orphan_handled_once:
            await worker._recovery.handle_orphans()
            worker._orphan_handled_once = True

        assert len(scan_count) == 1
        assert worker._orphan_handled_once is True

    @pytest.mark.asyncio
    async def test_orphan_not_rescanned_in_steady_state(self):
        """Holding the lease steadily over several main-loop ticks: only 1 scan."""
        worker, _, scan_count = self._build_worker()
        worker._owns_lease = True

        for _ in range(5):
            if worker._owns_lease and not worker._orphan_handled_once:
                await worker._recovery.handle_orphans()
                worker._orphan_handled_once = True

        assert len(scan_count) == 1

    @pytest.mark.asyncio
    async def test_orphan_does_not_rescan_on_short_lease_flap(self):
        """Lease flap < lease_ttl: no rescan."""
        worker, _, scan_count = self._build_worker()
        worker.lease_ttl = 10.0

        # Scan once on first getting the lease
        worker._owns_lease = True
        await worker._recovery.handle_orphans()
        worker._orphan_handled_once = True

        # Simulate losing the lease and getting it back 1 second later (short flap)
        import time as _time

        worker._lease_lost_monotonic = _time.monotonic() - 1.0
        # Apply the logic fragment from _run_loop
        lost_duration = _time.monotonic() - worker._lease_lost_monotonic
        if lost_duration > worker.lease_ttl * _ORPHAN_RESCAN_LEASE_LOST_MULT:
            worker._orphan_handled_once = False
        worker._lease_lost_monotonic = None

        # The flap is far shorter than 30s, still handled_once
        assert worker._orphan_handled_once is True
        if worker._owns_lease and not worker._orphan_handled_once:
            await worker._recovery.handle_orphans()
        assert len(scan_count) == 1, "短 flap 不应重扫"

    @pytest.mark.asyncio
    async def test_orphan_does_not_rescan_below_3x_ttl(self):
        """lease_ttl < lost < 3 x lease_ttl: still no rescan (boundary)."""
        worker, _, scan_count = self._build_worker()
        worker.lease_ttl = 10.0

        worker._owns_lease = True
        await worker._recovery.handle_orphans()
        worker._orphan_handled_once = True

        import time as _time

        # lost = 15s (between ttl=10s and 3 x ttl=30s)
        worker._lease_lost_monotonic = _time.monotonic() - 15.0
        lost_duration = _time.monotonic() - worker._lease_lost_monotonic
        if lost_duration > worker.lease_ttl * _ORPHAN_RESCAN_LEASE_LOST_MULT:
            worker._orphan_handled_once = False
        worker._lease_lost_monotonic = None

        assert worker._orphan_handled_once is True
        if worker._owns_lease and not worker._orphan_handled_once:
            await worker._recovery.handle_orphans()
        assert len(scan_count) == 1, "15s 仍 < 3×ttl=30s，不应重扫"

    @pytest.mark.asyncio
    async def test_orphan_rescans_after_real_lease_handoff(self):
        """lost > 3 x lease_ttl: reset the switch, rescan next time."""
        worker, _, scan_count = self._build_worker()
        worker.lease_ttl = 10.0

        worker._owns_lease = True
        await worker._recovery.handle_orphans()
        worker._orphan_handled_once = True

        import time as _time

        # lost = 40s > 30s threshold, assume another process held the lease
        worker._lease_lost_monotonic = _time.monotonic() - 40.0
        lost_duration = _time.monotonic() - worker._lease_lost_monotonic
        if lost_duration > worker.lease_ttl * _ORPHAN_RESCAN_LEASE_LOST_MULT:
            worker._orphan_handled_once = False
        worker._lease_lost_monotonic = None

        assert worker._orphan_handled_once is False
        if worker._owns_lease and not worker._orphan_handled_once:
            await worker._recovery.handle_orphans()
            worker._orphan_handled_once = True
        assert len(scan_count) == 2, "lost 超过 3×ttl 应重扫一次"


class TestStartupInterruptedCallSettlement:
    """Startup settlement hangs next to orphan handling: runs only once per lease, and after orphan handling."""

    class _CyclingQueue(FakeWorkerQueue):
        """Set an event after a number of claim rounds, so the test waits until the main loop has really turned a few times
        before asserting.
        """

        def __init__(self, cycles: int = 3):
            super().__init__()
            self._target_cycles = cycles
            self._cycles = 0
            self.cycled = asyncio.Event()

        async def claim_next_task(self, media_type, **_kwargs):
            if media_type == "image":
                self._cycles += 1
                if self._cycles >= self._target_cycles:
                    self.cycled.set()
            return

    async def _run_until_settled(self, worker, queue) -> None:
        worker.heartbeat_interval = 0.01
        worker.poll_interval = 0.01
        await worker.start()
        try:
            await asyncio.wait_for(queue.cycled.wait(), timeout=5)
        finally:
            await worker.stop()

    @pytest.mark.asyncio
    async def test_settles_once_and_after_orphan_handling(self):
        queue = self._CyclingQueue()
        queue._orphans = [
            {"task_id": "orphan-image", "status": "running", "task_type": "gen_image", "media_type": "image"}
        ]
        seen_failed_orphans: list[list[str]] = []

        async def _settle(*, taskless_started_before: datetime | None) -> int:
            seen_failed_orphans.append([task_id for task_id, _error in queue.failed])
            return 0

        worker = GenerationWorker(
            queue=queue,
            settle_interrupted_calls=_settle,
            executor=stub_executors.execute,
            resume_executor=stub_executors.execute_resume,
        )
        await self._run_until_settled(worker, queue)

        assert seen_failed_orphans == [["orphan-image"]], "收口只跑一次，且孤儿已先被处理"

    @pytest.mark.asyncio
    async def test_rescan_after_lease_loss_keeps_taskless_calls(self):
        """The first settlement only takes task-less rows started before the worker was constructed; later rescans only take
        rows bound to a task.
        """
        queue = self._CyclingQueue()
        seen: list[datetime | None] = []

        async def _settle(*, taskless_started_before: datetime | None) -> int:
            seen.append(taskless_started_before)
            return 0

        before = datetime.now(UTC)
        worker = GenerationWorker(
            queue=queue,
            settle_interrupted_calls=_settle,
            executor=stub_executors.execute,
            resume_executor=stub_executors.execute_resume,
        )
        after = datetime.now(UTC)
        worker.poll_interval = 0.01
        await worker.start()
        try:
            await asyncio.wait_for(queue.cycled.wait(), timeout=5)
            assert len(seen) == 1
            assert seen[0] is not None
            assert before <= seen[0] <= after
            worker._request_rescan()
            queue._cycles = 0
            queue.cycled.clear()
            worker.wake()
            await asyncio.wait_for(queue.cycled.wait(), timeout=5)
        finally:
            await worker.stop()
        assert seen[1:] == [None]

    @pytest.mark.asyncio
    async def test_default_wiring_flips_orphan_pending_call_row(self, worker_db):
        """Without injected stand-ins it uses the real Ledger, landing in the database wired at the queue: a task-less pending row
        is flipped to failed[interrupted].
        """
        from lib.db.repositories.usage_repo import UsageRepository

        async with worker_db() as session:
            call_id = await UsageRepository(session).start_call(
                project_name="demo", call_type="text", model="m", provider="anthropic"
            )

        queue = self._CyclingQueue()
        await self._run_until_settled(
            GenerationWorker(
                queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
            ),
            queue,
        )

        async with worker_db() as session:
            row = await session.get(ApiCall, call_id)
        assert (row.status, row.error_code) == ("failed", "interrupted")


@pytest.mark.parametrize("retired", [False, True])
async def test_shutdown_during_claim_returns_unstarted_task(concurrent_session_factory, retired):
    from lib.db.repositories.project_records import retire_project_records
    from lib.generation.generation_queue import GenerationQueue

    claimed = asyncio.Event()
    release = asyncio.Event()

    class Queue(GenerationQueue):
        async def claim_next_task(self, media_type, **kwargs):
            if claimed.is_set():
                return None
            claimed.set()
            await release.wait()
            return {"task_id": "claimed", "provider_id": "ark", "project_name": "demo"}

    worker_db = concurrent_session_factory
    queue = Queue(session_factory=worker_db)
    await seed_running_task(worker_db, "claimed")
    submissions = []

    async def execute(task, **_kwargs):
        submissions.append(task["task_id"])
        return {}

    worker = GenerationWorker(
        queue=queue, lanes=("image",), executor=execute, resume_executor=stub_executors.execute_resume
    )
    cycle = asyncio.create_task(worker._claim_tasks())
    async with asyncio.timeout(3):
        try:
            await claimed.wait()
            if retired:
                async with worker_db() as session:
                    await retire_project_records(session, "demo")
                    await session.commit()
            worker.stop_admission()
        finally:
            release.set()
            await cycle
    row = await queue.get_task("claimed")
    assert row["status"] == ("failed" if retired else "queued")
    if retired:
        assert row["error_message"] == "[project_deleted_during_task]"
    assert submissions == []


async def test_retiring_project_cancels_queued_tasks_with_existing_tombstone(concurrent_session_factory, monkeypatch):
    from lib.db.repositories.project_records import retire_project_records

    now = datetime(2026, 11, 24, 9, tzinfo=UTC)
    monkeypatch.setattr("lib.db.repositories.project_records.utc_now", lambda: now)
    await seed_running_task(concurrent_session_factory, "old", project_name="demo#deleted-20261124T090000Z")
    await seed_running_task(concurrent_session_factory, "new", status="queued", started_at=None)

    async with concurrent_session_factory() as session:
        _, running = await retire_project_records(session, "demo")
        await session.commit()

    assert running == []
    assert await task_status(concurrent_session_factory, "old") == "running"
    assert await task_status(concurrent_session_factory, "new") == "cancelled"


async def test_requeue_with_lost_commit_response_cannot_be_claimed_while_older_owner_retries(
    concurrent_session_factory, monkeypatch
):
    from lib.generation.generation_queue import DispatchProviderChanged, GenerationQueue

    backoff_entered = asyncio.Event()
    release_backoff = asyncio.Event()
    claim_checked = asyncio.Event()
    lost_response = False
    probing = False
    calls = []

    @contextlib.asynccontextmanager
    async def requeue_session():
        async with concurrent_session_factory() as session:
            commit = session.commit

            async def commit_with_lost_response():
                nonlocal lost_response
                await commit()
                if not lost_response:
                    lost_response = True
                    raise OSError("database connection lost after commit")

            monkeypatch.setattr(session, "commit", commit_with_lost_response)
            yield session

    class Queue(GenerationQueue):
        original_claimed = False

        @property
        def session_factory(self):
            return requeue_session

        async def claim_next_task(self, media_type, **kwargs):
            if self.original_claimed and not probing:
                return None
            row = await super().claim_next_task(media_type, **kwargs)
            self.original_claimed = True
            if probing:
                claim_checked.set()
            return row

    async def backoff(_delay):
        backoff_entered.set()
        await release_backoff.wait()

    async def execute(task, *, claimed_provider_id):
        calls.append((task["task_id"], claimed_provider_id))
        if claimed_provider_id == "ark":
            raise DispatchProviderChanged(claimed_provider_id="ark", actual_provider_id="grok")
        return {"ok": True}

    factory = concurrent_session_factory
    await _seed_queued(factory, "video", media_type="image", task_type="storyboard", provider_id="ark", order=1)
    worker = GenerationWorker(
        queue=Queue(session_factory=factory),
        capacity=capacity_table({"ark": {"image": 1}, "grok": {"image": 1}}),
        executor=execute,
        resume_executor=stub_executors.execute_resume,
        lanes=("image",),
        write_backoff=backoff,
    )
    async with asyncio.timeout(5):
        await worker._claim_tasks()
        await backoff_entered.wait()
        probing = True
        claim = asyncio.create_task(worker._claim_tasks())
        try:
            await claim_checked.wait()
            assert await task_status(factory, "video") == "queued"
        finally:
            release_backoff.set()
            await claim
            await worker._wait_inflight_completion()
        await worker._claim_tasks()
        await worker._wait_inflight_completion()
    assert calls == [("video", "ark"), ("video", "grok")]
    assert await task_status(factory, "video") == "succeeded"


@pytest.mark.parametrize("outcome", ["succeeded", "failed", "exhausted"])
async def test_terminal_write_retries_keep_claim_until_recovery(worker_db, outcome):
    from lib.generation.generation_queue import GenerationQueue

    backoff_entered = asyncio.Event()
    release = asyncio.Event()
    writes_allowed = False
    executions = []

    class Queue(GenerationQueue):
        async def mark_task_succeeded(self, task_id, result, **kwargs):
            if not writes_allowed or outcome == "exhausted":
                raise TimeoutError("database busy")
            return await super().mark_task_succeeded(task_id, result, **kwargs)

        async def mark_task_failed(self, task_id, error_message):
            if not writes_allowed:
                raise TimeoutError("database busy")
            return await super().mark_task_failed(task_id, error_message)

    async def backoff(_delay):
        backoff_entered.set()
        await release.wait()

    async def execute(task, *, claimed_provider_id):
        executions.append(task["task_id"])
        if outcome == "failed":
            raise ValueError("invalid output")
        return {"ok": True}

    await _seed_queued(worker_db, "write", task_type="storyboard", media_type="image", provider_id="ark", order=0)
    worker = GenerationWorker(
        queue=Queue(session_factory=worker_db),
        executor=execute,
        resume_executor=stub_executors.execute_resume,
        lanes=("image",),
        write_backoff=backoff,
    )
    async with asyncio.timeout(5):
        await worker._claim_tasks()
        await backoff_entered.wait()
        await worker._recovery.handle_orphans()
        assert await task_status(worker_db, "write") == "running"
        writes_allowed = True
        release.set()
        await worker._wait_inflight_completion()
        if outcome == "exhausted":
            assert await task_status(worker_db, "write") == "running"
            await worker._recovery.handle_orphans()
        assert await task_status(worker_db, "write") == ("succeeded" if outcome == "succeeded" else "failed")
    assert executions == ["write"]


@pytest.mark.parametrize(
    ("fault", "expected"), [("transient", "queued"), ("exhausted", "failed"), ("already_failed", "failed")]
)
async def test_pool_full_requeue_recovers_without_submission(worker_db, fault, expected):
    from lib.generation.generation_queue import GenerationQueue

    allow_write = False
    submitted = []

    class Queue(GenerationQueue):
        @property
        def session_factory(self):
            def open_session():
                if not allow_write:
                    raise TimeoutError("database busy")
                return worker_db()

            return open_session

    queue = Queue(session_factory=worker_db)

    async def backoff(_delay):
        nonlocal allow_write
        allow_write = fault != "exhausted"
        if fault == "already_failed":
            await queue.mark_task_failed("full", "concurrently failed")

    async def execute(task, *, claimed_provider_id):
        submitted.append(task["task_id"])
        return {}

    worker = GenerationWorker(
        queue=queue,
        executor=execute,
        resume_executor=stub_executors.execute_resume,
        provider_projection=_fixed_projection,
        lanes=("image",),
        capacity=capacity_table({"test": {"image": 1}}),
        write_backoff=backoff,
    )
    await _seed_queued(worker_db, "full", task_type="storyboard", media_type="image", provider_id=None, order=0)
    occupied = asyncio.get_running_loop().create_future()
    worker._slots.register("test", "image", "in-progress", occupied)
    try:
        if fault == "exhausted":
            with pytest.raises(TimeoutError):
                await worker._claim_tasks()
            assert await task_status(worker_db, "full") == "running"
            await worker._recovery.handle_orphans()
        else:
            await worker._claim_tasks()
    finally:
        occupied.set_result(None)
    assert await task_status(worker_db, "full") == expected
    assert submitted == []
