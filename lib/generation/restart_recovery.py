"""Restart self-healing of the generation Worker: reclaim orphan tasks, settle interrupted calls, dispatch resumes by bucket.

Orphans only come from process restarts (deployment and decision premises: see ``lib.generation.generation_worker``
and ``docs/adr/0007``). The triage principle is **never actively cause extra charges**: when the worker cannot confirm
it can resume a job the provider has already accepted, the orphan is marked failed and dropped, never resubmitted.
"Retry download" reuses the same resume dispatch.
"""

from __future__ import annotations

import asyncio
import logging
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol

from lib.artifacts.rendered_artifact import cleanup_interrupted_render_staging
from lib.artifacts.version_manager import VersionManager
from lib.backends.providers import PROVIDER_GROK, PROVIDER_VIDU
from lib.config.service import read_video_poll_timeout_seconds
from lib.db.repositories.project_records import is_deleted_project_name
from lib.generation.render_lane import RENDER_MEDIA_TYPE
from lib.generation.task_failure import encode_failure
from lib.generation.video_result import build_video_task_result
from lib.generation.video_resume import VideoResumeRunner, cleanup_video_staging, fail_task_of_deleted_project
from lib.infra.async_thread import run_noninterruptible_async, run_sync_transaction
from lib.project.project_manager import get_project_manager
from lib.script.reference_video.execution_checkpoint import VideoResumeState, classify_video_resume_state

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import datetime

    from lib.generation.generation_queue import GenerationQueue
    from lib.generation.generation_worker import CapacityTable, SlotTable
    from lib.generation.task_ownership import TaskLease, TaskOwnership
    from lib.generation.task_writes import TaskWrites

    ProviderProjection = Callable[[dict[str, Any]], Awaitable[str]]

logger = logging.getLogger(__name__)

# Video providers that don't implement VideoBackend.resume_video: the orphan scan marks their running orphans failed with
# [resume_unsupported] rather than actively requeuing them -- to avoid double charges for requests already submitted to
# the provider (Grok is synchronous with no job_id; Vidu's generate polls inline, with no separate resume).
# When adding a backend without resume support, register it here as well.
NON_RESUMABLE_VIDEO_PROVIDERS = frozenset({PROVIDER_GROK, PROVIDER_VIDU})


def _cleanup_orphan_render_staging(project_name: str) -> None:
    """Locate the project directory in a worker thread and clean up temporary files left by an interrupted render."""

    cleanup_interrupted_render_staging(get_project_manager().get_project_path(project_name))


def _committed_video_result(task: dict[str, Any]) -> dict[str, Any] | None:
    if task.get("task_type") not in ("video", "reference_video") or task.get("resource_id") is None:
        return None
    if is_deleted_project_name(task["project_name"]):
        return None
    try:
        path = get_project_manager().get_project_path(task["project_name"])
    except FileNotFoundError:
        return None
    resource_type = "reference_videos" if task["task_type"] == "reference_video" else "videos"
    resource_id = str(task["resource_id"])
    history = VersionManager(path).get_versions(resource_type, resource_id)
    for record in reversed(history["versions"]):
        if record.get("task_id", record.get("execution_task_id")) == task["task_id"]:
            return build_video_task_result(
                resource_type=resource_type,
                resource_id=resource_id,
                version=record["version"],
                file_path=None if record["is_current"] else record["file"],
                created_at=record["created_at"],
                video_uri=record.get("video_uri"),
                selected_current=bool(record["is_current"]),
                warnings=record.get("warnings") or (),
            )
    return None


class InterruptedCallSettler(Protocol):
    """Startup settlement entry point: returns the number of pending call rows turned terminal. Pending rows without a task
    identity are only settled if started before ``taskless_started_before``; passing ``None`` settles only rows bound to a task.
    """

    def __call__(self, *, taskless_started_before: datetime | None) -> Awaitable[int]: ...


class RestartRecovery:
    """Restart self-healing collaborator, held by ``GenerationWorker``.

    Shares the same capacity table, occupancy ledger and stop signal with the worker (references constant, never rebuilt):
    resume sub-tasks are registered in the same occupancy ledger, drained by the worker main loop and awaited on shutdown.
    """

    def __init__(
        self,
        *,
        queue: GenerationQueue,
        ownership: TaskOwnership,
        writes: TaskWrites,
        request_rescan: Callable[[], None],
        capacity: CapacityTable,
        slots: SlotTable,
        stop_event: asyncio.Event,
        reload_limits: Callable[[], Awaitable[None]],
        provider_projection: ProviderProjection,
        resume: VideoResumeRunner,
        settle_interrupted_calls: InterruptedCallSettler,
    ) -> None:
        self._queue = queue
        self._capacity = capacity
        self._slots = slots
        self._stop_event = stop_event
        self._reload_limits = reload_limits
        self._provider_projection = provider_projection
        self._resume = resume
        self._settle_interrupted_calls = settle_interrupted_calls
        self._ownership = ownership
        self._writes = writes
        self._request_rescan = request_rescan
        self._dispatchers: set[asyncio.Task] = set()

    def _track(self, dispatcher: asyncio.Task) -> None:
        self._dispatchers.add(dispatcher)
        dispatcher.add_done_callback(self._dispatchers.discard)

    async def wait_dispatchers(self) -> None:
        while self._dispatchers:
            await asyncio.gather(*self._dispatchers, return_exceptions=True)

    async def _still_running(self, task_id: str) -> bool:
        try:
            row = await self._queue.get_task(task_id)
        except Exception:
            logger.warning("failed to read the task before resuming task_id=%s", task_id, exc_info=True)
            self._request_rescan()
            return False
        return row is not None and row["status"] == "running"

    async def _restore_committed(self, task: dict[str, Any]) -> bool:
        if task.get("task_type") not in ("video", "reference_video"):
            return False
        result = await run_sync_transaction(_committed_video_result, task)
        if result is None:
            return False
        written = await run_noninterruptible_async(
            self._writes.succeeded(task["task_id"], result, expected_project_name=task["project_name"])
        )
        if written is None:
            await fail_task_of_deleted_project(self._writes, task)
        elif written:
            await cleanup_video_staging(task)
        else:
            self._request_rescan()
        return True

    async def settle_interrupted_calls(self, *, taskless_started_before: datetime | None) -> None:
        """After orphan task handling, settle pending call rows with no live task (sharing the one-shot switch with the orphan scan).

        The order cannot be reversed: orphan handling first turns tasks that cannot be resumed terminal, so settlement can
        judge their call rows by the task's outcome; the other way round those tasks would still be running and their call rows
        would be skipped as "task still alive". Settlement failures are only logged and don't block the claim loop -- finishing
        the accounts matters less than the worker failing to start.
        """
        try:
            settled = await self._settle_interrupted_calls(taskless_started_before=taskless_started_before)
        except Exception:
            logger.warning("startup wrap-up of pending call rows failed", exc_info=True)
            return
        if settled:
            logger.info(
                "startup wrap-up: settled %d pending call rows without a live task (%s)",
                settled,
                "task-bound rows only" if taskless_started_before is None else "including taskless rows started before startup",
            )

    async def handle_orphans(self) -> None:
        """Restart self-healing: scan running orphans and triage by "can it be safely resumed".

        Principle -- **never actively cause extra charges**: whenever the worker cannot confirm it can resume a job the
        provider has already accepted, mark the orphan failed and drop it, never resubmit.

        - image running -> [restart_lost] (image tasks don't persist job_id and cannot be resumed;
          and the image submission is already billed, rerunning would double-charge)
        - video running, provider ∈ NON_RESUMABLE_VIDEO_PROVIDERS (Grok/Vidu)
          -> [resume_unsupported] (the backend doesn't implement resume_video, no means to resume the original job)
        - video running, resumable backend (ark/gemini/openai/newapi):
          - no provider_job_id -> [restart_lost]
          - has job_id -> collected into the `resumable_by_provider` bucket, dispatched in batches by the background
            dispatcher under video capacity limits

        The startup fast path (this function) **only does terminating handling** and returns immediately; resumable video
        orphans are handed to the background dispatcher, to avoid N Sora orphans × 5 min poll each blocking startup for tens
        of minutes. The dispatcher doesn't drain the occupancy ledger and relies entirely on the worker main loop cleaning up
        each cycle; when the stop signal fires the dispatcher exits naturally.
        """
        orphans = await self._queue.list_orphan_tasks_on_start()
        if not orphans:
            return
        logger.info("waiting for the lease before scanning orphans (%d pending)", len(orphans))

        resumable_by_provider: dict[str, list[dict[str, Any]]] = {}
        for task in orphans:
            task_id = task["task_id"]
            lease = self._ownership.try_acquire(task_id)
            if lease is None:
                continue
            try:
                if await self._still_running(task_id) and not await self._restore_committed(task):
                    provider = await self._classify_orphan(task)
                    if provider is not None:
                        task["provider_id"] = provider
                        resumable_by_provider.setdefault(provider, []).append(task)
            finally:
                lease.release()

        if resumable_by_provider:
            timeout = await read_video_poll_timeout_seconds()
            for tasks in resumable_by_provider.values():
                for task in tasks:
                    task["video_poll_timeout_seconds"] = timeout
            self._track(asyncio.create_task(self.dispatch_resumable(resumable_by_provider), name="orphan-dispatcher"))

    async def _classify_orphan(self, task: dict[str, Any]) -> str | None:
        task_id = task["task_id"]
        task_type = task.get("task_type")
        if task.get("media_type"):
            media_type = task["media_type"]
        elif task_type in ("video", "reference_video"):
            media_type = "video"
        elif task_type == "tts":
            media_type = "audio"
        else:
            media_type = "image"

        # image tasks neither persist job_id nor have a resume entry -- a request already submitted to the provider cannot be
        # recovered, and actively requeuing would double-charge. Drop it and let the user decide whether to retry manually.
        if media_type == "image":
            logger.warning("orphan image running → [restart_lost]: %s", task_id)
            await self._writes.failed(
                task_id,
                encode_failure("restart_lost_image"),
            )
            return None

        # audio (TTS) is synchronous, doesn't persist job_id and has no resume entry -- degraded to [restart_lost] like image,
        # not resubmitted to avoid duplicate charges.
        if media_type == "audio":
            logger.warning("orphan audio running → [restart_lost]: %s", task_id)
            await self._writes.failed(
                task_id,
                encode_failure("restart_lost_audio"),
            )
            return None

        # A synchronous text call may keep running in a thread, but after a process restart there is no job identity to resume;
        # like image/audio, not resubmitted automatically, to avoid duplicate charges.
        if media_type == "text":
            logger.warning("orphan text running → [restart_lost]: %s", task_id)
            await self._writes.failed(task_id, encode_failure("restart_lost_text"))
            return None

        # Local renders don't resume; on restart clean up temporary files, and when the lease is regained keep renders this process is still running.
        # Not requeued automatically; the user decides whether to render again.
        if media_type == RENDER_MEDIA_TYPE:
            logger.warning("orphan render running → [restart_lost]: %s", task_id)
            if not self._slots.occupied_providers(RENDER_MEDIA_TYPE):
                try:
                    await run_sync_transaction(_cleanup_orphan_render_staging, task["project_name"])
                except Exception:
                    logger.warning("failed to clean up orphan render temp files: %s", task_id, exc_info=True)
            await self._writes.failed(task_id, encode_failure("restart_lost_render"))
            return None

        checkpoint = None
        if task_type in ("video", "reference_video"):
            resume_state, checkpoint = classify_video_resume_state(task)
            if resume_state is not VideoResumeState.READY:
                if resume_state is VideoResumeState.NO_CHECKPOINT_NO_JOB:
                    failure = encode_failure("restart_lost_no_job_id")
                elif resume_state is VideoResumeState.CHECKPOINT_WITHOUT_JOB:
                    failure = encode_failure("restart_lost_checkpoint_no_job_id")
                else:
                    failure = encode_failure(
                        "execution_identity_unrecoverable",
                        detail="missing, malformed, or mismatched video submission checkpoint",
                    )
                await self._writes.failed(task_id, failure)
                await cleanup_video_staging(task)
                return None

        # video path: decide whether the provider supports resume. Both generation modes only use the immutable checkpoint;
        # otherwise, when the project config switches across a restart, the provider projection would be re-resolved by the
        # current project, possibly misjudging an original Grok/Vidu orphan as resumable, or routing a resumable task to the wrong pool.
        provider_id = (
            checkpoint.provider_id
            if checkpoint is not None
            else task.get("provider_id") or await self._provider_projection(task)
        )
        if provider_id in NON_RESUMABLE_VIDEO_PROVIDERS:
            # Grok/Vidu currently don't implement resume_video -- the original job was already sent to the provider with no means to
            # resume, and rerunning would charge twice. Drop it and let the user decide manually whether to retry.
            logger.warning(
                "orphan video running (provider=%s does not support resume) → [resume_unsupported]: %s",
                provider_id,
                task_id,
            )
            await self._writes.failed(
                task_id,
                encode_failure("resume_unsupported_provider", provider_id=provider_id),
            )
            await cleanup_video_staging(task)
            return None

        job_id = task.get("provider_job_id")
        if not job_id:
            logger.warning("orphan running without job_id → [restart_lost]: %s", task_id)
            await self._writes.failed(task_id, encode_failure("restart_lost_no_job_id"))
            await cleanup_video_staging(task)
            return None

        return provider_id

    async def dispatch_resumable(
        self,
        resumable_by_provider: dict[str, list[dict[str, Any]]],
    ) -> None:
        """Background dispatcher: concurrent per provider bucket, entering inflight in batches under video capacity limits.

        - No capacity coupling between different providers -> run independent sub-tasks concurrently;
        - Sequential enqueue within the same provider: when full, `asyncio.wait(inflight, FIRST_COMPLETED)` waits for any one
          to finish (precise detection, no sleep polling);
        - The worker main loop drains done tasks each cycle -> the dispatcher's next has_room check finds a free slot (the key
          decoupling assumption);
        - When the stop signal fires the dispatcher exits naturally, holding no lease resources.
        """
        if self._stop_event.is_set():
            return
        sub_tasks = [
            asyncio.create_task(
                self.dispatch_provider_bucket(provider_id, tasks),
                name=f"orphan-dispatch-{provider_id}",
            )
            for provider_id, tasks in resumable_by_provider.items()
        ]
        await asyncio.gather(*sub_tasks, return_exceptions=True)
        logger.info("orphan background dispatcher finished")

    def retry_artifact_download(
        self, task: dict[str, Any], *, poll_timeout_seconds: int, lease: TaskLease | None = None
    ) -> None:
        task["video_poll_timeout_seconds"] = poll_timeout_seconds
        pre_acquired = {task["task_id"]: lease} if lease is not None else None
        self._track(
            asyncio.create_task(
                self.dispatch_provider_bucket(
                    task["provider_id"],
                    [task],
                    accepted_retry=True,
                    pre_acquired=pre_acquired,
                ),
                name=f"retry-download-{task['task_id']}",
            )
        )

    async def dispatch_provider_bucket(
        self,
        provider_id: str,
        tasks: list[dict[str, Any]],
        *,
        accepted_retry: bool = False,
        pre_acquired: dict[str, TaskLease] | None = None,
    ) -> None:
        """Run resume tasks concurrently within the same provider bucket, using phase flags pending/inflight for precise capacity and cancel tracking.

        - ``cap <= 0``: fail-fast mark_failed[resume_unsupported], without entering a ``Semaphore(0)`` deadlock; reload once
          as a fallback, to avoid misjudging due to capability jitter at startup.
        - Sub-tasks are pre-registered synchronously by the parent coroutine as PENDING in the occupancy ledger -- avoiding the
          main loop's ``has_room`` seeing occupancy=0 and wrongly assuming capacity before the async ``create_task`` scheduling fires.
        - After a successful sem acquire, ``promote`` flips that occupancy to INFLIGHT (same sub-task, only the flag flips);
          ``release`` in finally.
        - The sem capacity is read once from CapacityTable at the top of dispatch and fixed: capacity table changes during
          reload don't affect this batch's concurrency limit. This is a known design choice, not a bug.
        """
        remaining = dict(pre_acquired or {})
        try:
            cap = self._capacity.get(provider_id, "video")
            if cap <= 0:
                try:
                    await self._reload_limits()
                except Exception:
                    logger.warning("reload_limits fallback failed", exc_info=True)
                cap = self._capacity.get(provider_id, "video")
            sem = asyncio.Semaphore(max(cap, 1))

            async def _run_one(t: dict[str, Any]) -> None:
                task_id = t["task_id"]
                acquired = False
                try:
                    await sem.acquire()
                    acquired = True
                    if (self._stop_event.is_set() and not accepted_retry) or not await self._still_running(task_id):
                        return
                    if await self._restore_committed(t):
                        return
                    if self._stop_event.is_set() and not accepted_retry:
                        return
                    if cap <= 0:
                        await self._writes.failed(
                            task_id, encode_failure("resume_unsupported_capacity_zero", provider_id=provider_id)
                        )
                        await self._resume.settle_unresumable_call(
                            t, failure=f"resume unsupported: provider {provider_id} has no video capacity"
                        )
                        await cleanup_video_staging(t)
                        return
                    # The occupancy object is constant (the SlotTable reference is not rebuilt by reload), so promote flips PENDING->INFLIGHT directly
                    self._slots.promote(provider_id, "video", task_id)
                    logger.info("dispatched resume video orphan: task_id=%s provider=%s", task_id, provider_id)
                    await self._resume.run(t)
                except asyncio.CancelledError:
                    # Process-level interruption landing in any of three places is caught here -- the SQL guard only lets queued / running through, guaranteeing idempotency:
                    # 1) while waiting on sem.acquire -> resume hasn't started, the terminal state must be set here
                    # 2) after acquired=True but outside the try block inside resume -> the internal terminal path won't fire, the terminal state must be set here
                    # 3) inside resume -> the terminal state was already set internally; calling again here hits a terminal row and returns 0 rows, no side effects
                    try:
                        await run_noninterruptible_async(self._queue.mark_task_interrupted(task_id))
                        await run_noninterruptible_async(self._resume.settle_unresumable_call(t, cancelled=True))
                        await run_noninterruptible_async(cleanup_video_staging(t))
                    except Exception:
                        logger.exception("failed to set terminal state after resume dispatch was interrupted task_id=%s", task_id)
                    raise
                except Exception:
                    logger.exception("failed to finish the video task task_id=%s", task_id)
                    self._request_rescan()
                finally:
                    if acquired:
                        sem.release()

            def release(lease: TaskLease, _done: asyncio.Task) -> None:
                self._slots.release(provider_id, "video", lease.task_id)
                lease.release()

            sub: list[asyncio.Task] = []
            for t in tasks:
                if self._stop_event.is_set() and not accepted_retry:
                    break
                lease = remaining.pop(t["task_id"], None)
                if lease is None:
                    lease = (
                        await self._ownership.acquire(t["task_id"])
                        if accepted_retry
                        else self._ownership.try_acquire(t["task_id"])
                    )
                if lease is None:
                    continue
                # Parent coroutine synchronisation: create_task first, then immediately register as PENDING -- avoiding the transient race
                # where "create_task is scheduled asynchronously, and has_room sees occupancy=0 before scheduling happens and wrongly assumes capacity".
                sub_task = asyncio.create_task(_run_one(t), name=f"resume-video-{t['task_id']}")
                self._slots.register(provider_id, "video", t["task_id"], sub_task, pending=True)
                sub_task.add_done_callback(partial(release, lease))
                sub.append(sub_task)
            if sub:
                await asyncio.gather(*sub, return_exceptions=True)
        finally:
            for lease in remaining.values():
                lease.release()
