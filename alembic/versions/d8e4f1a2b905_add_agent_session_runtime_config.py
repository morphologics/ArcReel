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


def upgrade() -> None:
    op.add_column("agent_sessions", sa.Column("credential_id", sa.Integer(), nullable=True))
    op.add_column("agent_sessions", sa.Column("model", sa.String(length=128), nullable=True))
    op.add_column("agent_sessions", sa.Column("reasoning_effort", sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_sessions", "reasoning_effort")
    op.drop_column("agent_sessions", "model")
    op.drop_column("agent_sessions", "credential_id")
