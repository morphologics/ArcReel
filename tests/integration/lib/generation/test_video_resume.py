import asyncio

import pytest
from sqlalchemy import select

from lib.db.models.api_call import ApiCall
from lib.generation.generation_worker import GenerationWorker
from lib.generation.task_failure import encode_failure
from lib.generation.video_resume import cleanup_video_staging
from lib.script.script_editor import ScriptEditError
from tests.integration.lib.generation.worker_support import (
    FakeWorkerQueue,
    reference_checkpoint_json,
    stage_task_dir,
    storyboard_resume_task,
    stub_executors,
)


async def _stored_calls(session) -> list[ApiCall]:
    """Read back api_calls rows ordered by started_at descending."""
    stmt = select(ApiCall).order_by(ApiCall.started_at.desc(), ApiCall.id.desc())
    return list((await session.execute(stmt)).scalars().all())


class TestVideoResumeRunner:
    """Resume: dispatch, provider locking, call row settlement and staging cleanup."""

    @pytest.mark.asyncio
    async def test_video_orphan_cleanup_removes_provider_media_and_task_output(self, tmp_path, monkeypatch):
        from lib.generation.media_generator import task_video_staging_path

        project_path = tmp_path / "demo"
        output_path = project_path / "videos" / "scene_E1S01.mp4"
        output_path.parent.mkdir(parents=True)
        staged_output = task_video_staging_path(output_path, "orphan-cleanup")
        staged_output.write_bytes(b"interrupted-download")
        provider_media = project_path / ".arcreel" / "tasks" / "orphan-cleanup" / "provider_media"
        provider_media.mkdir(parents=True)
        (provider_media / "000-start_image.png").write_bytes(b"staged-input")

        class _ProjectManager:
            def get_project_path(self, _project_name):
                return project_path

        monkeypatch.setattr("lib.generation.video_resume.get_project_manager", lambda: _ProjectManager())
        await cleanup_video_staging(
            {
                "task_id": "orphan-cleanup",
                "task_type": "video",
                "project_name": "demo",
                "resource_id": "E1S01",
            }
        )

        assert not staged_output.exists()
        assert not provider_media.exists()

    # VideoResumeRunner.run: dispatch + provider locking
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    @pytest.mark.asyncio
    async def test_run_uses_storyboard_checkpoint_identity(self, monkeypatch):
        """Shot videos resume only when both checkpoint and job are present; the enqueue payload no longer carries identity
        locking.
        """
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )
        captured: list[tuple[dict, str]] = []

        async def _fake_resume(task, *, job_id):
            captured.append((task, job_id))
            return {"ok": True}

        monkeypatch.setattr(stub_executors, "resume", _fake_resume)

        task = storyboard_resume_task("resume-locked", provider_id="openai", job_id="openai-job")
        task["payload"] = {"video_provider_i2v": "gemini-aistudio/veo-3.1-fast-generate-preview"}
        await worker._resume.run(task)
        assert len(captured) == 1
        captured_task, captured_job_id = captured[0]
        # Resume executor receives the row unchanged and loads its immutable checkpoint itself.
        assert captured_task["payload"] == {"video_provider_i2v": "gemini-aistudio/veo-3.1-fast-generate-preview"}
        assert captured_job_id == "openai-job"
        assert queue.succeeded == [("resume-locked", {"ok": True})]

    @pytest.mark.asyncio
    async def test_run_resume_expired(self, monkeypatch):
        """ResumeExpiredError -> mark_failed [resume_expired]."""
        from arcreel_market_core.video_backend_contract import ResumeExpiredError

        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _expire(_task, *, job_id):
            raise ResumeExpiredError(job_id=job_id, provider="ark")

        monkeypatch.setattr(stub_executors, "resume", _expire)
        task = storyboard_resume_task("exp", job_id="x")
        await worker._resume.run(task)
        assert queue.failed
        assert queue.failed[0][0] == "exp"
        assert "[resume_expired_detail]" in queue.failed[0][1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failed_rows", [1, 0])
    async def test_run_settles_the_call_row_with_the_failure_text(self, monkeypatch, worker_db, failed_rows: int):
        """Terminal failure on the dispatch side: the exception that killed this resume must be settled on the call row
        too, not just flip the task.

        The task side stores the task failure code (``[resume_expired_detail]``) while the records table reads the call
        row's error_message / error_code -- each table has its own failure record, and the call row's can only be
        written here. When the task terminal write hits 0 rows, the call row is still settled as failed, not changed to
        cancelled.
        """
        from arcreel_market_core.video_backend_contract import ResumeExpiredError
        from lib.db.repositories.usage_repo import UsageRepository

        async with worker_db() as session:
            call_id = await UsageRepository(session).start_call(
                project_name="demo", call_type="video", model="m", provider="gemini", task_id="exp-row"
            )

        queue = FakeWorkerQueue(failed_rows=failed_rows)
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _expire(_task, *, job_id):
            raise ResumeExpiredError(job_id=job_id, provider="ark")

        monkeypatch.setattr(stub_executors, "resume", _expire)
        await worker._resume.run(storyboard_resume_task("exp-row", job_id="x"))
        assert queue.interrupted == []

        async with worker_db() as session:
            row = await session.get(ApiCall, call_id)
        assert (row.status, row.cost_amount) == ("failed", 0)
        assert row.error_message == "resume job x expired or not found on provider ark"
        # The expiry exception carries neither an HTTP status nor an upstream error code, so classification finds
        # nothing -- the read side shows the original text
        assert (row.error_code, row.error_params) == (None, None)

    @pytest.mark.asyncio
    async def test_run_endpoint_changed(self, monkeypatch):
        """ResumeEndpointChangedError -> mark_failed [resume_endpoint_changed]; the error is attributable."""
        from arcreel_market_core.video_backend_contract import ResumeEndpointChangedError

        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _changed(_task, *, job_id):
            raise ResumeEndpointChangedError(
                job_id=job_id,
                provider="custom-7",
                submitted_endpoint="openai-video",
                current_endpoint="minimax-video",
            )

        monkeypatch.setattr(stub_executors, "resume", _changed)
        task = storyboard_resume_task("ep", provider_id="custom-7", job_id="x")
        await worker._resume.run(task)
        assert queue.failed
        assert queue.failed[0][0] == "ep"
        assert "[resume_endpoint_changed_detail]" in queue.failed[0][1]
        # Both endpoints go into the error details, so the user can attribute it to "the API was switched" rather than a
        # generic failure
        assert "openai-video" in queue.failed[0][1]
        assert "minimax-video" in queue.failed[0][1]

    @pytest.mark.asyncio
    async def test_run_resume_unsupported(self, monkeypatch):
        """NotImplementedError -> mark_failed [resume_unsupported]."""
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _unsup(_task, *, job_id):
            raise NotImplementedError("no resume_video")

        monkeypatch.setattr(stub_executors, "resume", _unsup)
        task = storyboard_resume_task("uns", provider_id="vidu", job_id="x")
        await worker._resume.run(task)
        assert queue.failed
        assert queue.failed[0][0] == "uns"
        assert "[resume_unsupported_detail]" in queue.failed[0][1]

    @pytest.mark.asyncio
    async def test_run_generic_exception(self, monkeypatch):
        """Generic Exception -> mark_failed (no prefix, same as a runtime backend failure)."""
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _boom(_task, *, job_id):
            raise RuntimeError("transient backend error")

        monkeypatch.setattr(stub_executors, "resume", _boom)
        task = storyboard_resume_task("boom", job_id="x")
        await worker._resume.run(task)
        assert queue.failed
        assert queue.failed[0][0] == "boom"
        # No [resume_*] prefix
        assert not queue.failed[0][1].startswith("[resume_")

    @pytest.mark.asyncio
    async def test_run_script_edit_error_encodes_key(self, monkeypatch, staged_project):
        """resume_executor reuses finalize helpers such as finalize_reference_video_unit, which can also raise
        ScriptEditError; the resume path uses the same encode_task_failure_message as the regular _process_task and must
        not fall back to the fixed Chinese str(exc) just because it is the separate restart self-heal call chain.
        """
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _raise_script_edit_error(_task, *, job_id):
            raise ScriptEditError("generated_assets must be a dict", key="script_edit_generated_assets_invalid")

        monkeypatch.setattr(stub_executors, "resume", _raise_script_edit_error)
        staged = stage_task_dir(staged_project, "resume_script_edit")
        task = {
            "task_id": "resume_script_edit",
            "task_type": "reference_video",
            "media_type": "video",
            "provider_id": "ark",
            "provider_job_id": "x",
            "execution_checkpoint_json": reference_checkpoint_json("resume_script_edit"),
            "payload": {},
            "project_name": "demo",
            "resource_id": "E1U1",
            "script_file": "scripts/episode_1.json",
        }
        await worker._resume.run(task)
        assert queue.failed
        assert queue.failed[0] == (
            "resume_script_edit",
            "[script_edit_generated_assets_invalid]",
        )
        assert not staged.exists(), "终态落定后必须清掉该任务的 provider media staging"

    @pytest.mark.asyncio
    async def test_run_cancelled_error(self, monkeypatch, worker_db):
        """Process-level interruption (CancelledError) -> both task and ApiCall settle as cancelled, then it is re-raised."""
        from lib.db.repositories.usage_repo import UsageRepository

        async with worker_db() as session:
            older_call_id = await UsageRepository(session).start_call(
                project_name="demo", call_type="video", model="old", provider="gemini", task_id="rc"
            )
            call_id = await UsageRepository(session).start_call(
                project_name="demo", call_type="video", model="m", provider="gemini", task_id="rc"
            )
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )

        async def _cancel(_task, *, job_id):
            raise asyncio.CancelledError

        monkeypatch.setattr(stub_executors, "resume", _cancel)
        task = storyboard_resume_task("rc", job_id="x")
        with pytest.raises(asyncio.CancelledError):
            await worker._resume.run(task)
        assert queue.interrupted == ["rc"]
        async with worker_db() as session:
            stored = await _stored_calls(session)
        assert [(row.id, row.status) for row in stored] == [
            (call_id, "cancelled"),
            (older_call_id, "pending"),
        ]
        assert stored[0].cost_amount == 0

    @pytest.mark.asyncio
    async def test_run_no_job_id_fails_fast(self):
        """A task without provider_job_id dispatched to VideoResumeRunner.run is mark_failed directly."""
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )
        task = {
            "task_id": "no-job",
            "task_type": "video",
            "media_type": "video",
            "provider_job_id": "",
            "payload": {},
            "project_name": "demo",
        }
        await worker._resume.run(task)
        assert queue.failed
        assert queue.failed[0][0] == "no-job"
        assert "[restart_lost_no_job_id]" in queue.failed[0][1]

    async def test_run_fails_a_task_of_a_deleted_project_as_deleted_during_task(self, monkeypatch, worker_db):
        """A project deleted before the restart has its task under the tombstone name: resume does not resolve the
        directory by the tombstone name and fails with project_deleted_during_task.
        """
        from lib.db.repositories.usage_repo import UsageRepository

        deleted_name = "demo#deleted-20261002T034309Z"
        async with worker_db() as session:
            call_id = await UsageRepository(session).start_call(
                project_name=deleted_name, call_type="video", model="m", provider="gemini", task_id="gone"
            )
        queue = FakeWorkerQueue()
        worker = GenerationWorker(
            queue=queue, executor=stub_executors.execute, resume_executor=stub_executors.execute_resume
        )
        resumed: list[str] = []

        async def _resume(task, *, job_id):
            resumed.append(job_id)
            return {"ok": True}

        monkeypatch.setattr(stub_executors, "resume", _resume)
        task = storyboard_resume_task("gone", job_id="x")
        task["project_name"] = deleted_name
        await worker._resume.run(task)

        assert resumed == []
        assert queue.failed == [("gone", encode_failure("project_deleted_during_task"))]
        async with worker_db() as session:
            row = await session.get(ApiCall, call_id)
        assert (row.status, row.cost_amount) == ("failed", 0)
