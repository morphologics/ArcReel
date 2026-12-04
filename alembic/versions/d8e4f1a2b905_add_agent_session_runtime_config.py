"""Agent session metadata: session-level credential, main conversation model and reasoning effort columns

Revision ID: d8e4f1a2b905
Revises: 53c48cc753f5
Create Date: 2026-12-01 17:15:00.000000

Adds three nullable columns to ``agent_sessions``: ``credential_id``, ``model`` and ``reasoning_effort``.
``credential_id`` has no foreign key or cascade-to-null, keeping a deleted credential's original ID so "the referenced
credential was deleted" can be told apart from "an old session not yet initialised". Existing sessions get ``NULL`` in
all three and are initialised once from the current resolvable defaults on first resume.

YouReel fork: upstream parents this on ``c6f2d3a9b014`` (image input mode, a skipped feature); re-parented onto our
head ``53c48cc753f5`` so the chain keeps one head.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d8e4f1a2b905"
down_revision: str | Sequence[str] | None = "53c48cc753f5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _credentials_has_autoincrement() -> bool:
    bind = op.get_bind()
    ddl = bind.execute(
        sa.text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'agent_anthropic_credentials'")
    ).scalar_one_or_none()
    return isinstance(ddl, str) and "AUTOINCREMENT" in ddl.upper()


def _rebuild_credentials(autoincrement: bool) -> None:
    bind = op.get_bind()
    bind.execute(sa.text("DROP TABLE IF EXISTS _alembic_tmp_agent_anthropic_credentials"))
    with op.batch_alter_table(
        "agent_anthropic_credentials", recreate="always", table_kwargs={"sqlite_autoincrement": autoincrement}
    ):
        pass


def _reserve_credential_ids() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    queries = ["SELECT max(credential_id) FROM agent_sessions"]
    if "api_calls" in tables:
        queries.append(
            "SELECT max(CAST(substr(provider, 7) AS INTEGER)) FROM api_calls "
            "WHERE provider GLOB 'agent-[0-9]*' AND substr(provider, 7) NOT GLOB '*[^0-9]*'"
        )
    if "system_setting" in tables:
        queries.append(
            "SELECT max(CAST(value AS INTEGER)) FROM system_setting "
            "WHERE key = 'agent_default_credential_id' AND value != '' AND value NOT GLOB '*[^0-9]*'"
        )
    highest = max(bind.execute(sa.text(query)).scalar_one() or 0 for query in queries)
    name = "agent_anthropic_credentials"
    params = {"name": name, "highest": highest}
    bind.execute(sa.text("UPDATE sqlite_sequence SET seq = max(seq, :highest) WHERE name = :name"), params)
    bind.execute(
        sa.text(
            "INSERT INTO sqlite_sequence(name, seq) SELECT :name, :highest "
            "WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = :name)"
        ),
        params,
    )


def upgrade() -> None:
    existing = {col["name"] for col in sa.inspect(op.get_bind()).get_columns("agent_sessions")}
    if "credential_id" not in existing:
        op.add_column("agent_sessions", sa.Column("credential_id", sa.Integer(), nullable=True))
    if "model" not in existing:
        op.add_column("agent_sessions", sa.Column("model", sa.String(length=128), nullable=True))
    if "reasoning_effort" not in existing:
        op.add_column("agent_sessions", sa.Column("reasoning_effort", sa.String(length=32), nullable=True))

    if op.get_bind().dialect.name == "sqlite":
        if not _credentials_has_autoincrement():
            _rebuild_credentials(True)
        _reserve_credential_ids()


def downgrade() -> None:
    """Drop session config columns while keeping SQLite credential AUTOINCREMENT reservation."""
    existing = {col["name"] for col in sa.inspect(op.get_bind()).get_columns("agent_sessions")}
    if "reasoning_effort" in existing:
        op.drop_column("agent_sessions", "reasoning_effort")
    if "model" in existing:
        op.drop_column("agent_sessions", "model")
    if "credential_id" in existing:
        op.drop_column("agent_sessions", "credential_id")
