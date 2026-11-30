"""add resource_type column to tasks for image_edit dedup

Revision ID: e167b56a3e79
Revises: bd25b66f82e8
Create Date: 2026-07-16 17:15:46.753303

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e167b56a3e79"
down_revision: str | Sequence[str] | None = "bd25b66f82e8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _drop_dedup_index_if_exists() -> None:
    """Cross-dialect safe drop: the DB may never have created the index because of historical migration drift; avoid OperationalError."""
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect in ("sqlite", "postgresql"):
        op.execute("DROP INDEX IF EXISTS idx_tasks_dedupe_active")
    else:
        op.drop_index("idx_tasks_dedupe_active", table_name="tasks")


def _collapse_duplicate_active_tasks_for_downgrade() -> None:
    """Before downgrading, fold duplicate active tasks created by removing resource_type, to avoid unique-key conflicts when rebuilding the narrow index.

    After the upgrade, active image_edit tasks of different asset types with the same name (e.g. a character
    and a prop both named "Jade Pendant") can coexist; before a downgrade restores the narrow index without
    resource_type, in each group that now collides, only the earliest-enqueued one is kept, and the rest are
    soft-cancelled with the existing cancel semantics (see ``TaskRepository.cancel_task``): the status is
    changed directly without emitting a terminal event, since the downgrade path does not depend on event
    notification; rows are kept and only active tasks not yet terminal are removed from consideration, with no hard delete.
    """
    op.execute(
        sa.text(
            """
            UPDATE tasks
            SET status = 'cancelled',
                cancelled_by = 'system',
                error_message = 'resource_type 列降级：与其他资源类型的同名活动任务合并去重',
                finished_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE status IN ('queued', 'running', 'cancelling')
              AND task_id NOT IN (
                  SELECT task_id FROM (
                      SELECT task_id,
                             ROW_NUMBER() OVER (
                                 PARTITION BY project_name, task_type, resource_id, COALESCE(script_file, '')
                                 ORDER BY queued_at, task_id
                             ) AS rn
                      FROM tasks
                      WHERE status IN ('queued', 'running', 'cancelling')
                  ) ranked
                  WHERE rn = 1
              )
            """
        )
    )


def upgrade() -> None:
    """Add the resource_type column and include it in the dedup index.

    Only image_edit tasks write this column (the task_type of other task types already distinguishes the
    resource kind); when asset types differ but names are the same (e.g. a character and a prop both named
    "Jade Pendant"), the original index does not look at resource type and would misjudge edits of two different
    resources as a duplicate enqueue.
    """
    op.add_column("tasks", sa.Column("resource_type", sa.String(), nullable=True))
    _drop_dedup_index_if_exists()
    op.create_index(
        "idx_tasks_dedupe_active",
        "tasks",
        [
            "project_name",
            "task_type",
            "resource_id",
            sa.text("COALESCE(script_file, '')"),
            sa.text("COALESCE(resource_type, '')"),
        ],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running', 'cancelling')"),
        sqlite_where=sa.text("status IN ('queued', 'running', 'cancelling')"),
    )


def downgrade() -> None:
    """Restore dedup index without resource_type, then drop the column."""
    _drop_dedup_index_if_exists()
    _collapse_duplicate_active_tasks_for_downgrade()
    op.create_index(
        "idx_tasks_dedupe_active",
        "tasks",
        ["project_name", "task_type", "resource_id", sa.text("COALESCE(script_file, '')")],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running', 'cancelling')"),
        sqlite_where=sa.text("status IN ('queued', 'running', 'cancelling')"),
    )
    op.drop_column("tasks", "resource_type")
