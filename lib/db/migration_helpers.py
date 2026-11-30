"""Schema helpers shared by Alembic migrations.

Placed under lib rather than alembic/: the import name ``alembic`` is taken by the installed alembic package, so
migration scripts cannot import a sibling module next to the versions directory. During migrations the project root
is already on sys.path (``prepend_sys_path = .`` in alembic.ini).
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from alembic import op


def _index_ddl(bind: Connection, table_name: str) -> dict[str, str]:
    """Read the raw DDL of the table's indexes from sqlite_master.

    ``sql IS NOT NULL`` filters out ``sqlite_autoindex_*`` implicitly created by UNIQUE constraints; they come with the
    table definition and have no separate DDL to replay.
    """
    rows = bind.execute(
        sa.text("SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = :table AND sql IS NOT NULL"),
        {"table": table_name},
    ).fetchall()
    return {row[0]: row[1] for row in rows}


@contextmanager
def preserve_sqlite_indexes(table_name: str) -> Generator[None]:
    """Keep indexes that cannot be reflected while SQLite rebuilds a table.

    On SQLite, adding/dropping columns with ``batch_alter_table`` goes through table rebuild, and SQLAlchemy cannot
    reflect expression-based indexes (reflection only gives ``SAWarning: Skipped unsupported reflection of
    expression-based index``), so such indexes silently disappear after the rebuild. That is how
    ``idx_tasks_dedupe_active`` on ``tasks`` was lost, which disables the dedupe gate and lets the same resource start
    two active tasks concurrently. On entry grab the raw DDL from ``sqlite_master``, on exit replay the missing ones as
    is, avoiding a copy of the index definition in the migration that would drift with later migrations. PostgreSQL uses
    native ALTER without rebuilding, so this is a no-op there.

    Replay is decided by "existed on entry, missing on exit" and cannot tell silent loss from intentional drop, so indexes
    the migration itself drops must be dropped outside this context (``DROP INDEX`` is native on both dialects and triggers no rebuild).
    """
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        yield
        return

    captured = _index_ddl(bind, table_name)
    yield
    surviving = _index_ddl(bind, table_name)
    for name, ddl in captured.items():
        if name not in surviving:
            op.execute(ddl)
