"""Async repository for agent sessions."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import delete as sa_delete
from sqlalchemy import select, update

from lib.db.base import DEFAULT_USER_ID, dt_to_iso, utc_now
from lib.db.models.session import AgentSession
from lib.db.repositories.base import BaseRepository, rowcount


def _row_to_dict(row: AgentSession) -> dict[str, Any]:
    return {
        "id": row.id,
        "sdk_session_id": row.sdk_session_id,
        "project_name": row.project_name,
        "title": row.title or "",
        "status": row.status,
        "superseded_by": row.superseded_by,
        "fork_parent_session_id": row.fork_parent_session_id,
        "fork_anchor_uuid": row.fork_anchor_uuid,
        "credential_id": row.credential_id,
        "model": row.model,
        "reasoning_effort": row.reasoning_effort,
        "context_usage_json": row.context_usage_json,
        "created_at": dt_to_iso(row.created_at),
        "updated_at": dt_to_iso(row.updated_at),
    }


class SessionRepository(BaseRepository):
    async def create(
        self,
        project_name: str,
        sdk_session_id: str,
        title: str = "",
        user_id: str = DEFAULT_USER_ID,
        *,
        fork_parent_session_id: str | None = None,
        fork_anchor_uuid: str | None = None,
        credential_id: int | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        row = AgentSession(
            id=uuid.uuid4().hex,
            sdk_session_id=sdk_session_id,
            project_name=project_name,
            title=title,
            status="idle",
            fork_parent_session_id=fork_parent_session_id,
            fork_anchor_uuid=fork_anchor_uuid,
            credential_id=credential_id,
            model=model,
            reasoning_effort=reasoning_effort,
            created_at=now,
            updated_at=now,
            user_id=user_id,
        )
        self.session.add(row)
        await self.session.commit()
        await self.session.refresh(row)
        return _row_to_dict(row)

    async def get(self, session_id: str) -> dict[str, Any] | None:
        stmt = select(AgentSession).where(AgentSession.sdk_session_id == session_id)
        stmt = self._scope_query(stmt, AgentSession)
        result = await self.session.execute(stmt)
        row = result.scalar_one_or_none()
        return _row_to_dict(row) if row else None

    async def list(
        self,
        *,
        project_name: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        # Sessions superseded by a fork are not listed; the whole row is kept and can still be fetched by sdk_session_id.
        stmt = select(AgentSession).where(AgentSession.superseded_by.is_(None))
        if project_name:
            stmt = stmt.where(AgentSession.project_name == project_name)
        if status:
            stmt = stmt.where(AgentSession.status == status)
        stmt = stmt.order_by(AgentSession.updated_at.desc())
        stmt = stmt.limit(max(1, limit)).offset(max(0, offset))
        stmt = self._scope_query(stmt, AgentSession)

        result = await self.session.execute(stmt)
        return [_row_to_dict(row) for row in result.scalars().all()]

    async def update_status(self, session_id: str, status: str) -> bool:
        now = utc_now()
        result = await self.session.execute(
            update(AgentSession).where(AgentSession.sdk_session_id == session_id).values(status=status, updated_at=now)
        )
        await self.session.commit()
        return rowcount(result) > 0

    async def update_config(
        self,
        session_id: str,
        *,
        credential_id: int | None,
        model: str | None,
        reasoning_effort: str | None,
        only_if_uninitialized: bool = False,
        clear_context_usage: bool = False,
        commit: bool = True,
    ) -> bool:
        """Persist the session's credential, main-conversation model and reasoning effort.

        ``only_if_uninitialized=True`` writes once, only while all three columns are ``NULL`` (first-resume initialisation of old sessions),
        and leaves ``updated_at`` alone so the history order is not disturbed. ``clear_context_usage=True`` atomically clears the old
        context snapshot on a model or credential switch, so an old numerator is not paired with a new window.
        """
        stmt = update(AgentSession).where(AgentSession.sdk_session_id == session_id)
        values: dict[str, Any] = {
            "credential_id": credential_id,
            "model": model,
            "reasoning_effort": reasoning_effort,
        }
        if clear_context_usage:
            values["context_usage_json"] = None
        if only_if_uninitialized:
            values["updated_at"] = AgentSession.updated_at
            stmt = stmt.where(
                AgentSession.credential_id.is_(None),
                AgentSession.model.is_(None),
                AgentSession.reasoning_effort.is_(None),
            )
        else:
            values["updated_at"] = utc_now()
        result = await self.session.execute(stmt.values(**values))
        if commit:
            await self.session.commit()
        return rowcount(result) > 0

    async def update_context_usage(self, session_id: str, context_usage_json: str | None) -> bool:
        """Atomically write or clear the session's context-window snapshot JSON (``updated_at`` is not refreshed, keeping the session list order)."""
        result = await self.session.execute(
            update(AgentSession)
            .where(AgentSession.sdk_session_id == session_id)
            .values(context_usage_json=context_usage_json, updated_at=AgentSession.updated_at)
        )
        await self.session.commit()
        return rowcount(result) > 0

    async def mark_superseded(self, session_id: str, superseded_by: str) -> bool:
        """Mark a session as superseded; if a pointer already exists it is not overwritten, and False is returned so the caller handles it as a fork conflict."""
        now = utc_now()
        result = await self.session.execute(
            update(AgentSession)
            .where(AgentSession.sdk_session_id == session_id, AgentSession.superseded_by.is_(None))
            .values(superseded_by=superseded_by, updated_at=now)
        )
        await self.session.commit()
        return rowcount(result) > 0

    async def clear_superseded(self, session_id: str, superseded_by: str) -> bool:
        """Withdraw the superseded pointer pointing to ``superseded_by``; leave it if it already points to another session."""
        now = utc_now()
        result = await self.session.execute(
            update(AgentSession)
            .where(AgentSession.sdk_session_id == session_id, AgentSession.superseded_by == superseded_by)
            .values(superseded_by=None, updated_at=now)
        )
        await self.session.commit()
        return rowcount(result) > 0

    async def delete(self, session_id: str) -> bool:
        # Supersede pointers to the deleted session are re-pointed to its own successor: if a middle link is deleted, the
        # predecessor keeps pointing to the still-living end; if the tail is deleted, the successor is empty and the predecessor
        # returns to the session list. Otherwise the predecessor would carry a pointer to a nonexistent session and stay out of the list forever.
        successor = await self.session.scalar(
            select(AgentSession.superseded_by).where(AgentSession.sdk_session_id == session_id)
        )
        await self.session.execute(
            update(AgentSession)
            .where(AgentSession.superseded_by == session_id)
            .values(superseded_by=successor, updated_at=utc_now())
        )
        result = await self.session.execute(sa_delete(AgentSession).where(AgentSession.sdk_session_id == session_id))
        await self.session.commit()
        return rowcount(result) > 0

    async def interrupt_running(self) -> int:
        now = utc_now()
        result = await self.session.execute(
            update(AgentSession).where(AgentSession.status == "running").values(status="interrupted", updated_at=now)
        )
        await self.session.commit()
        return rowcount(result)
