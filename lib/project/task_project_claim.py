"""Claims on projects by running tasks.

Tasks locate the project directory by project name. Running tasks can't be cancelled and finish normally when
the project is deleted; if the project is deleted or replaced by an overwrite import during execution, the same
name may afterwards point to a different project. Deleting or overwriting a project revokes the claims of that
project's running tasks; before writing artifacts and write-backs, tasks re-check via
:func:`ensure_task_project_claim` and abandon the write if the claim has been revoked.

Claims and revocations only take effect within this process: the delete-project route, the import-project route
and the generation worker run in the same process.
"""

from __future__ import annotations

import threading
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


class ProjectDeletedDuringTaskError(RuntimeError):
    """The project claimed by the task was deleted while the task was running."""

    def __init__(self, project_name: str) -> None:
        super().__init__(f"Project '{project_name}' was deleted while the task was running")
        self.project_name = project_name


# Tasks whose claims have been revoked. When a project is deleted, a task may already be claimed but not yet in its
# execution context, so revocations are stored per task and removed when the task leaves its execution context.
_revoked_task_ids: set[str] = set()
_revoked_lock = threading.Lock()


@dataclass(frozen=True, slots=True)
class TaskProjectClaim:
    task_id: str
    project_name: str | None

    @property
    def revoked(self) -> bool:
        with _revoked_lock:
            return self.task_id in _revoked_task_ids


_current_claim: ContextVar[TaskProjectClaim | None] = ContextVar("task_project_claim", default=None)


@contextmanager
def claim_task_project(task_id: str, project_name: str | None) -> Generator[TaskProjectClaim]:
    """Claim the project within the context of a running task.

    The claim propagates via ``contextvars``; coroutines spawned within the context and ``asyncio.to_thread`` threads
    all see it.
    """
    claim = TaskProjectClaim(task_id, project_name)
    token = _current_claim.set(claim)
    try:
        yield claim
    finally:
        _current_claim.reset(token)
        with _revoked_lock:
            _revoked_task_ids.discard(task_id)


def revoke_task_project_claims(task_ids: Iterable[str]) -> None:
    """Revoke these tasks' claims on the project."""
    with _revoked_lock:
        _revoked_task_ids.update(task_ids)


def restore_task_project_claims(task_ids: Iterable[str]) -> None:
    """Restore these tasks' claims on the project: the deletion or overwrite that revoked them did not complete, and the
    project is kept as-is.

    Tasks that had already seen the revocation on re-check and abandoned their write before the restore are not
    restored with them.
    """
    with _revoked_lock:
        _revoked_task_ids.difference_update(task_ids)


def ensure_task_project_claim(project_name: str) -> None:
    """Raise :class:`ProjectDeletedDuringTaskError` when the current task's claim is for ``project_name`` and has been
    revoked.

    Does nothing outside a task execution context, or when operating on a different project.
    """
    claim = _current_claim.get()
    if claim is not None and claim.project_name == project_name and claim.revoked:
        raise ProjectDeletedDuringTaskError(project_name)


__all__ = [
    "ProjectDeletedDuringTaskError",
    "TaskProjectClaim",
    "claim_task_project",
    "ensure_task_project_claim",
    "restore_task_project_claims",
    "revoke_task_project_claims",
]
