"""Video task resume: continue from the persisted provider job without resubmitting the provider task.

Resume is dispatched by restart self-healing (``lib.generation.restart_recovery``): after a process restart it
continues interrupted video tasks, or the user starts "retry download" on a task whose artifact download failed. The
resume executor is injected at application assembly.

视频任务续跑：按已持久化的 provider job 接续，不重新提交供应商任务。

续跑由重启自愈（``lib.generation.restart_recovery``）派发：进程重启后接续被打断的视频任务，
或用户对产物下载失败的任务发起「重试下载」。续跑执行器由应用装配处注入。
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
from lib.infra.async_thread import run_sync_transaction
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

    ProviderProjection = Callable[[dict[str, Any]], Awaitable[str]]

logger = logging.getLogger(__name__)


class ResumeExecutor(Protocol):
    """Resume executor: continue the provider task by ``job_id``, persist the artifact and return the task result.

    续跑执行器：按 ``job_id`` 接续供应商任务并完成产物落盘，返回任务结果。"""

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


async def fail_task_of_deleted_project(queue: GenerationQueue, task: dict[str, Any]) -> None:
    """A task whose project was deleted during execution fails with ``project_deleted_during_task``, and the empty directory recreated under the old name is removed.

    执行期间项目被删除的任务以 ``project_deleted_during_task`` 失败，并清掉按旧名补建出的空目录。"""

    task_id = task["task_id"]
    logger.warning("Task %s: project %s was deleted while the task ran, discarding the output", task_id, task.get("project_name"))
    await asyncio.shield(queue.mark_task_failed(task_id, encode_failure("project_deleted_during_task")))
    try:
        # Getting the project manager itself also touches the file system (first construction creates dirs), so run it all in a worker thread; deleting the dir writes real files.
        # 取项目管理器本身也会碰文件系统（首次构造建目录），整体放进工作线程；删目录是写正式文件。
        await run_sync_transaction(lambda: get_project_manager().remove_project_directory_residue(task["project_name"]))
    except Exception:
        logger.warning("Failed to clean up leftover directory of deleted project task_id=%s", task_id, exc_info=True)


class VideoResumeRunner:
    """Run one resume task to a terminal state and settle its pending call row. / 把一个续跑任务跑到终态，并结算它那条 pending 的调用行。"""

    def __init__(
        self,
        *,
        queue: GenerationQueue,
        resume_executor: ResumeExecutor,
        provider_projection: ProviderProjection,
    ) -> None:
        self._queue = queue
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

        重启自愈入口：直接调续跑执行器，绕过常规执行流水线。

        两种视频生成模式都在 worker 开始时按最新状态物化，并在 provider 提交前写入不可变
        execution checkpoint。重启后只从 checkpoint 构造固定的解析请求，不从当前项目
        配置或 enqueue payload 重算执行身份。

        非视频媒体退到把持久化的 ``task["provider_id"]`` 注入 payload 的 ``image_provider``
        字段（只锁 provider、锁不住 model）。孤儿扫描只把 video 交到这里，image / audio 孤儿
        在扫描期即落 ``[restart_lost]``，该分支因而只在 media_type 为脏数据时可达。

        续跑与常规执行一样在任务对项目的认领下进行，项目在续跑期间被删除时任务以
        ``project_deleted_during_task`` 失败。项目在重启前已删除时，任务挂在墓碑名下、解析不出
        项目目录，同样以这个失败码收口。
        """
        project_name = task.get("project_name")
        if isinstance(project_name, str) and is_deleted_project_name(project_name):
            logger.warning("Project of task %s was deleted, not resuming", task["task_id"])
            await asyncio.shield(
                self._queue.mark_task_failed(task["task_id"], encode_failure("project_deleted_during_task"))
            )
            await asyncio.shield(self.settle_unresumable_call(task, failure="project deleted before resume"))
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
                await asyncio.shield(self._queue.mark_task_failed(task_id, encode_failure(code, **params)))
                await cleanup_video_staging(task)
                return

        job_id = task.get("provider_job_id") or ""
        if not job_id:
            # Defensive: should never be dispatched here (the orphan scan already did mark_failed [restart_lost])
            # 防御：本不该被派发到这里（孤儿扫描已 mark_failed [restart_lost]）
            await asyncio.shield(self._queue.mark_task_failed(task_id, encode_failure("restart_lost_resume_no_job_id")))
            await cleanup_video_staging(task)
            return

        # Non-video media: lock the persisted provider into the payload (resolver priority: payload > project > default).
        # Identity of submitted video tasks goes through the checkpoint and is not injected here -- injection only overrides the provider, not the model.
        # 非视频媒体：锁定持久化 provider 到 payload（resolver 优先级：payload > project > 默认）。
        # 已提交视频任务的身份走 checkpoint，不在此注入——注入只覆盖 provider、盖不住 model。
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
                    await asyncio.shield(cleanup_video_staging(task))

        # Resume opens no new accounting bracket (accounting happened at submit); every terminal exit must also settle that
        # pending ApiCall, otherwise the usage report keeps a row that never terminates. After "retry download" reopens the
        # call as pending, every exit below becomes reachable. The resume settlement has WHERE status='pending', so repeated
        # calls have no side effect.
        # 续跑不开新的记账括号（账是提交时记的），任何终态出口都要顺手结算那条 pending 的
        # ApiCall，否则用量报表里留下永不终态的行。「重试下载」把调用重开成 pending 之后，
        # 下面每一条出口都变得可达。resume 结算带 WHERE status='pending'，重复调用无副作用。
        try:
            result = await _execute_with_video_cleanup()
        except asyncio.CancelledError:
            # Process-level interruption: set the terminal state and settle the pending call row as cancelled.
            # 进程级打断：落终态并把 pending 调用行结算为 cancelled。
            await asyncio.shield(self._queue.mark_task_interrupted(task_id))
            await asyncio.shield(self.settle_unresumable_call(task, cancelled=True))
            raise
        except NotImplementedError as exc:
            logger.warning("resume not supported for task %s: %s", task_id, exc)
            await asyncio.shield(
                self._queue.mark_task_failed(task_id, encode_failure("resume_unsupported_detail", detail=str(exc)))
            )
            await asyncio.shield(self.settle_unresumable_call(task, failure=exc))
            return
        except ResumeEndpointChangedError as exc:
            logger.warning("resume endpoint changed for task %s: %s", task_id, exc)
            await asyncio.shield(
                self._queue.mark_task_failed(task_id, encode_failure("resume_endpoint_changed_detail", detail=str(exc)))
            )
            await asyncio.shield(self.settle_unresumable_call(task, failure=exc))
            return
        except ResumeExpiredError as exc:
            logger.warning("resume expired for task %s: %s", task_id, exc)
            await asyncio.shield(
                self._queue.mark_task_failed(task_id, encode_failure("resume_expired_detail", detail=str(exc)))
            )
            await asyncio.shield(self.settle_unresumable_call(task, failure=exc))
            return
        except Exception as exc:
            if claim.revoked:
                await fail_task_of_deleted_project(self._queue, task)
            else:
                logger.exception("resume failed %s (type=%s, provider=%s)", task_id, task_type, provider_id)
                await asyncio.shield(self._queue.mark_task_failed(task_id, encode_task_failure_message(exc)))
            await asyncio.shield(self.settle_unresumable_call(task, failure=exc))
            return

        if claim.revoked:
            await fail_task_of_deleted_project(self._queue, task)
            return
        try:
            await asyncio.shield(self._queue.mark_task_succeeded(task_id, result))
        except asyncio.CancelledError:
            await asyncio.shield(self._queue.mark_task_interrupted(task_id))
            raise
        logger.info("Restart self-heal done %s", task_id)

    def _ledger(self) -> Ledger:
        """Accounting entry on the resume side: shares the queue's session factory, does not attach the global engine separately.

        The task row and its call row must live in the same database -- when the queue injected another session factory
        (test DB, separate schema), accounting via the global engine would flip rows in the wrong DB and hold connections
        across event loops.

        续跑侧的记账入口：与队列共用同一处 session factory，不另接全局引擎。

        任务行与它的调用行必须落在同一个库里——队列注入了别的 session factory（测试库、
        独立 schema）时，记账若仍走全局引擎，会翻错库里的行，还会跨事件循环持有连接。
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

        把无法继续的 pending ApiCall 按任务终态结算为 failed / cancelled（零费用）。

        续跑路径不开新的记账括号——账是提交时记的。派发侧终态失败若只翻任务不结算调用，
        那条 pending 会永久留在用量报表里；重试下载尤其明显：它刚把调用重开成 pending。

        ``failure`` 是把这次续跑判死的那个异常，由调用方从自己的 except 分支传下来：任务侧
        的失败编码是任务的，调用行的失败原文与机器码只能从这里落。派发前判死时没有异常对象，
        改传一段失败原文。取消出口不传——已取消的行没有失败原因可写。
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
