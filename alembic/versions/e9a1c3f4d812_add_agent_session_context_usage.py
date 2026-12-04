"""Agent session metadata: context window usage snapshot column

Revision ID: e9a1c3f4d812
Revises: d8e4f1a2b905
Create Date: 2026-12-01 18:05:00.000000

Adds the nullable text column ``context_usage_json`` to ``agent_sessions``: one atomic JSON snapshot of the session's
last observed context window usage (source, model, used / limit tokens and share). Existing sessions default to
``NULL``; it is cleared when the model / credential is switched, the session is reset or a branch session is created.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e9a1c3f4d812"
down_revision: str | Sequence[str] | None = "d8e4f1a2b905"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agent_sessions", sa.Column("context_usage_json", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_sessions", "context_usage_json")
