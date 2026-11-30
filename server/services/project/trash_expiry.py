"""Expiry cleanup of the project trash and deleted projects: once at application startup, then periodically."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from lib.infra.async_thread import run_sync_transaction
from lib.infra.data_root_layout import DataRootLayout, list_project_dirs
from lib.material.formal_objects import reconcile_and_collect, release_holder
from lib.project import deleted_projects, project_trash

logger = logging.getLogger(__name__)

SWEEP_INTERVAL_SECONDS = 6 * 3600


async def _sweep_loop(layout: DataRootLayout) -> None:
    while True:
        purged = 0
        try:
            project_dirs = await asyncio.to_thread(list_project_dirs, layout.projects_dir)
        except Exception:
            logger.warning("Project trash expiry cleanup failed to list projects, will retry next round", exc_info=True)
            project_dirs = []
        # One transaction per project: on shutdown only wait for the project currently being cleaned; a failure in one
        # project does not affect the others.
        for project_dir in project_dirs:
            try:
                count = await run_sync_transaction(project_trash.purge_expired, project_dir)
                purged += count
                if count:
                    await reconcile_and_collect(project_dir.name, project_dir)
            except Exception:
                logger.warning("Failed to clean up expired project trash records project=%s", project_dir.name, exc_info=True)
        if purged:
            logger.info("Purged %d expired project trash record(s)", purged)
        try:
            purged_projects = await run_sync_transaction(deleted_projects.purge_expired, layout)
        except Exception:
            logger.warning("Failed to clean up expired deleted projects, will retry next round", exc_info=True)
        else:
            if purged_projects:
                logger.info("Purged %d expired deleted project(s)", len(purged_projects))
            for tombstone in purged_projects:
                await _release_deleted_project(tombstone)
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)


async def _release_deleted_project(tombstone: str) -> None:
    """彻底删除的已删除项目不再持有正式对象；失败时维护循环在保留期过后兜底撤下。"""
    try:
        await release_holder(tombstone)
    except Exception:
        logger.warning("Failed to release the formal object references of a deleted project deleted=%s", tombstone, exc_info=True)


def start_trash_expiry(layout: DataRootLayout) -> asyncio.Task[None]:
    """Start the background cleanup loop: clean once immediately, then every :data:`SWEEP_INTERVAL_SECONDS`."""
    return asyncio.get_running_loop().create_task(_sweep_loop(layout), name="project-trash-expiry")


async def stop_trash_expiry(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
