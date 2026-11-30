"""Regression for index survival of table-rebuilding downgrades of the tasks table on SQLite.

SQLAlchemy cannot reflect an expression-based partial unique index like ``idx_tasks_dedupe_active``, so any downgrade
that rebuilds the table via batch may silently drop it; losing it disables the dedupe gate, and two active tasks can
run concurrently for the same resource. Gate it from two angles: paired assertions per rebuilding migration
(pinpointing the exact migration), and a head->base walk of the whole chain that does not depend on the enumeration
(goes red when a new migration introduces the same defect).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.script import ScriptDirectory

from alembic import command

PROJECT_ROOT = Path(__file__).resolve().parents[5]
DEDUPE_INDEX = "idx_tasks_dedupe_active"

# tasks indexes each migration's downgrade drops explicitly: their disappearance is an expected rollback, distinct from
# silent loss by table rebuild.
INTENTIONAL_TASKS_INDEX_DROPS = {
    "26c2f9d11c8e": frozenset({"ix_tasks_batch_id"}),
    "285dbe1e9824": frozenset({"idx_tasks_status_provider_queued"}),
    "ea2e1a477bbf": frozenset({"ix_tasks_user_id"}),
    "e5b9c3d71a42": frozenset({"idx_tasks_updated_at", "idx_tasks_project_queued_at"}),
}

# Migrations whose downgrade rebuilds the tasks table via batch.
REBUILD_MIGRATIONS = [
    "26c2f9d11c8e",
    "d4f8b1c73a20",
    "c4a91f7d2b18",
    "285dbe1e9824",
    "548f6ca3e91c",
    "ea2e1a477bbf",
    "e5b9c3d71a42",
]

# initial schema: its downgrade drops the tasks table itself, so the full-chain walk stops here.
INITIAL_SCHEMA_REVISION = "156fe0aa0414"


def _tasks_indexes(db_path: Path) -> set[str] | None:
    """Index names on the tasks table; None when the table does not exist."""
    engine = sa.create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        exists = conn.execute(sa.text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'")).first()
        rows = conn.execute(sa.text("PRAGMA index_list('tasks')")).fetchall() if exists else []
    engine.dispose()
    return {r[1] for r in rows} if exists else None


@pytest.mark.parametrize("revision", REBUILD_MIGRATIONS)
def test_downgrade_keeps_indexes(alembic_cfg, revision):
    """After one downgrade step, none of the indexes from before the downgrade is missing, except those the migration
    itself drops explicitly.

    Step down from head to the migration under test instead of upgrading from base: the upgrade path also drops the
    dedupe index at ``ea2e1a477bbf`` and only rebuilds it at ``a3f1c9b27e54``, so when upgrading from base it does not
    exist on early migrations at all and the assertion would be empty. Switching back to upgrading from base would
    silently make these tests meaningless.
    """
    cfg, db_path = alembic_cfg
    down_revision = ScriptDirectory.from_config(cfg).get_revision(revision).down_revision
    command.upgrade(cfg, "head")
    command.downgrade(cfg, revision)

    before = _tasks_indexes(db_path)
    assert before is not None
    assert DEDUPE_INDEX in before

    command.downgrade(cfg, str(down_revision))
    after = _tasks_indexes(db_path)
    assert after is not None

    assert before - after == INTENTIONAL_TASKS_INDEX_DROPS.get(revision, frozenset())


def test_full_chain_downgrade_only_drops_intentional_indexes(alembic_cfg):
    """Step down from head to base; each step drops only the tasks indexes that migration drops explicitly.

    Does not depend on ``REBUILD_MIGRATIONS`` being complete: a new migration introducing the same pattern goes red here
    even if not registered in the list above. The dedupe index survives all the way to the initial schema that drops the
    table.
    """
    cfg, db_path = alembic_cfg
    script = ScriptDirectory.from_config(cfg)
    command.upgrade(cfg, "head")

    before = _tasks_indexes(db_path)
    assert before is not None
    assert DEDUPE_INDEX in before

    for revision in (s.revision for s in script.walk_revisions("base", "heads")):
        down_revision = script.get_revision(revision).down_revision
        if down_revision is None:
            target = "base"
        elif isinstance(down_revision, tuple):
            # YouReel: a merge revision (no schema change) goes down to one of its parents, leaving both branches
            target = down_revision[0]
        else:
            # exactly this revision, also while the merged branches are both applied (walk order is topological)
            target = f"{revision}@-1"
        command.downgrade(cfg, target)
        after = _tasks_indexes(db_path)
        if after is None:
            assert revision == INITIAL_SCHEMA_REVISION
            assert DEDUPE_INDEX in before
            return

        assert before - after == INTENTIONAL_TASKS_INDEX_DROPS.get(revision, frozenset()), (
            f"{revision} 降级丢失了未登记的 tasks 索引"
        )
        before = after

    pytest.fail(f"降到 base 也没走到 {INITIAL_SCHEMA_REVISION} 的删表步骤")
