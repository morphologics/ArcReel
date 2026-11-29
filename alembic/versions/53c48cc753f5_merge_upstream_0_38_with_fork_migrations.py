"""merge v0.38.0's migration head with the fork's migrations

The fork's three migrations (50a4847b9836 client error reports, c7e2a91d4b38 client on api_calls, e5b9c3d71a42
generation request snapshot and sync indexes) branch from b5d1e8f3a627, as upstream's own chain does. They keep their
ids so a database already at e5b9c3d71a42 upgrades by applying upstream's revisions from b5d1e8f3a627 to
2d4a9f6c8b31 and then this merge. No schema change here.

Revision ID: 53c48cc753f5
Revises: 2d4a9f6c8b31, e5b9c3d71a42
"""

from collections.abc import Sequence

revision: str = "53c48cc753f5"
down_revision: str | Sequence[str] | None = ("2d4a9f6c8b31", "e5b9c3d71a42")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
