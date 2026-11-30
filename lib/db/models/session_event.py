"""Session event log ORM model — the only read source for the UI timeline."""

from __future__ import annotations

from sqlalchemy import JSON, BigInteger, Index, PrimaryKeyConstraint, String, text
from sqlalchemy.orm import Mapped, mapped_column

from lib.db.base import Base, TimestampMixin, UserOwnedMixin


class AgentSessionEventLogEntry(TimestampMixin, UserOwnedMixin, Base):
    """Session event log entry — seq increases monotonically per session, append-only.

    Coexisting with the SDK transcript mirror table (agent_session_entries) is an intentional double write: this table is
    the UI read model, entries are finalised at the write point; the transcript is agent memory.
    """

    __tablename__ = "agent_session_event_log"

    session_id: Mapped[str] = mapped_column(String, nullable=False)
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    entry_type: Mapped[str] = mapped_column(String, nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    # Request-side idempotency key for accepting user messages; a retry with the same key returns the existing entry without duplicating.
    client_key: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        PrimaryKeyConstraint("session_id", "seq"),
        Index(
            "uq_agent_event_log_client_key",
            "session_id",
            "client_key",
            unique=True,
            postgresql_where=text("client_key IS NOT NULL"),
            sqlite_where=text("client_key IS NOT NULL"),
        ),
        # Lookup index for the cross-session idempotency fallback query (find_new_session_by_client_key):
        # the unique index starts with session_id and cannot serve lookups by client_key alone.
        Index(
            "ix_agent_event_log_client_key",
            "client_key",
            postgresql_where=text("client_key IS NOT NULL"),
            sqlite_where=text("client_key IS NOT NULL"),
        ),
    )
