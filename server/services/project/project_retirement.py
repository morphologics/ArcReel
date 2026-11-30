"""Wrap-up shared by project deletion and overwrite import, and reverting records when a deleted project is restored.

Both deleting a project and overwrite import turn the existing project under the name into a deleted project: queued
tasks are cancelled; tasks, batches, call records and assistant sessions are moved to the tombstone name; running
tasks have their claim on the project voided and give up writing to disk. Any later project using this name, whether
brought in by the overwrite import or created or imported after deletion, does not inherit these records. When a
deleted project is restored, the records are moved from the tombstone name back to the restored project name; when
it is restored under a new name because the original name is taken, the Agent context records of the assistant
sessions move with the project directory to the storage key derived from the new directory.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lib.agent.agent_session_store import make_project_key
from lib.agent.agent_session_store.rekey import SessionRekey
from lib.db.repositories.project_records import (
    parse_deleted_project_name,
    restore_project_records,
    retire_project_records,
    retired_agent_session_ids,
)
from lib.infra.async_thread import EventLoopBridge, run_noninterruptible_async, run_sync_transaction
from lib.material.formal_objects import retiring_project_references
from lib.project.task_project_claim import restore_task_project_claims, revoke_task_project_claims


@asynccontextmanager
async def retiring_project(session_factory: async_sessionmaker[AsyncSession], project_dir: Path) -> AsyncGenerator[str]:
    """收尾目录 ``project_dir`` 里的现有项目，``async with`` 块拿到墓碑名，在块里把项目目录移成同名的已删除项目。

    进入时在一个事务里先补齐项目此刻实际持有的正式对象引用（已发布、尚未结算的提交只有占用），再取消排队中的
    任务、把记录改挂墓碑名，并作废执行中任务的认领；块正常结束才提交，提交开始后不被取消打断。块或提交抛错时
    事务回滚、认领恢复，现有项目的记录保持原样，目录由块的调用方还原。从补齐到提交或回滚，这个目录上的新远端
    图片保存在上传前失败，墓碑里不会有没被引用持有的远端版本。
    """
    project_name = project_dir.name
    async with session_factory() as session, retiring_project_references(session, project_name, project_dir):
        tombstone, running_task_ids = await retire_project_records(session, project_name)
        revoke_task_project_claims(running_task_ids)
        try:
            yield tombstone
            await run_noninterruptible_async(session.commit())
        except BaseException:
            await session.rollback()
            restore_task_project_claims(running_task_ids)
            raise


async def restore_retired_project(
    session_factory: async_sessionmaker[AsyncSession],
    tombstone: str,
    project_dir: Path,
    *,
    sdk_config_dir: Path,
) -> None:
    """After a deleted project is restored to ``project_dir``, move the records under the tombstone name ``tombstone``
    back to the restored project name and commit; once the commit starts it is not interrupted by cancellation.

    When the restored name differs from the one before deletion, the Agent session storage key (derived from the
    absolute path of the project directory) must change too: in the same transaction, the database transcript
    mirrors of this project's sessions are moved to the new directory's key, and after commit the SDK local records
    under ``sdk_config_dir`` are moved. The original key now belongs to the project occupying the original name, so
    only these sessions are moved.
    """
    async with session_factory() as session:
        rekey = await _session_rekey(session, tombstone, project_dir)
        if rekey is not None:
            await rekey.rewrite_records(session)
        await restore_project_records(session, tombstone, project_dir.name)
        await run_noninterruptible_async(session.commit())
    if rekey is not None:
        await run_sync_transaction(rekey.move_local_transcripts, sdk_config_dir)


async def _session_rekey(session: AsyncSession, tombstone: str, project_dir: Path) -> SessionRekey | None:
    parsed = parse_deleted_project_name(tombstone)
    if parsed is None or parsed[0] == project_dir.name:
        return None
    return SessionRekey.of(
        await retired_agent_session_ids(session, tombstone),
        make_project_key(project_dir),
        source_key=make_project_key(project_dir.parent / parsed[0]),
    )


type RetireProject = Callable[[Path], AbstractContextManager[str]]
"""在工作线程里收尾目录里的现有项目，``with`` 块里替换项目目录，语义同 :func:`retiring_project`。"""


def retire_project_on(bridge: EventLoopBridge, session_factory: async_sessionmaker[AsyncSession]) -> RetireProject:
    """Wrap-up for the synchronous import flow: entering and leaving the ``with`` block are posted back to ``bridge``'s
    event loop to run, while the block itself stays on the calling thread.

    Only usable in a worker thread.
    """

    @contextmanager
    def _retire(project_dir: Path) -> Generator[str]:
        retirement = retiring_project(session_factory, project_dir)
        tombstone = bridge.run(retirement.__aenter__())
        try:
            yield tombstone
        except BaseException as exc:
            bridge.run(retirement.__aexit__(type(exc), exc, exc.__traceback__))
            raise
        bridge.run(retirement.__aexit__(None, None, None))

    return _retire


__all__ = ["RetireProject", "restore_retired_project", "retire_project_on", "retiring_project"]
