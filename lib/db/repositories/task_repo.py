"""Async repository for generation task queue."""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Collection
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, String, case, cast, func, literal, select, text, update
from sqlalchemy import bindparam as sa_bindparam
from sqlalchemy import delete as sa_delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from lib.backends.providers import CallStatus
from lib.db.base import DEFAULT_USER_ID, as_utc, dt_to_iso, utc_now
from lib.db.models.api_call import ApiCall
from lib.db.models.task import BatchTask, GenerationBatch, Task, WorkerLease
from lib.db.repositories.base import BaseRepository, rowcount
from lib.generation.task_failure import bound_reason, collapse_cascade_reason, encode_failure, parse_failure
from lib.generation.task_terminal_events import TERMINAL_TASK_STATUSES
from lib.infra.error_params import FAILURE_MESSAGE_LIMIT

logger = logging.getLogger(__name__)

ACTIVE_TASK_STATUSES = ("queued", "running")
ACTIVE_TASK_SNAPSHOT_LIMIT = 5000


def _active_dedupe_clauses(
    *,
    project_name: str,
    user_id: str,
    task_type: str,
    script_file: str | None,
    resource_type: str | None,
) -> list[ColumnElement[bool]]:
    """The part of the ``idx_tasks_dedupe_active`` dedupe key match conditions that does not involve ``resource_id``.

    The ``IntegrityError`` lookup in ``enqueue`` and :meth:`TaskRepository.get_active_tasks_for_resources` share this,
    so the dedupe rule is defined in one place. ``script_file`` / ``resource_type`` are normalised to empty string,
    aligned with ``COALESCE`` in the index expression.
    """
    return [
        Task.project_name == project_name,
        Task.user_id == user_id,
        Task.task_type == task_type,
        func.coalesce(Task.script_file, "") == (script_file or ""),
        func.coalesce(Task.resource_type, "") == (resource_type or ""),
        Task.status.in_(ACTIVE_TASK_STATUSES),
    ]


def _encode_bounded_cascade_failure(*, dependency_task_id: str, reason: str) -> str:
    # When the upstream reason is itself a cascade string, collapse to the root cause first: layer-by-layer wrapping grows
    # near-exponentially, and trimming a deep chain can only cut the inner envelope mid-JSON, which readers would embed as
    # plain text into localised messages. After collapsing, string length is independent of chain depth.
    reason = collapse_cascade_reason(reason)
    encoded = encode_failure("cascade_blocked_dependency", dependency_task_id=dependency_task_id, reason=reason)
    if len(encoded) <= FAILURE_MESSAGE_LIMIT:
        return encoded

    overhead = len(encode_failure("cascade_blocked_dependency", dependency_task_id=dependency_task_id, reason=""))
    budget = max(FAILURE_MESSAGE_LIMIT - overhead, 0)
    # JSON escaping (quotes/backslashes in reason) can make a budget-sized reason slightly exceed budget once encoded; always
    # narrow via bound_reason to keep the structured reason valid, and never re-truncate the trimmed result by raw characters
    # (that would cut off the JSON tail). In the rare case iterations still exceed it, accept slightly exceeding _MAX_ERROR_MESSAGE_LEN rather than writing broken JSON.
    for _ in range(5):
        reason = bound_reason(reason, budget)
        encoded = encode_failure("cascade_blocked_dependency", dependency_task_id=dependency_task_id, reason=reason)
        overflow = len(encoded) - FAILURE_MESSAGE_LIMIT
        if overflow <= 0 or budget <= 0:
            break
        budget = max(budget - overflow, 0)
    return encoded


def _as_utc(value: datetime) -> datetime:
    """Moments without a timezone are taken as UTC. / 无时区的时刻按 UTC 理解。"""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _json_loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except Exception:
        return default


def _task_to_dict(row: Task) -> dict[str, Any]:
    return {
        "task_id": row.task_id,
        "batch_id": row.batch_id,
        "project_name": row.project_name,
        "task_type": row.task_type,
        "media_type": row.media_type,
        "resource_id": row.resource_id,
        "resource_type": row.resource_type,
        "script_file": row.script_file,
        "payload": _json_loads(row.payload_json, {}),
        "status": row.status,
        "result": _json_loads(row.result_json, {}),
        "error_message": row.error_message,
        "source": row.source,
        "dependency_task_id": row.dependency_task_id,
        "dependency_group": row.dependency_group,
        "dependency_index": row.dependency_index,
        "cancelled_by": row.cancelled_by,
        "provider_id": row.provider_id,
        "provider_job_id": row.provider_job_id,
        "provider_endpoint": row.provider_endpoint,
        "submitted_base_url": row.submitted_base_url,
        "execution_checkpoint_json": row.execution_checkpoint_json,
        "queued_at": dt_to_iso(row.queued_at),
        "started_at": dt_to_iso(row.started_at),
        "finished_at": dt_to_iso(row.finished_at),
        "updated_at": as_utc(row.updated_at).isoformat(timespec="microseconds"),
        "user_id": row.user_id,
    }


def task_event_record(row: Task, *, status: str | None = None) -> dict[str, Any]:
    """The facts a task event carries about one row (see ``lib.generation.task_lifecycle_events``), without the
    payload and result JSON; ``status`` overrides the row's when the caller just wrote it.

    任务事件携带的一行任务的事实（见 ``lib.generation.task_lifecycle_events``），不含载荷与结果 JSON；
    调用方刚写入状态时用 ``status`` 覆盖行上的值。"""
    return {
        "task_id": row.task_id,
        "project_name": row.project_name,
        "status": status or row.status,
        "task_type": row.task_type,
        "batch_id": row.batch_id,
        "resource_id": row.resource_id,
        "resource_type": row.resource_type,
        "script_file": row.script_file,
        "media_type": row.media_type,
        "source": row.source,
        "cancelled_by": row.cancelled_by,
        "error_message": row.error_message,
        "queued_at": dt_to_iso(row.queued_at),
        "started_at": dt_to_iso(row.started_at),
        "finished_at": dt_to_iso(row.finished_at),
    }


class TaskNotCancellableError(Exception):
    """The task has started running and cannot be cancelled: cancellation is only open to queued tasks; running tasks run to completion."""

    def __init__(self, task_id: str) -> None:
        super().__init__(f"Task '{task_id}' is running and cannot be cancelled")
        self.task_id = task_id


def _task_episode(task: Task) -> int | None:
    payload = _json_loads(task.payload_json, {})
    if isinstance(payload, dict):
        episode = payload.get("episode")
        if type(episode) is int and episode >= 1:
            return episode
    resource_id = task.resource_id or ""
    if resource_id.startswith("episode-"):
        suffix = resource_id.removeprefix("episode-")
        if suffix.isascii() and suffix.isdigit():
            parsed = int(suffix)
            if parsed >= 1:
                return parsed
    return None


class TaskRepository(BaseRepository):
    def __init__(self, session: AsyncSession):
        super().__init__(session)
        # Task terminal states landed in this session, for the upper layer (GenerationQueue) to publish project events after the
        # transaction commits. Collected here rather than recorded by each terminal method: all terminal transitions (incl.
        # cascade fail/cascade cancel, bulk queue cancel) funnel through _record_terminal_event, so one hook covers everything.
        self.terminal_events: list[dict[str, Any]] = []
        # New tasks created in this session (task_queued), published after the commit like the terminal states.
        self.lifecycle_events: list[dict[str, Any]] = []

    def _record_terminal_event(self, task: Task, *, status: str) -> None:
        """Record ``task`` (just written with ``status``) for publishing after the commit.

        Calls with a non-terminal state are no-ops: the status guard catches future non-terminal call sites and avoids emitting events without a matching action.
        The episode (from the payload or an ``episode-N`` resource id) rides along when known, so the frontend can refresh
        that episode's status (upstream 7dca7f7f5)."""
        if status in TERMINAL_TASK_STATUSES:
            record = task_event_record(task, status=status)
            episode = _task_episode(task)
            if episode is not None:
                record["episode"] = episode
            self.terminal_events.append(record)

    async def _require_batch_units(
        self,
        *,
        project_name: str,
        batch_id: str,
        unit_ids: tuple[str, ...],
        user_id: str,
    ) -> None:
        result = await self.session.execute(
            select(GenerationBatch).where(
                GenerationBatch.batch_id == batch_id,
                GenerationBatch.project_name == project_name,
                GenerationBatch.user_id == user_id,
            )
        )
        batch = result.scalar_one_or_none()
        requested = _json_loads(batch.requested_json, {}) if batch is not None else {}
        requested_ids = {item.get("unit_id") for item in requested.get("requested", []) if isinstance(item, dict)}
        blocked_ids = {
            item["item"].get("unit_id")
            for item in (_json_loads(batch.blocked_json, []) if batch is not None else [])
            if isinstance(item, dict) and isinstance(item.get("item"), dict)
        }
        invalid = next(
            (unit_id for unit_id in unit_ids if unit_id not in requested_ids or unit_id in blocked_ids), None
        )
        if batch is None or invalid is not None:
            unit_id = invalid or unit_ids[0]
            raise ValueError(f"batch '{batch_id}' does not own unit '{unit_id}' in project '{project_name}'")

    async def enqueue(
        self,
        *,
        project_name: str,
        task_type: str,
        media_type: str,
        resource_id: str,
        payload: dict[str, Any] | None = None,
        script_file: str | None = None,
        resource_type: str | None = None,
        source: str = "webui",
        dependency_task_id: str | None = None,
        dependency_group: str | None = None,
        dependency_index: int | None = None,
        user_id: str = DEFAULT_USER_ID,
        provider_id: str | None = None,
        batch_id: str | None = None,
        batch_unit_id: str | None = None,
        batch_unit_ids: tuple[str, ...] = (),
        new_task_guard: Callable[[AsyncSession, str], Awaitable[None]] | None = None,
        dedupe_guard: Callable[[dict[str, Any], str], None] | None = None,
        request_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        unit_ids = tuple(dict.fromkeys((*(batch_unit_ids or ()), *((batch_unit_id,) if batch_unit_id else ()))))
        if unit_ids and batch_id is None:
            raise ValueError("batch_id and at least one batch unit id must be provided together")
        if batch_id is not None:
            if not unit_ids:
                raise ValueError("batch_id and at least one batch unit id must be provided together")
            await self._require_batch_units(
                project_name=project_name,
                batch_id=batch_id,
                unit_ids=unit_ids,
                user_id=user_id,
            )
        now = utc_now()

        task_id = uuid.uuid4().hex
        task = Task(
            task_id=task_id,
            batch_id=batch_id,
            project_name=project_name,
            task_type=task_type,
            media_type=media_type,
            resource_id=resource_id,
            script_file=script_file,
            resource_type=resource_type,
            payload_json=_json_dumps(payload or {}),
            # A deduplicated enqueue keeps the existing task's snapshot: that task is the attempt.
            request_snapshot_json=_json_dumps(request_snapshot) if request_snapshot is not None else None,
            status="queued",
            source=source,
            dependency_task_id=dependency_task_id,
            dependency_group=dependency_group,
            dependency_index=dependency_index,
            provider_id=provider_id,
            queued_at=now,
            updated_at=now,
            user_id=user_id,
        )
        self.session.add(task)
        deduped = False
        existing_task_id: str | None = None
        existing_payload: dict[str, Any] | None = None
        try:
            await self.session.flush()
        except IntegrityError:
            await self.session.rollback()
            # Unique partial index violation: an active task already exists
            result = await self.session.execute(
                select(Task)
                .where(
                    *_active_dedupe_clauses(
                        project_name=project_name,
                        user_id=user_id,
                        task_type=task_type,
                        script_file=script_file,
                        resource_type=resource_type,
                    ),
                    Task.resource_id == resource_id,
                )
                .order_by(Task.queued_at.desc())
                .limit(1)
            )
            existing = result.scalar_one_or_none()
            if existing:
                task_id = existing.task_id
                deduped = True
                existing_task_id = existing.task_id
                loaded_payload: dict[str, Any] = _json_loads(existing.payload_json, {})
                existing_payload = loaded_payload
                if dedupe_guard is not None:
                    dedupe_guard(loaded_payload, existing.task_id)
                status = existing.status
            else:
                raise
        else:
            if new_task_guard is not None:
                await new_task_guard(self.session, task_id)
            status = "queued"
            # Read before the commit expires the row's attributes. / 在提交让行属性过期之前读取。
            self.lifecycle_events.append(task_event_record(task))

        if batch_id is not None:
            self.session.add_all(
                BatchTask(batch_id=batch_id, task_id=task_id, unit_id=unit_id, deduped=deduped) for unit_id in unit_ids
            )
            await self.session.flush()

        await self.session.commit()

        return {
            "task_id": task_id,
            "status": status,
            "deduped": deduped,
            "existing_task_id": existing_task_id,
            "_existing_payload": existing_payload,
        }

    async def create_batch(
        self,
        *,
        batch_id: str,
        project_name: str,
        operation: str,
        requested: dict[str, Any],
        blocked: list[dict[str, Any]],
        source: str,
        user_id: str,
    ) -> None:
        self.session.add(
            GenerationBatch(
                batch_id=batch_id,
                project_name=project_name,
                operation=operation,
                requested_json=_json_dumps(requested),
                blocked_json=_json_dumps(blocked),
                source=source,
                user_id=user_id,
                created_at=utc_now(),
            )
        )
        await self.session.commit()

    async def save_batch_snapshot(
        self,
        *,
        project_name: str,
        batch_id: str,
        requested: dict[str, Any],
        user_id: str,
    ) -> bool:
        result = await self.session.execute(
            update(GenerationBatch)
            .where(
                GenerationBatch.batch_id == batch_id,
                GenerationBatch.project_name == project_name,
                GenerationBatch.user_id == user_id,
            )
            .values(requested_json=_json_dumps(requested))
        )
        await self.session.commit()
        return rowcount(result) == 1

    async def attach_batch_task(
        self,
        *,
        project_name: str,
        batch_id: str,
        task_id: str,
        unit_id: str,
        deduped: bool,
        user_id: str,
    ) -> None:
        await self._require_batch_units(
            project_name=project_name,
            batch_id=batch_id,
            unit_ids=(unit_id,),
            user_id=user_id,
        )
        task_result = await self.session.execute(
            select(Task).where(
                Task.task_id == task_id,
                Task.project_name == project_name,
                Task.user_id == user_id,
            )
        )
        task = task_result.scalar_one_or_none()
        if task is None:
            raise ValueError(f"batch '{batch_id}' does not own unit '{unit_id}' in project '{project_name}'")
        self.session.add(BatchTask(batch_id=batch_id, task_id=task_id, unit_id=unit_id, deduped=deduped))
        await self.session.commit()

    async def find_batch(self, *, batch_id: str, user_id: str = DEFAULT_USER_ID) -> dict[str, str] | None:
        """Locate a batch by id alone: ``{"project_name", "source"}``, or ``None`` when the user has no such batch.

        只凭 id 定位批次：返回 ``{"project_name", "source"}``；该用户没有这个批次时为 ``None``。"""
        result = await self.session.execute(
            select(GenerationBatch.project_name, GenerationBatch.source).where(
                GenerationBatch.batch_id == batch_id,
                GenerationBatch.user_id == user_id,
            )
        )
        row = result.one_or_none()
        if row is None:
            return None
        return {"project_name": row.project_name, "source": row.source}

    async def get_batch(
        self, *, project_name: str, batch_id: str, user_id: str = DEFAULT_USER_ID
    ) -> dict[str, Any] | None:
        result = await self.session.execute(
            select(GenerationBatch).where(
                GenerationBatch.batch_id == batch_id,
                GenerationBatch.project_name == project_name,
                GenerationBatch.user_id == user_id,
            )
        )
        batch = result.scalar_one_or_none()
        if batch is None:
            return None

        rows = await self.session.execute(
            select(BatchTask, Task)
            .join(Task, Task.task_id == BatchTask.task_id)
            .where(
                BatchTask.batch_id == batch_id,
                Task.project_name == batch.project_name,
                Task.user_id == batch.user_id,
            )
        )
        memberships = []
        for membership, task in rows.all():
            item = _task_to_dict(task)
            item.update(unit_id=membership.unit_id, deduped=membership.deduped)
            memberships.append(item)

        task_types = {item["task_type"] for item in memberships}
        depth: dict[str, int] = {}
        if task_types:
            depth_rows = await self.session.execute(
                select(Task.task_type, func.count())
                .where(
                    Task.project_name == batch.project_name,
                    Task.user_id == batch.user_id,
                    Task.task_type.in_(task_types),
                    Task.status == "queued",
                )
                .group_by(Task.task_type)
            )
            depth = {str(task_type): int(count) for task_type, count in depth_rows.all()}
        return {
            "batch_id": batch.batch_id,
            "project_name": batch.project_name,
            "operation": batch.operation,
            "requested": json.loads(batch.requested_json),
            "blocked": json.loads(batch.blocked_json),
            "source": batch.source,
            "user_id": batch.user_id,
            "created_at": dt_to_iso(batch.created_at),
            "memberships": memberships,
            "queue_depth": depth,
        }

    async def batch_progress_for_tasks(self, task_ids: Collection[str]) -> list[dict[str, Any]]:
        """Progress of every generation batch any of ``task_ids`` belongs to, for announcing ``batch_done``.

        One item per batch: ``{batch_id, project_name, operation, source, created_at, counts, done}``. ``counts``
        follows the batch read model (``GET /batches/{id}``): each requested unit counts once as blocked (blocked at
        admission), as its task's status, or as failed when it has no task; ``done`` when nothing is queued or
        running. Reads only the batch rows and their members' statuses (no payloads), so it stays cheap enough to
        run after every terminal transition.

        ``task_ids`` 所属的每个生成批次的进度，供通告 ``batch_done``。

        每批一项：``{batch_id, project_name, operation, source, created_at, counts, done}``。``counts`` 与批次读模型
        （``GET /batches/{id}``）同口径：每个请求单元计一次——准入时被拦为 blocked，否则取其任务的状态，没有任务
        时计 failed；没有排队中与执行中的成员即 ``done``。只读批次行与成员状态（不读载荷），每次终态迁移后都跑得起。
        """
        ids = list(dict.fromkeys(task_ids))
        if not ids:
            return []
        batch_rows = await self.session.execute(
            select(BatchTask.batch_id).where(BatchTask.task_id.in_(ids)).distinct()
        )
        return await self.batch_progress([row[0] for row in batch_rows.all()])

    async def batch_progress(self, batch_ids: Collection[str]) -> list[dict[str, Any]]:
        """Progress of these generation batches (unknown ids are left out); see :meth:`batch_progress_for_tasks`.

        这些生成批次的进度（未知 id 不列出）；见 :meth:`batch_progress_for_tasks`。"""
        batch_ids = list(dict.fromkeys(batch_ids))
        if not batch_ids:
            return []
        batches = (
            (await self.session.execute(select(GenerationBatch).where(GenerationBatch.batch_id.in_(batch_ids))))
            .scalars()
            .all()
        )
        member_rows = await self.session.execute(
            select(BatchTask.batch_id, BatchTask.unit_id, Task.status)
            .join(Task, Task.task_id == BatchTask.task_id)
            .where(BatchTask.batch_id.in_(batch_ids))
        )
        statuses: dict[str, dict[str, str]] = {}
        for batch_id, unit_id, status in member_rows.all():
            statuses.setdefault(batch_id, {})[unit_id] = status
        progress: list[dict[str, Any]] = []
        for batch in batches:
            requested = _json_loads(batch.requested_json, {}).get("requested", [])
            blocked_ids = {
                entry["item"].get("unit_id")
                for entry in _json_loads(batch.blocked_json, [])
                if isinstance(entry, dict) and isinstance(entry.get("item"), dict)
            }
            members = statuses.get(batch.batch_id, {})
            counts = dict.fromkeys(("queued", "running", "succeeded", "failed", "cancelled", "blocked"), 0)
            for item in requested if isinstance(requested, list) else []:
                unit_id = item.get("unit_id") if isinstance(item, dict) else None
                if unit_id in blocked_ids:
                    state = "blocked"
                else:
                    state = members.get(unit_id, "failed") if isinstance(unit_id, str) else "failed"
                counts[state] = counts.get(state, 0) + 1
            counts["total"] = sum(counts.values())
            progress.append(
                {
                    "batch_id": batch.batch_id,
                    "project_name": batch.project_name,
                    "operation": batch.operation,
                    "source": batch.source,
                    "created_at": dt_to_iso(batch.created_at),
                    "counts": counts,
                    "done": counts["queued"] == 0 and counts["running"] == 0,
                }
            )
        return progress

    async def delete_fresh_batch(self, *, project_name: str, batch_id: str, user_id: str) -> int:
        scope = (
            GenerationBatch.batch_id == batch_id,
            GenerationBatch.project_name == project_name,
            GenerationBatch.user_id == user_id,
        )
        if self.session.get_bind().dialect.name == "postgresql":
            # Serialize with membership FK checks before the fresh-snapshot delete.
            await self.session.execute(select(GenerationBatch.batch_id).where(*scope).with_for_update())
        result = await self.session.execute(
            sa_delete(GenerationBatch).where(
                *scope,
                ~select(Task.task_id).where(Task.batch_id == GenerationBatch.batch_id).exists(),
                ~select(BatchTask.task_id).where(BatchTask.batch_id == GenerationBatch.batch_id).exists(),
            )
        )
        await self.session.commit()
        return rowcount(result)

    async def get_active_tasks_for_resources(
        self,
        *,
        project_name: str,
        task_type: str,
        resource_ids: list[str],
        script_file: str | None = None,
        resource_type: str | None = None,
        user_id: str = DEFAULT_USER_ID,
    ) -> list[dict[str, Any]]:
        """Query currently active tasks that hit the ``idx_tasks_dedupe_active`` dedupe key.

        The match conditions are shared with the ``IntegrityError`` branch of :meth:`enqueue` via
        :func:`_active_dedupe_clauses`, so callers can detect conflicts and refuse before actually enqueuing, instead of
        letting ``enqueue``'s atomic dedupe silently fall back to the existing task. Results are ordered by enqueue time, so
        messages callers build from them do not drift with the implementation.
        """
        if not resource_ids:
            return []
        result = await self.session.execute(
            select(Task)
            .where(
                *_active_dedupe_clauses(
                    project_name=project_name,
                    user_id=user_id,
                    task_type=task_type,
                    script_file=script_file,
                    resource_type=resource_type,
                ),
                Task.resource_id.in_(resource_ids),
            )
            .order_by(Task.queued_at, Task.task_id)
        )
        return [_task_to_dict(t) for t in result.scalars().all()]

    # NOTE: In multi-user mode, override this method to add user_id filtering
    async def claim_next(
        self,
        media_type: str,
        *,
        pool_full_providers: frozenset[str] | None = None,
        owned_task_ids: frozenset[str] = frozenset(),
    ) -> dict[str, Any] | None:
        """领取下一个 queued 任务。

        ``pool_full_providers`` 为本 cycle 已知池满的 provider_id 集合（黑名单语义）：
        - ``None`` / 空集合 —— 不做 provider 过滤
        - 非空集合 —— 按排队时记录的 ``provider_id`` 排除这些 provider 的任务，所有任务类型
          同一口径。``provider_id IS NULL`` 的老数据和 ``provider_id`` 不在已知池集合里的任务
          （例如自定义 provider 被删除）都不会被排除，worker claim 后再校验容量。

        记录的 provider 可能已与项目现状不一致，按记录过滤不会让任务永久卡住：黑名单只含
        此刻占满的 provider，它们的在跑任务结束后就会空出槽位，任务届时照常被领取，由执行
        入口按现状核对 provider，不一致时改写记录并原位回队。

        ``owned_task_ids`` 排除仍由 Worker 持有的任务。回队已经提交、旧执行体尚未收到响应时，
        任务应等旧归属释放后才允许下一次认领。

        采用黑名单语义而非白名单（早期实现）的原因：白名单会把"已知但未在当前
        ``_pools`` 里的 provider"任务永久过滤掉（例如自定义 provider 被禁用 / 删除），
        导致静默堆积。黑名单只排除已知池满，未知 provider 任务正常 claim 走 worker
        二次解析（解析失败走 mark_failed 兜底，不会无声卡死）。
        """
        now = utc_now()

        params: dict[str, Any] = {"media_type": media_type}
        provider_filter = ""
        if pool_full_providers:
            # Both SQLite and PG support expanding bindparam: list form + NOT IN (:providers)
            provider_filter = "AND (tasks.provider_id IS NULL OR tasks.provider_id NOT IN :providers)"
            params["providers"] = tuple(pool_full_providers)
        ownership_filter = ""
        if owned_task_ids:
            ownership_filter = "AND tasks.task_id NOT IN :owned_ids"
            params["owned_ids"] = tuple(owned_task_ids)

        # Use raw SQL for the dependency join (clearer than ORM for self-join)
        raw_stmt = text(f"""
            SELECT tasks.task_id
            FROM tasks
            LEFT JOIN tasks AS dependency
              ON dependency.task_id = tasks.dependency_task_id
            WHERE tasks.status = 'queued'
              AND tasks.media_type = :media_type
              {provider_filter}
              {ownership_filter}
              AND (
                tasks.dependency_task_id IS NULL
                OR dependency.status = 'succeeded'
              )
            ORDER BY tasks.queued_at ASC
            LIMIT 1
        """)
        if "providers" in params:
            raw_stmt = raw_stmt.bindparams(sa_bindparam("providers", expanding=True))
        if "owned_ids" in params:
            raw_stmt = raw_stmt.bindparams(sa_bindparam("owned_ids", expanding=True))

        result = await self.session.execute(raw_stmt, params)
        row = result.first()
        if not row:
            return None

        target_task_id = row[0]

        # Update to running atomically; check rowcount to guard against concurrent claims
        update_result = await self.session.execute(
            update(Task)
            .where(Task.task_id == target_task_id, Task.status == "queued")
            .values(
                status="running",
                started_at=now,
                updated_at=now,
            )
        )
        if rowcount(update_result) == 0:
            # Another worker claimed this task between our SELECT and UPDATE
            await self.session.rollback()
            return None
        await self.session.flush()

        # Reload task
        result = await self.session.execute(select(Task).where(Task.task_id == target_task_id))
        running_task = result.scalar_one()
        task_data = _task_to_dict(running_task)
        await self.session.commit()
        return task_data

    async def mark_succeeded(
        self, task_id: str, result: dict[str, Any] | None = None, *, expected_project_name: str | None = None
    ) -> int:
        """任务仍在 running 且项目归属相符时写入成功，返回受影响行数。"""
        now = utc_now()

        statement = update(Task).where(Task.task_id == task_id, Task.status == "running")
        if expected_project_name is not None:
            statement = statement.where(Task.project_name == expected_project_name)
        update_result = await self.session.execute(
            statement.values(
                status="succeeded",
                result_json=_json_dumps(result or {}),
                error_message=None,
                finished_at=now,
                updated_at=now,
            )
        )
        affected = rowcount(update_result)
        if affected == 0:
            return 0

        await self.session.flush()
        res = await self.session.execute(select(Task).where(Task.task_id == task_id))
        done_task = res.scalar_one()
        self._record_terminal_event(done_task, status="succeeded")
        await self.session.commit()
        return affected

    async def mark_failed(self, task_id: str, error_message: str) -> int:
        """SQL `WHERE status='running'` guard; returns the affected row count.

        rows=0 means the task is no longer running (another path landed a terminal state); the write has no effect and the caller only logs.
        Cascade failure (dependent tasks) uses a separate path.
        """
        affected = await self._mark_failed_running(task_id=task_id, error_message=error_message)
        if affected == 0:
            return 0

        await self._cascade_failed_queued(task_id=task_id, error_message=error_message)
        await self.session.commit()
        return affected

    async def retry_artifact_download(self, task_id: str) -> dict[str, Any]:
        """Flip a recoverable download-failed task back to running in place and reopen the original ApiCall for resume settlement.

        The ``provider_id`` needed for dispatch is also a qualifying condition: once the status flips to running this method
        has committed, and if dispatch then refused there would be no rollback point; the task would stay running forever with nobody picking it up.
        """
        stored_version = cast(Task.updated_at, String)
        result = await self.session.execute(
            self._scope_query(select(Task, stored_version.label("stored_version")).where(Task.task_id == task_id), Task)
        )
        row = result.one_or_none()
        if row is None:
            raise ValueError(f"task is not eligible for artifact download retry: {task_id}")
        task, version = row
        parsed = parse_failure(task.error_message or "")
        if (
            task.status != "failed"
            or parsed is None
            or parsed[0] != "artifact_download_failed"
            or not task.provider_job_id
            or not task.provider_id
        ):
            raise ValueError(f"task is not eligible for artifact download retry: {task_id}")
        # For tasks that landed artifact_download_failed, the call may be stuck at failed (settled after the first download was
        # exhausted) or at pending (download exhausted on the resume path, with a window between settlement and the task status
        # flip). Both are accepted and flipped back to pending in place: still the same call, no new billing row; the previous
        # download's failure text and machine code are cleared too, otherwise after a successful retry resume settlement only
        # flips the status and this success row would keep showing download_failed.
        # The call row is looked up via ``api_calls.task_id``: that is the single source of truth for the task-call link.
        call_row = await self.session.execute(
            select(ApiCall.id)
            .where(
                ApiCall.task_id == task_id,
                ApiCall.status.in_((CallStatus.FAILED, CallStatus.PENDING)),
            )
            .order_by(ApiCall.id.desc())
            .limit(1)
        )
        call_id = call_row.scalars().first()
        if call_id is None:
            raise ValueError(f"task has no settleable api call for artifact download retry: {task_id}")
        call_update = await self.session.execute(
            update(ApiCall)
            .where(ApiCall.id == call_id, ApiCall.status.in_((CallStatus.FAILED, CallStatus.PENDING)))
            .values(
                status=CallStatus.PENDING,
                finished_at=None,
                error_message=None,
                error_code=None,
                error_params=None,
            )
        )
        if rowcount(call_update) != 1:
            await self.session.rollback()
            raise ValueError(f"api call is not eligible for artifact download retry: {call_id}")
        now = utc_now()
        updated_at = max(now, as_utc(task.updated_at) + timedelta(microseconds=1))
        task_update = await self.session.execute(
            update(Task)
            .where(Task.task_id == task_id, Task.status == "failed", stored_version == version)
            .values(status="running", error_message=None, finished_at=None, started_at=now, updated_at=updated_at)
        )
        if rowcount(task_update) != 1:
            await self.session.rollback()
            raise ValueError(f"task is not eligible for artifact download retry: {task_id}")
        await self.session.commit()
        refreshed = await self.session.execute(select(Task).where(Task.task_id == task_id))
        return _task_to_dict(refreshed.scalar_one())

    async def _mark_failed_running(self, *, task_id: str, error_message: str) -> int:
        """Single point: mark a running task failed; returns the affected row count. No commit."""
        now = utc_now()
        update_result = await self.session.execute(
            update(Task)
            .where(Task.task_id == task_id, Task.status == "running")
            .values(
                status="failed",
                error_message=bound_reason(error_message, FAILURE_MESSAGE_LIMIT),
                finished_at=now,
                updated_at=now,
            )
        )
        affected = rowcount(update_result)
        if affected == 0:
            return 0

        await self.session.flush()
        res = await self.session.execute(select(Task).where(Task.task_id == task_id))
        failed_task = res.scalar_one()
        self._record_terminal_event(failed_task, status="failed")
        return affected

    async def _mark_failed_queued_dep(self, *, task_id: str, error_message: str) -> int:
        """Cascade only: mark a queued dependent task failed; returns the affected row count. No commit."""
        now = utc_now()
        update_result = await self.session.execute(
            update(Task)
            .where(Task.task_id == task_id, Task.status == "queued")
            .values(
                status="failed",
                error_message=bound_reason(error_message, FAILURE_MESSAGE_LIMIT),
                finished_at=now,
                updated_at=now,
            )
        )
        affected = rowcount(update_result)
        if affected == 0:
            return 0

        await self.session.flush()
        res = await self.session.execute(select(Task).where(Task.task_id == task_id))
        failed_task = res.scalar_one()
        self._record_terminal_event(failed_task, status="failed")
        return affected

    async def _cascade_failed_queued(self, *, task_id: str, error_message: str) -> int:
        """Cascade failure along the dependency chain. `error_message` is passed down the chain as is (the root cause, not
        re-nested per level); each level only writes its direct blocker's `task_id` into the encoding, avoiding the
        near-exponential growth and truncation corruption from nesting the previous level's full encoding into new JSON.
        """
        result = await self.session.execute(
            select(Task.task_id)
            .where(
                Task.dependency_task_id == task_id,
                Task.status == "queued",
            )
            .order_by(Task.queued_at.asc())
        )
        dependent_ids = [row[0] for row in result.all()]

        cascaded = 0
        for dep_id in dependent_ids:
            blocked_message = _encode_bounded_cascade_failure(dependency_task_id=task_id, reason=error_message)
            affected = await self._mark_failed_queued_dep(task_id=dep_id, error_message=blocked_message)
            if affected == 0:
                continue
            cascaded += affected
            cascaded += await self._cascade_failed_queued(task_id=dep_id, error_message=error_message)
        return cascaded

    async def get_cancel_preview(self, task_id: str) -> dict[str, Any]:
        """Preview the impact of cancelling a queued task: list the queued downstream tasks that would be cancelled with it.

        Cancellation is only open to ``queued``; running tasks raise ``TaskNotCancellableError``. Terminal tasks still return
        a summary and the caller decides whether to proceed.
        """
        result = await self.session.execute(self._scope_query(select(Task).where(Task.task_id == task_id), Task))
        task = result.scalar_one_or_none()
        if not task:
            raise ValueError(f"Task '{task_id}' does not exist")
        if task.status == "running":
            raise TaskNotCancellableError(task_id)

        task_summary = {
            "task_id": task.task_id,
            "project_name": task.project_name,
            "task_type": task.task_type,
            "resource_id": task.resource_id,
            "status": task.status,
        }

        cascaded = await self._collect_queued_dependents(task_id)
        return {"task": task_summary, "cascaded": cascaded}

    async def _collect_queued_dependents(self, task_id: str) -> list[dict[str, Any]]:
        """Recursively collect summaries of all queued tasks depending on task_id."""
        result = await self.session.execute(
            select(Task.task_id, Task.task_type, Task.resource_id, Task.project_name)
            .where(
                Task.dependency_task_id == task_id,
                Task.status == "queued",
            )
            .order_by(Task.queued_at.asc())
        )
        dependents = []
        for row in result.all():
            summary = {"task_id": row[0], "task_type": row[1], "resource_id": row[2], "project_name": row[3]}
            dependents.append(summary)
            dependents.extend(await self._collect_queued_dependents(row[0]))
        return dependents

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        """Cancel a queued task and cascade-cancel the queued downstream tasks depending on it.

        - ``queued`` -> ``cancelled('user')``, downstream ``cancelled('cascade')`` (incl. grandchildren);
        - ``running`` -> raises ``TaskNotCancellableError``, the task runs to completion;
        - terminal (succeeded/failed/cancelled) -> ``skipped_terminal``.

        The race where a worker claims the task after it was read as queued but before the UPDATE is also refused as running.
        """
        result = await self.session.execute(self._scope_query(select(Task).where(Task.task_id == task_id), Task))
        task = result.scalar_one_or_none()
        if not task:
            raise ValueError(f"Task '{task_id}' does not exist")

        cancelled: list[dict[str, Any]] = []
        skipped_terminal: list[dict[str, Any]] = []
        if task.status in TERMINAL_TASK_STATUSES:
            skipped_terminal.append(_task_to_dict(task))
            return {"cancelled": cancelled, "skipped_terminal": skipped_terminal}

        if await self._mark_cancelled(task.task_id, cancelled_by="user", cancelled=cancelled) is None:
            await self.session.rollback()
            await self.session.refresh(task)
            if task.status in TERMINAL_TASK_STATUSES:
                return {"cancelled": [], "skipped_terminal": [_task_to_dict(task)]}
            raise TaskNotCancellableError(task_id)

        await self.session.commit()
        return {"cancelled": cancelled, "skipped_terminal": skipped_terminal}

    async def _mark_cancelled(
        self,
        task_id: str,
        *,
        cancelled_by: str,
        cancelled: list[dict[str, Any]],
        from_statuses: tuple[str, ...] = ("queued",),
    ) -> dict[str, Any] | None:
        """Land tasks in ``from_statuses`` in the cancelled terminal state, then cascade-cancel queued downstream tasks.

        User cancellation only transitions from ``queued``; process-level interruption via ``finalize_interrupted``
        additionally allows ``running``. Downstream tasks are only claimed after upstream completes, so while upstream is
        unfinished downstream is necessarily still queued and the cascade only needs to handle ``queued``. Returns None when the UPDATE affects 0 rows.
        """
        now = utc_now()
        stmt = (
            update(Task)
            .where(Task.task_id == task_id, Task.status.in_(from_statuses))
            .values(
                status="cancelled",
                cancelled_by=cancelled_by,
                finished_at=now,
                updated_at=now,
            )
        )
        result = await self.session.execute(stmt)
        if rowcount(result) == 0:
            return None

        await self.session.flush()
        res = await self.session.execute(select(Task).where(Task.task_id == task_id))
        cancelled_task = res.scalar_one()
        task_data = _task_to_dict(cancelled_task)
        self._record_terminal_event(cancelled_task, status="cancelled")

        cancelled.append(task_data)
        dependents = await self.session.execute(
            select(Task.task_id)
            .where(Task.dependency_task_id == task_id, Task.status == "queued")
            .order_by(Task.queued_at.asc())
        )
        for dep_task_id in dependents.scalars().all():
            await self._mark_cancelled(dep_task_id, cancelled_by="cascade", cancelled=cancelled)
        return task_data

    async def persist_provider_job_id(
        self,
        task_id: str,
        job_id: str,
        *,
        endpoint: str | None = None,
        base_url: str | None = None,
    ) -> None:
        """Persist provider_job_id in a separate transaction; no WHERE status guard (called inside the worker, known to be running).

        Endpoint info is split by dimension: ``endpoint`` is the protocol identifier (custom providers only), stored in
        ``provider_endpoint``; ``base_url`` is the domain actually requested this time (both kinds of providers), stored in
        ``submitted_base_url``. Both land in the same UPDATE as job_id: the domain must be visible together with job_id,
        otherwise resume would have the job_id but no way to replay the original domain; the protocol identifier lands in the
        same batch so this provider job's protocol attribution can be queried. When None the column is not written: keeping
        the existing value is safer than clearing it (clearing means losing protocol attribution / giving up replay).

        Failure raises, and the worker's finally falls back to mark_failed (ADR 0007 fail-fast: an unpersisted submit counts
        as a total failure, avoiding "ghost tasks" that keep running at the provider while the DB has forgotten them).
        """
        now = utc_now()
        values: dict[str, Any] = {"provider_job_id": job_id, "updated_at": now}
        if endpoint is not None:
            values["provider_endpoint"] = endpoint
        if base_url is not None:
            values["submitted_base_url"] = base_url
        await self.session.execute(update(Task).where(Task.task_id == task_id).values(**values))
        await self.session.commit()

    async def persist_execution_checkpoint(self, task_id: str, checkpoint_json: str, provider_id: str) -> None:
        """Persist the once-only pre-submit checkpoint and actual provider atomically.

        The guarded transition is deliberately narrower than ordinary task metadata updates: only a running
        video task with neither a checkpoint nor a provider job may cross the submit boundary. A
        zero-row update is an execution conflict and must abort before the provider call.
        """
        result = await self.session.execute(
            update(Task)
            .where(
                Task.task_id == task_id,
                Task.task_type.in_(("video", "reference_video")),
                Task.status == "running",
                Task.execution_checkpoint_json.is_(None),
                Task.provider_job_id.is_(None),
            )
            .values(
                execution_checkpoint_json=checkpoint_json,
                provider_id=provider_id,
                updated_at=utc_now(),
            )
        )
        if rowcount(result) != 1:
            await self.session.rollback()
            raise ValueError(f"execution checkpoint persistence guard rejected task: {task_id}")
        await self.session.commit()

    async def persist_execution_provider_id(self, task_id: str, provider_id: str) -> None:
        """Rewrite ``task.provider_id``, the queued record that the worker's full-pool filtering and slot attribution go by.

        When written: tasks whose provider was inferred at claim time (legacy tasks without a record, or whose recorded
        provider no longer supports the media type) write back the inferred value; when the execution entry point resolves a
        provider from the project's current state that differs from the record, the actual value is written before requeuing,
        so the next claim lands in the new provider's slot. It does not pin the model and is not the execution identity. No
        WHERE status guard, for the same reason as ``persist_provider_job_id``.
        """
        now = utc_now()
        await self.session.execute(
            update(Task).where(Task.task_id == task_id).values(provider_id=provider_id, updated_at=now)
        )
        await self.session.commit()

    async def list_orphan_tasks_on_start(self) -> list[dict[str, Any]]:
        """Return running tasks for restart self-healing (ADR 0007)."""
        result = await self.session.execute(
            select(Task).where(Task.status == "running").order_by(Task.updated_at.asc())
        )
        return [_task_to_dict(t) for t in result.scalars().all()]

    async def finalize_interrupted(self, task_id: str) -> int:
        """Fallback for process-level interruption: land interrupted queued / running tasks as cancelled; returns the affected row count.

        Called by the worker when the execution coroutine is interrupted for process-level reasons (event loop teardown,
        shutdown timeout, etc.), so the task is not left ``running`` and restarted by self-healing on every restart. This is
        not user cancellation: user cancellation is only open to queued, see ``cancel_task``. After this task lands its
        terminal state, queued downstream tasks are cascade-cancelled.
        """
        data = await self._mark_cancelled(
            task_id,
            cancelled_by="interrupted",
            cancelled=[],
            from_statuses=("queued", "running"),
        )
        await self.session.commit()
        return 1 if data is not None else 0

    async def get_cancel_all_preview(self, project_name: str, *, exclude_media_types: Collection[str] = ()) -> int:
        """Return the number of currently queued tasks in the project; media types in ``exclude_media_types`` are not counted."""
        stmt = (
            select(func.count())
            .select_from(Task)
            .where(
                Task.project_name == project_name, Task.status == "queued", Task.media_type.not_in(exclude_media_types)
            )
        )
        result = await self.session.execute(self._scope_query(stmt, Task))
        return result.scalar_one()

    async def cancel_all_queued(
        self, project_name: str, *, exclude_media_types: Collection[str] = ()
    ) -> dict[str, Any]:
        """Cancel all queued tasks in the project; media types in ``exclude_media_types`` are not cancelled."""
        queued_result = await self.session.execute(
            self._scope_query(
                select(Task).where(
                    Task.project_name == project_name,
                    Task.status == "queued",
                    Task.media_type.not_in(exclude_media_types),
                ),
                Task,
            )
        )
        task_ids = [t.task_id for t in queued_result.scalars().all()]
        if not task_ids:
            return {"cancelled_count": 0, "skipped_running_count": 0}

        # UPDATE does not go through _scope_query (which only accepts Select); target rows are restricted by the set of ids queried within scope
        now = utc_now()
        stmt = (
            update(Task)
            .where(Task.task_id.in_(task_ids), Task.status == "queued")
            .values(
                status="cancelled",
                cancelled_by="user",
                finished_at=now,
                updated_at=now,
            )
        )
        result = await self.session.execute(stmt)
        cancelled_count = rowcount(result)

        await self.session.flush()
        refreshed = await self.session.execute(
            select(Task).where(Task.task_id.in_(task_ids), Task.status == "cancelled")
        )
        for updated_task in refreshed.scalars().all():
            self._record_terminal_event(updated_task, status="cancelled")

        await self.session.commit()
        # In a race some tasks may be claimed by a worker before the UPDATE; skipped = expected cancellations - actual cancellations
        skipped = len(task_ids) - cancelled_count
        return {
            "cancelled_count": cancelled_count,
            "skipped_running_count": max(0, skipped),
        }

    async def requeue_running(self, *, limit: int = 1000) -> int:
        """Rescue wrench: bulk requeue running tasks (kept for manual ops use).

        The worker no longer calls this at startup; it uses ``list_orphan_tasks_on_start`` + ``resume_video`` instead (ADR 0007).
        """
        now = utc_now()
        limit = max(1, min(5000, limit))

        # Step 1: collect task_ids to requeue
        id_result = await self.session.execute(
            select(Task.task_id).where(Task.status == "running").order_by(Task.updated_at.asc()).limit(limit)
        )
        task_ids = [row[0] for row in id_result.all()]
        if not task_ids:
            return 0

        # Step 2: batch UPDATE — single round-trip for all tasks
        await self.session.execute(
            update(Task)
            .where(Task.task_id.in_(task_ids), Task.status == "running")
            .values(
                status="queued",
                started_at=None,
                finished_at=None,
                updated_at=now,
                result_json=None,
                error_message=None,
            )
        )
        await self.session.flush()

        # Step 3: reload updated tasks in one SELECT IN
        rows = await self.session.execute(select(Task).where(Task.task_id.in_(task_ids), Task.status == "queued"))
        requeued_tasks = rows.scalars().all()

        await self.session.commit()
        return len(requeued_tasks)

    async def get(self, task_id: str) -> dict[str, Any] | None:
        stmt = select(Task).where(Task.task_id == task_id)
        stmt = self._scope_query(stmt, Task)
        result = await self.session.execute(stmt)
        task = result.scalar_one_or_none()
        return _task_to_dict(task) if task else None

    async def get_active_snapshot(self, *, project_name: str | None = None) -> tuple[list[dict[str, Any]], bool]:
        latest_model = (
            select(ApiCall.model)
            .where(ApiCall.task_id == Task.task_id)
            .order_by(ApiCall.started_at.desc(), ApiCall.id.desc())
            .limit(1)
            .scalar_subquery()
        )
        stmt = select(Task, case((Task.status == "running", latest_model)))
        if project_name is None:
            stmt = stmt.where(Task.status.in_(ACTIVE_TASK_STATUSES)).order_by(Task.status, Task.queued_at, Task.task_id)
        else:
            active_statuses = [literal(status, literal_execute=True) for status in ACTIVE_TASK_STATUSES]
            stmt = stmt.where(Task.project_name == project_name, Task.status.in_(active_statuses)).order_by(
                Task.project_name, Task.user_id, Task.task_type, Task.resource_id, Task.task_id
            )
        rows = (await self.session.execute(self._scope_query(stmt.limit(ACTIVE_TASK_SNAPSHOT_LIMIT + 1), Task))).all()
        items = [{**_task_to_dict(task), "model": model} for task, model in rows[:ACTIVE_TASK_SNAPSHOT_LIMIT]]
        return items, len(rows) > ACTIVE_TASK_SNAPSHOT_LIMIT

    async def get_many(self, task_ids: list[str], *, project_name: str | None = None) -> dict[str, dict[str, Any]]:
        if not task_ids:
            return {}
        stmt = select(Task).where(Task.task_id.in_(task_ids))
        if project_name is not None:
            stmt = stmt.where(Task.project_name == project_name)
        rows = await self.session.execute(self._scope_query(stmt, Task))
        return {task.task_id: _task_to_dict(task) for task in rows.scalars()}

    async def list_tasks(
        self,
        *,
        project_name: str | None = None,
        status: str | None = None,
        task_type: str | None = None,
        resource_id: str | None = None,
        source: str | None = None,
        batch_id: str | None = None,
        updated_since: datetime | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        page = max(1, page)
        page_size = max(1, min(500, page_size))
        offset = (page - 1) * page_size

        filters = []
        if project_name:
            filters.append(Task.project_name == project_name)
        if status:
            filters.append(Task.status == status)
        if task_type:
            filters.append(Task.task_type == task_type)
        if resource_id is not None:
            filters.append(Task.resource_id == resource_id)
        if source:
            filters.append(Task.source == source)
        if batch_id:
            # Membership is batch_tasks: a deduplicated task adopted by this batch belongs to it too.
            filters.append(Task.task_id.in_(select(BatchTask.task_id).where(BatchTask.batch_id == batch_id)))
        if updated_since is not None:
            # Incremental sync (API G24): inclusive, so a row written in the same instant as the previous read's
            # ``server_time`` is not lost; the client dedupes by task id.
            filters.append(Task.updated_at >= _as_utc(updated_since))

        count_stmt = select(func.count()).select_from(Task).where(*filters)
        count_stmt = self._scope_query(count_stmt, Task)
        total = (await self.session.execute(count_stmt)).scalar() or 0

        items_stmt = (
            select(Task)
            .where(*filters)
            .order_by(Task.updated_at.desc(), Task.queued_at.desc())
            .limit(page_size)
            .offset(offset)
        )
        items_stmt = self._scope_query(items_stmt, Task)
        result = await self.session.execute(items_stmt)
        items = [_task_to_dict(t) for t in result.scalars().all()]
        await self._attach_running_models(items)

        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    async def _attach_running_models(self, items: list[dict[str, Any]]) -> None:
        """Attach the model actually called to running tasks (from the task's latest call record); other tasks get model None.

        Queued tasks have not made a call yet and their model is unresolved; usage record filtering by model therefore counts them as non-matching.
        """
        for item in items:
            item["model"] = None
        running = {item["task_id"]: item for item in items if item["status"] == "running"}
        if not running:
            return
        stmt = (
            select(ApiCall.task_id, ApiCall.model)
            .where(ApiCall.task_id.in_(running.keys()))
            .order_by(ApiCall.started_at.asc(), ApiCall.id.asc())
        )
        for task_id, model in (await self.session.execute(stmt)).all():
            running[task_id]["model"] = model

    async def get_stats(self, *, project_name: str | None = None) -> dict[str, int]:
        filters = []
        if project_name:
            filters.append(Task.project_name == project_name)

        # Group by status
        stmt = select(Task.status, func.count().label("cnt")).where(*filters).group_by(Task.status)
        stmt = self._scope_query(stmt, Task)
        result = await self.session.execute(stmt)

        stats = {
            "queued": 0,
            "running": 0,
            "succeeded": 0,
            "failed": 0,
            "cancelled": 0,
            "total": 0,
        }
        total = 0
        for row in result.all():
            s, cnt = row[0], row[1]
            if s in stats:
                stats[s] = cnt
            total += cnt
        stats["total"] = total
        return stats

    async def acquire_or_renew_lease(
        self,
        *,
        name: str,
        owner_id: str,
        ttl: float,
    ) -> bool:
        now_epoch = time.time()
        lease_until = now_epoch + max(1.0, float(ttl))
        updated_at = utc_now()

        # Fast path: renew existing lease only when we own it or it's expired.
        update_result = await self.session.execute(
            update(WorkerLease)
            .where(
                WorkerLease.name == name,
                (WorkerLease.owner_id == owner_id) | (WorkerLease.lease_until <= now_epoch),
            )
            .values(
                owner_id=owner_id,
                lease_until=lease_until,
                updated_at=updated_at,
            )
        )
        if rowcount(update_result) > 0:
            await self.session.commit()
            return True

        # Slow path: lease row may not exist yet; try to create it.
        lease = WorkerLease(
            name=name,
            owner_id=owner_id,
            lease_until=lease_until,
            updated_at=updated_at,
        )
        self.session.add(lease)
        try:
            await self.session.commit()
            return True
        except IntegrityError:
            # Another worker won the race to insert; treat as normal contention.
            await self.session.rollback()
            return False

    async def release_lease(self, *, name: str, owner_id: str) -> None:
        await self.session.execute(
            sa_delete(WorkerLease).where(
                WorkerLease.name == name,
                WorkerLease.owner_id == owner_id,
            )
        )
        await self.session.commit()

    async def is_worker_online(self, *, name: str = "default") -> bool:
        now_epoch = time.time()
        result = await self.session.execute(select(WorkerLease.lease_until).where(WorkerLease.name == name))
        row = result.first()
        if not row:
            return False
        return row[0] > now_epoch

    async def get_worker_lease(self, *, name: str = "default") -> dict[str, Any] | None:
        result = await self.session.execute(select(WorkerLease).where(WorkerLease.name == name))
        row = result.scalar_one_or_none()
        if not row:
            return None
        return {
            "name": row.name,
            "owner_id": row.owner_id,
            "lease_until": row.lease_until,
            "updated_at": dt_to_iso(row.updated_at),
            "is_online": row.lease_until > time.time(),
        }
