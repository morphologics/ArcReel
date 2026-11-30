"""Video task resume: continue from the persisted provider job without resubmitting the provider task.

Resume is dispatched by restart self-healing (``lib.generation.restart_recovery``): after a process restart it
continues interrupted video tasks, or the user starts "retry download" on a task whose artifact download failed. The
resume executor is injected at application assembly.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Protocol

from arcreel_market_core.video_backend_contract import ResumeEndpointChangedError, ResumeExpiredError
from lib.billing.ledger import Ledger
from lib.db.repositories.project_records import is_deleted_project_name
from lib.generation.media_generator import cleanup_staged_video_output
from lib.generation.task_failure import encode_failure
from lib.generation.task_failure_encoding import encode_task_failure_message
from lib.infra.async_thread import run_noninterruptible_async, run_sync_transaction
from lib.project.project_manager import get_project_manager
from lib.project.task_project_claim import TaskProjectClaim, claim_task_project
from lib.script.reference_video.execution_checkpoint import (
    VideoResumeState,
    classify_video_resume_state,
    cleanup_staged_provider_media,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from lib.generation.generation_queue import GenerationQueue
    from lib.generation.task_writes import TaskWrites

    ProviderProjection = Callable[[dict[str, Any]], Awaitable[str]]

logger = logging.getLogger(__name__)


class ResumeExecutor(Protocol):
    """Resume executor: continue the provider task by ``job_id``, persist the artifact and return the task result."""

    def __call__(self, task: dict[str, Any], *, job_id: str) -> Awaitable[dict[str, Any]]: ...


async def cleanup_video_staging(task: dict[str, Any]) -> None:
    """Best-effort cleanup when either video route becomes terminal outside normal finalization."""

    if task.get("task_type") not in ("video", "reference_video"):
        return
    try:
        project_path = await asyncio.to_thread(get_project_manager().get_project_path, task["project_name"])
    except Exception:
        logger.warning("video staging project lookup failed task_id=%s", task.get("task_id"), exc_info=True)
        return

    resource_id = task.get("resource_id")
    if resource_id is not None:
        try:
            resource_type = "reference_videos" if task["task_type"] == "reference_video" else "videos"
            await asyncio.to_thread(
                cleanup_staged_video_output,
                project_path,
                resource_type,
                str(resource_id),
                task["task_id"],
            )
        except Exception:
            logger.warning("video formal output cleanup failed task_id=%s", task.get("task_id"), exc_info=True)

    try:
        await asyncio.to_thread(cleanup_staged_provider_media, project_path, task["task_id"])
    except Exception:
        logger.warning("video provider media cleanup failed task_id=%s", task.get("task_id"), exc_info=True)


async def fail_task_of_deleted_project(writes: TaskWrites, task: dict[str, Any]) -> None:
    """A task whose project was deleted during execution fails with ``project_deleted_during_task``, and the empty directory recreated under the old name is removed."""

    task_id = task["task_id"]
    logger.warning("Task %s: project %s was deleted while the task ran, discarding the output", task_id, task.get("project_name"))
    await run_noninterruptible_async(writes.failed(task_id, encode_failure("project_deleted_during_task")))
    try:
        # Getting the project manager itself also touches the file system (first construction creates dirs), so run it all in a worker thread; deleting the dir writes real files.
        await run_sync_transaction(lambda: get_project_manager().remove_project_directory_residue(task["project_name"]))
    except Exception:
        logger.warning("Failed to clean up leftover directory of deleted project task_id=%s", task_id, exc_info=True)


class VideoResumeRunner:
    """Run one resume task to a terminal state and settle its pending call row."""

    def __init__(
        self,
        *,
        queue: GenerationQueue,
        writes: TaskWrites,
        resume_executor: ResumeExecutor,
        provider_projection: ProviderProjection,
    ) -> None:
        self._queue = queue
        self._writes = writes
        self._resume_executor = resume_executor
        self._provider_projection = provider_projection

    async def run(self, task: dict[str, Any]) -> None:
        """Restart self-healing entry: call the resume executor directly, bypassing the regular execution pipeline.

        Both video generation modes are materialized from the latest state when the worker starts, and an immutable execution
        checkpoint is written before provider submission. After a restart the fixed resolved request is built only from the
        checkpoint, execution identity is not recomputed from the current project config or the enqueue payload.

        Non-video media fall back to injecting the persisted ``task["provider_id"]`` into the payload's ``image_provider``
        field (locks only the provider, not the model). The orphan scan only hands video here; image / audio orphans are
        marked ``[restart_lost]`` during the scan, so this branch is only reachable when media_type is dirty data.

        Like regular execution, resume runs under the task's claim on the project; if the project is deleted during resume
        the task fails with ``project_deleted_during_task``. If the project was already deleted before the restart, the task
        hangs under the tombstone name and the project dir cannot be resolved, so it closes with the same failure code.
        """
        project_name = task.get("project_name")
        if isinstance(project_name, str) and is_deleted_project_name(project_name):
            logger.warning("Project of task %s was deleted, not resuming", task["task_id"])
            await run_noninterruptible_async(
                self._writes.failed(task["task_id"], encode_failure("project_deleted_during_task"))
            )
            await run_noninterruptible_async(
                self.settle_unresumable_call(task, failure="project deleted before resume")
            )
            return
        with claim_task_project(task["task_id"], project_name) as claim:
            await self._run_claimed(task, claim)

    async def _run_claimed(self, task: dict[str, Any], claim: TaskProjectClaim) -> None:
        task_id = task["task_id"]
        task_type = task.get("task_type", "unknown")

        checkpoint = None
        if task_type in ("video", "reference_video"):
            state, checkpoint = classify_video_resume_state(task)
            if state is not VideoResumeState.READY:
                code = (
                    "restart_lost_checkpoint_no_job_id"
                    if state is VideoResumeState.CHECKPOINT_WITHOUT_JOB
                    else "restart_lost_no_job_id"
                    if state is VideoResumeState.NO_CHECKPOINT_NO_JOB
                    else "execution_identity_unrecoverable"
                )
                params = (
                    {"detail": "missing, malformed, or mismatched video submission checkpoint"}
                    if (code == "execution_identity_unrecoverable")
                    else {}
                )
                await run_noninterruptible_async(self._writes.failed(task_id, encode_failure(code, **params)))
                await cleanup_video_staging(task)
                return

        job_id = task.get("provider_job_id") or ""
        if not job_id:
            await run_noninterruptible_async(
                self._writes.failed(task_id, encode_failure("restart_lost_resume_no_job_id"))
            )
            await cleanup_video_staging(task)
            return

        # Non-video media: lock the persisted provider into the payload (resolver priority: payload > project > default).
        # Identity of submitted video tasks goes through the checkpoint and is not injected here -- injection only overrides the provider, not the model.
        persisted_provider_id = checkpoint.provider_id if checkpoint is not None else task.get("provider_id")
        is_video = task.get("media_type") == "video" or task_type in ("video", "reference_video")
        if persisted_provider_id and not is_video:
            payload = task.get("payload")
            if payload is None:
                payload = {}
                task["payload"] = payload
            payload["image_provider"] = persisted_provider_id

        provider_id = checkpoint.provider_id if checkpoint is not None else await self._provider_projection(task)
        logger.info(
            "Restart self-heal handling task %s (type=%s, provider=%s, job=%s)",
            task_id,
            task_type,
            provider_id,
            job_id,
        )

        async def _execute_with_video_cleanup() -> dict[str, Any]:
            try:
                return await self._resume_executor(task, job_id=job_id)
            finally:
                if checkpoint is not None:
                    await run_noninterruptible_async(cleanup_video_staging(task))

        # Resume opens no new accounting bracket (accounting happened at submit); every terminal exit must also settle that
        # pending ApiCall, otherwise the usage report keeps a row that never terminates. After "retry download" reopens the
        # call as pending, every exit below becomes reachable. The resume settlement has WHERE status='pending', so repeated
        # calls have no side effect.
        try:
            result = await _execute_with_video_cleanup()
        except asyncio.CancelledError:
            await run_noninterruptible_async(self._queue.mark_task_interrupted(task_id))
            await run_noninterruptible_async(self.settle_unresumable_call(task, cancelled=True))
            raise
        except NotImplementedError as exc:
            logger.warning("resume not supported for task %s: %s", task_id, exc)
            await run_noninterruptible_async(
                self._writes.failed(task_id, encode_failure("resume_unsupported_detail", detail=str(exc)))
            )
            await run_noninterruptible_async(self.settle_unresumable_call(task, failure=exc))
            return
        except ResumeEndpointChangedError as exc:
            logger.warning("resume endpoint changed for task %s: %s", task_id, exc)
            await run_noninterruptible_async(
                self._writes.failed(task_id, encode_failure("resume_endpoint_changed_detail", detail=str(exc)))
            )
            await run_noninterruptible_async(self.settle_unresumable_call(task, failure=exc))
            return
        except ResumeExpiredError as exc:
            logger.warning("resume expired for task %s: %s", task_id, exc)
            await run_noninterruptible_async(
                self._writes.failed(task_id, encode_failure("resume_expired_detail", detail=str(exc)))
            )
            await run_noninterruptible_async(self.settle_unresumable_call(task, failure=exc))
            return
        except Exception as exc:
            if claim.revoked:
                await fail_task_of_deleted_project(self._writes, task)
            else:
                logger.exception("resume failed %s (type=%s, provider=%s)", task_id, task_type, provider_id)
                await run_noninterruptible_async(self._writes.failed(task_id, encode_task_failure_message(exc)))
            await run_noninterruptible_async(self.settle_unresumable_call(task, failure=exc))
            return

        written = await run_noninterruptible_async(self._writes.succeeded(task_id, result, claim=claim))
        if written is None:
            await fail_task_of_deleted_project(self._writes, task)
            return
        logger.info("Restart self-heal done %s", task_id)

    def _ledger(self) -> Ledger:
        """Accounting entry on the resume side: shares the queue's session factory, does not attach the global engine separately.

        The task row and its call row must live in the same database -- when the queue injected another session factory
        (test DB, separate schema), accounting via the global engine would flip rows in the wrong DB and hold connections
        across event loops.
        """
        return Ledger(session_factory=self._queue.session_factory)

    async def settle_unresumable_call(
        self, task: dict[str, Any], *, cancelled: bool = False, failure: BaseException | str | None = None
    ) -> None:
        """Settle a pending ApiCall that cannot continue as failed / cancelled (zero cost) according to the task terminal state.

        The resume path opens no new accounting bracket -- accounting happened at submit. If a dispatch-side terminal failure
        only flips the task without settling the call, that pending row stays in the usage report forever; most visibly for
        retry download, which just reopened the call as pending.

        ``failure`` is the exception that killed this resume, passed down by the caller from its own except branch: the
        task-side failure code belongs to the task, the call row's failure text and machine code can only be recorded here.
        When killed before dispatch there is no exception object, so a failure text is passed instead. The cancel exit does
        not pass it -- a cancelled row has no failure reason to write.
        """
        task_id = task.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            return

        call_id: int | None = None
        try:
            ledger = self._ledger()
            call_id = await ledger.pending_call_id_for_task(task_id)
            if call_id is None:
                return
            if cancelled:
                await ledger.resume_cancelled(call_id=call_id)
            else:
                await ledger.resume_failed(call_id=call_id, failure=failure)
        except Exception:
            logger.warning("Failed to settle pending ApiCall task_id=%s call_id=%s", task_id, call_id, exc_info=True)
