"""Agent session ORM model."""

from __future__ import annotations

from sqlalchemy import Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from lib.db.base import Base, TimestampMixin, UserOwnedMixin


class AgentSession(TimestampMixin, UserOwnedMixin, Base):
    __tablename__ = "agent_sessions"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    sdk_session_id: Mapped[str] = mapped_column(String, unique=True)
    project_name: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, server_default="")
    status: Mapped[str] = mapped_column(String, server_default="idle")
    # Branch session pointer: non-null means this session has been superseded by a rewrite fork (see docs/adr/0058).
    # The pointer is the marker and does not use status: status carries the lifecycle, and idle eviction and startup
    # interrupt both run on it.
    superseded_by: Mapped[str | None] = mapped_column(String, nullable=True)
    # Fork lineage: which message of which session this session was forked from; written at row creation and never changed.
    # fork_anchor_uuid is in the transcript domain: the anchor message itself is not copied with the prefix and stays only
    # in the original session, while the same historical message has the same transcript uuid in all branches, so cross-branch alignment comes for free.
    fork_parent_session_id: Mapped[str | None] = mapped_column(String, nullable=True)
    fork_anchor_uuid: Mapped[str | None] = mapped_column(String, nullable=True)
    credential_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reasoning_effort: Mapped[str | None] = mapped_column(String(32), nullable=True)
    context_usage_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("idx_agent_sessions_project", "project_name", "updated_at"),
        Index("idx_agent_sessions_status", "status"),
    )
