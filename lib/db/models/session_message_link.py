"""User message identity mapping ORM model — event log entry ↔ SDK transcript entry."""

from __future__ import annotations

from sqlalchemy import PrimaryKeyConstraint, String
from sqlalchemy.orm import Mapped, mapped_column

from lib.db.base import Base, TimestampMixin, UserOwnedMixin


class AgentSessionUserMessageLink(TimestampMixin, UserOwnedMixin, Base):
    """Mapping of ArcReel-synthesised user message ids ↔ SDK transcript entry uuids.

    The event log (agent_session_event_log) and the transcript mirror (agent_session_entries) are two independent id
    systems; the same user message has an identity on each side. This table fixes the correspondence so branch sessions
    can locate the truncation point in the transcript from an event log entry.

    The mapping is written when the SDK replays a copy of the user message; missing means not locatable: reading sessions
    without mapping rows works as usual.
    """

    __tablename__ = "agent_session_user_message_links"

    session_id: Mapped[str] = mapped_column(String, nullable=False)
    user_entry_uuid: Mapped[str] = mapped_column(String, nullable=False)
    # agent_session_entries.uuid: the entry identity of this user message in the SDK transcript.
    sdk_entry_uuid: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (PrimaryKeyConstraint("session_id", "user_entry_uuid"),)
