"""normalize agent credential base_url

Revision ID: c9fcbd98e62c
Revises: 9f3c7a52d1b4
Create Date: 2026-09-08 01:40:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c9fcbd98e62c"
down_revision: str | Sequence[str] | None = "9f3c7a52d1b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MESSAGES_PATH = "/v1/messages"


def _normalize(raw: str) -> str:
    """A frozen copy of the same rule as ``lib.config.url_utils.normalize_anthropic_base_url``.

    Strip leading and trailing whitespace, strip a trailing slash, and when the end is exactly
    ``/v1/messages`` remove that segment and strip the trailing slash once more.
    Values containing query / fragment / userinfo get only these three steps; they are rejected by input
    validation during connection testing.
    """
    stripped = raw.strip().rstrip("/")
    if stripped.endswith(_MESSAGES_PATH):
        stripped = stripped[: -len(_MESSAGES_PATH)].rstrip("/")
    return stripped


def upgrade() -> None:
    """Normalize the base_url of existing Agent credentials to the form "stored value is the called value".

    At run time base_url is written as is into ``ANTHROPIC_BASE_URL`` and the Claude CLI always appends
    ``/v1/messages``; older versions did not normalize before storing, so rows with a ``/v1/messages``
    suffix or a trailing slash made connection testing and the runtime diverge.
    Only rows whose value changes after normalization are updated.
    """
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, base_url FROM agent_anthropic_credentials")).fetchall()
    for row in rows:
        raw = row.base_url or ""
        normalized = _normalize(raw)
        if normalized == raw:
            continue
        bind.execute(
            sa.text("UPDATE agent_anthropic_credentials SET base_url = :base_url WHERE id = :id"),
            {"base_url": normalized, "id": row.id},
        )


def downgrade() -> None:
    """Normalization is an idempotent, pure data cleanup, and older versions also accept the normalized value, so no rollback is needed."""
