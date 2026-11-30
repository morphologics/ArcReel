"""Upgrade/downgrade regression tests for Alembic migration e167b56a3e79 (tasks.resource_type + dedupe index).

On downgrade, if there are active tasks colliding across resource_type (allowed to coexist after upgrade, not allowed
by the narrow index the downgrade restores), the later-queued one must be soft-cancelled first, otherwise rebuilding
the unique index fails on the constraint.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config

from alembic import command

_MIGRATION = "*_add_resource_type_column_to_tasks_for_.py"


def _insert_task(
    conn: sa.Connection,
    *,
    task_id: str,
    resource_type: str,
    resource_id: str,
    queued_at: str,
    status: str = "queued",
) -> None:
    conn.execute(
        sa.text(
            """
            INSERT INTO tasks
                (task_id, project_name, task_type, media_type, resource_id, resource_type,
                 status, source, queued_at, updated_at)
            VALUES
                (:task_id, 'demo', 'image_edit', 'image', :resource_id, :resource_type,
                 :status, 'webui', :queued_at, :queued_at)
            """
        ),
        {
            "task_id": task_id,
            "resource_id": resource_id,
            "resource_type": resource_type,
            "status": status,
            "queued_at": queued_at,
        },
    )


def test_downgrade_collapses_conflicting_active_tasks(
    alembic_cfg: tuple[Config, Path], migration_revisions: Callable[[str], tuple[str, str]]
):
    """Same-named active tasks across resource_type, allowed to coexist after upgrade, should be soft-cancelled down to a
    single one before downgrade.
    """
    revision_id, parent_revision_id = migration_revisions(_MIGRATION)
    cfg, db_path = alembic_cfg
    command.upgrade(cfg, revision_id)

    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            # Active image_edit tasks for a character and a prop both named "Jade Pendant" coexisting in the same project:
            # project_name / task_type / resource_id / script_file are all the same, only resource_type differs.
            _insert_task(
                conn,
                task_id="task-a",
                resource_type="character",
                resource_id="玉佩",
                queued_at="2026-07-16 10:00:00",
            )
            _insert_task(
                conn,
                task_id="task-b",
                resource_type="prop",
                resource_id="玉佩",
                queued_at="2026-07-16 10:00:01",
            )

        # Before downgrade this data legally coexists under the new index (with resource_type)
        with engine.begin() as conn:
            statuses = {row[0]: row[1] for row in conn.execute(sa.text("SELECT task_id, status FROM tasks")).fetchall()}
        assert statuses == {"task-a": "queued", "task-b": "queued"}

        command.downgrade(cfg, parent_revision_id)

        with engine.begin() as conn:
            rows = {
                row[0]: row
                for row in conn.execute(
                    sa.text("SELECT task_id, status, cancelled_by, error_message FROM tasks")
                ).fetchall()
            }

        # The earlier-queued one keeps its status, the later one is soft-cancelled (not hard-deleted)
        assert rows["task-a"][1] == "queued"
        assert rows["task-a"][2] is None
        assert rows["task-b"][1] == "cancelled"
        assert rows["task-b"][2] == "system"
        assert rows["task-b"][3] is not None

        # The narrow index is restored and there is no resource_type column
        with engine.begin() as conn:
            columns = {row[1] for row in conn.execute(sa.text("PRAGMA table_info(tasks)")).fetchall()}
        assert "resource_type" not in columns
    finally:
        engine.dispose()

    # Upgrading again should not error because of leftover data
    command.upgrade(cfg, revision_id)


def test_downgrade_without_conflict_is_noop_for_active_tasks(
    alembic_cfg: tuple[Config, Path], migration_revisions: Callable[[str], tuple[str, str]]
):
    """Without collisions across resource_type, downgrade should not change the status of any active task."""
    revision_id, parent_revision_id = migration_revisions(_MIGRATION)
    cfg, db_path = alembic_cfg
    command.upgrade(cfg, revision_id)

    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            _insert_task(
                conn,
                task_id="task-a",
                resource_type="character",
                resource_id="Alice",
                queued_at="2026-07-16 10:00:00",
            )
            _insert_task(
                conn,
                task_id="task-b",
                resource_type="prop",
                resource_id="玉佩",
                queued_at="2026-07-16 10:00:01",
            )

        command.downgrade(cfg, parent_revision_id)

        with engine.begin() as conn:
            statuses = {row[0]: row[1] for row in conn.execute(sa.text("SELECT task_id, status FROM tasks")).fetchall()}
        assert statuses == {"task-a": "queued", "task-b": "queued"}
    finally:
        engine.dispose()
