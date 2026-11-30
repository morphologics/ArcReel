"""已删除项目留在数据库里的记录。

任务、批次、调用记录、助手会话、供应商素材关联与正式对象引用只按项目名关联项目。项目删除后这些行改挂到墓碑名上：费用统计仍按
已删除项目保留，同名新建或导入的项目查不到它们，活动任务的去重也不会把新请求并到旧任务上。
墓碑名带 ``#``，项目名只允许字母、数字与中划线，墓碑名不会与任何项目同名。已删除项目恢复时，记录从墓碑名
改回恢复后的项目名。
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from sqlalchemy import case, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from lib.db.base import utc_now
from lib.db.models.api_call import ApiCall
from lib.db.models.asset_library import ProviderAssetLink
from lib.db.models.object_storage import FormalObjectRef
from lib.db.models.session import AgentSession
from lib.db.models.task import GenerationBatch, Task

_DELETED_MARKER = "#deleted-"
_PROJECT_KEYED_MODELS = (Task, GenerationBatch, ApiCall, AgentSession, ProviderAssetLink, FormalObjectRef)
_DELETED_NAME_RE = re.compile(r"^([A-Za-z0-9-]+)#deleted-(\d{8}T\d{6}Z)$")


def _deleted_project_name(project_name: str, deleted_at: datetime) -> str:
    """Tombstone name records are re-pointed to after a project is deleted at ``deleted_at`` (UTC), e.g. ``demo#deleted-20261002T034309Z``.

    The frontend usage page parses the original name and deletion date from this form; when changing the format, update ``frontend/src/components/usage/usage-record-format.ts`` too.
    """
    return f"{project_name}{_DELETED_MARKER}{deleted_at:%Y%m%dT%H%M%SZ}"


def is_deleted_project_name(project_name: str) -> bool:
    """Whether ``project_name`` is a deleted project's tombstone name. Tombstone names are not valid project names and resolve to no project directory."""
    return _DELETED_MARKER in project_name


def parse_deleted_project_name(tombstone: str) -> tuple[str, datetime] | None:
    """Split a tombstone name back into the original project name and deletion time (UTC); ``None`` if not a tombstone name."""
    match = _DELETED_NAME_RE.fullmatch(tombstone)
    if match is None:
        return None
    return match[1], datetime.strptime(match[2], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


async def retire_project_records(session: AsyncSession, project_name: str) -> tuple[str, list[str]]:
    """In the ``session`` transaction, cancel the project's queued tasks and re-point all its records to the tombstone name; returns the tombstone name and the ids of running tasks.

    Does not commit: the caller commits so cancellation and renaming take effect together and readers never see half-done
    records. Running tasks cannot be cancelled and run to completion, with settlement landing under the tombstone name;
    the caller uses the returned ids to void their claim on the project so they give up writing to disk. Not per user:
    the project directory itself is not per user.
    """
    now = utc_now()
    tombstone = _deleted_project_name(project_name, now)
    queued = Task.status == "queued"
    retired_tasks = await session.execute(
        update(Task)
        .where(Task.project_name == project_name)
        .values(
            project_name=tombstone,
            status=case((queued, "cancelled"), else_=Task.status),
            cancelled_by=case((queued, "user"), else_=Task.cancelled_by),
            finished_at=case((queued, now), else_=Task.finished_at),
            updated_at=case((queued, now), else_=Task.updated_at),
        )
        .returning(Task.task_id, Task.status)
    )
    running_task_ids = [task_id for task_id, status in retired_tasks if status == "running"]
    for model in _PROJECT_KEYED_MODELS:
        if model is Task:
            continue
        stmt = update(model).where(model.project_name == project_name)
        if model is FormalObjectRef:
            stmt = stmt.where(FormalObjectRef.state != "pending")
        await session.execute(stmt.values(project_name=tombstone))
    return tombstone, running_task_ids


async def restore_project_records(session: AsyncSession, tombstone: str, project_name: str) -> None:
    """Move all records under tombstone name ``tombstone`` back to ``project_name``. Does not commit; tasks cancelled at deletion stay cancelled."""
    for model in _PROJECT_KEYED_MODELS:
        await session.execute(update(model).where(model.project_name == tombstone).values(project_name=project_name))


async def retired_agent_session_ids(session: AsyncSession, tombstone: str) -> list[str]:
    """SDK session ids of assistant sessions under tombstone name ``tombstone``."""
    rows = await session.scalars(select(AgentSession.sdk_session_id).where(AgentSession.project_name == tombstone))
    return list(rows)


__all__ = [
    "is_deleted_project_name",
    "parse_deleted_project_name",
    "restore_project_records",
    "retire_project_records",
    "retired_agent_session_ids",
]
