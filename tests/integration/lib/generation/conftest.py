"""Shared fixtures for the generation worker integration tests."""

from pathlib import Path

import pytest

from tests.fakes import bind_safe_session_factory


@pytest.fixture
async def worker_db(db_factory, monkeypatch):
    """Replace the global session factory that the worker touches directly with an in-memory database.

    ``_requeue_single_task`` and ``CapacityTable.from_db`` bypass the injected queue collaborator and write through
    the ``safe_session_factory`` imported at worker module level; bound to the in-memory database, these two paths
    really run, so assertions can land on row state.
    """
    bind_safe_session_factory(monkeypatch, db_factory)
    return db_factory


@pytest.fixture
def staged_project(tmp_path, monkeypatch) -> Path:
    """Point the worker's project lookup at the tmp project so staging cleanup lands on the real file system."""
    project_path = tmp_path / "demo"
    project_path.mkdir()

    class _PM:
        def get_project_path(self, _name: str) -> Path:
            return project_path

    monkeypatch.setattr("lib.generation.video_resume.get_project_manager", lambda: _PM())
    return project_path
