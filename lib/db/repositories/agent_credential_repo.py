"""Agent Anthropic credential repository."""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import delete, select, update

from lib.agent.credential_tiers import Tier
from lib.db.base import DEFAULT_USER_ID
from lib.db.models.agent_credential import AgentAnthropicCredential
from lib.db.repositories.base import BaseRepository


class AgentCredentialRepository(BaseRepository):
    """Credential CRUD + mutually exclusive active switching.

    NOTE: the caller commits at the appropriate boundary. This class only flushes, never commits.
    """

    async def create(
        self,
        *,
        preset_id: str,
        display_name: str,
        base_url: str,
        api_key: str,
        model: str | None = None,
        haiku_model: str | None = None,
        sonnet_model: str | None = None,
        opus_model: str | None = None,
        subagent_model: str | None = None,
        multiplier: float = 1.0,
        tier_bindings: Mapping[Tier, str] | None = None,
        user_id: str = DEFAULT_USER_ID,
    ) -> AgentAnthropicCredential:
        cred = AgentAnthropicCredential(
            user_id=user_id,
            preset_id=preset_id,
            display_name=display_name,
            base_url=base_url,
            api_key=api_key,
            model=model,
            haiku_model=haiku_model,
            sonnet_model=sonnet_model,
            opus_model=opus_model,
            subagent_model=subagent_model,
            multiplier=multiplier,
            tier_bindings=dict(tier_bindings) if tier_bindings else None,
            is_active=False,
        )
        self.session.add(cred)
        await self.session.flush()
        return cred

    async def get(self, cred_id: int) -> AgentAnthropicCredential | None:
        stmt = select(AgentAnthropicCredential).where(AgentAnthropicCredential.id == cred_id)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_for_user(self, user_id: str = DEFAULT_USER_ID) -> list[AgentAnthropicCredential]:
        stmt = (
            select(AgentAnthropicCredential)
            .where(AgentAnthropicCredential.user_id == user_id)
            .order_by(AgentAnthropicCredential.id)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars())

    async def get_active(self, user_id: str = DEFAULT_USER_ID) -> AgentAnthropicCredential | None:
        stmt = select(AgentAnthropicCredential).where(
            AgentAnthropicCredential.user_id == user_id,
            AgentAnthropicCredential.is_active.is_(True),
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def update(self, cred_id: int, **kwargs) -> AgentAnthropicCredential | None:
        cred = await self.get(cred_id)
        if cred is None:
            return None
        for k, v in kwargs.items():
            setattr(cred, k, v)
        await self.session.flush()
        return cred

    async def merge_tier_bindings(
        self, cred_id: int, changes: Mapping[Tier, str | None]
    ) -> AgentAnthropicCredential | None:
        """Merge entry bindings per tier: tiers with value ``None`` are unbound, others stay unchanged. Returns ``None`` if the credential does not exist."""
        cred = await self.get(cred_id)
        if cred is None:
            return None
        merged = dict(cred.tier_bindings or {})
        for tier, ref in changes.items():
            if ref is None:
                merged.pop(tier, None)
            else:
                merged[tier] = ref
        # JSON columns do not track in-place changes, so replace with a new dict; store NULL when all are unbound, the same shape as "no binding".
        cred.tier_bindings = merged or None
        await self.session.flush()
        return cred

    async def set_active(self, cred_id: int, user_id: str = DEFAULT_USER_ID) -> None:
        """Mutually exclusive active switch: set all of the user's rows to False first, then the target to True.

        Raises:
            ValueError: cred_id does not exist or does not belong to the user


        Raises:
        """
        cred = await self.get(cred_id)
        if cred is None or cred.user_id != user_id:
            raise ValueError(f"credential id={cred_id} not found")
        # SQLite's partial unique index may be violated by intermediate state within the same transaction, so clear all first, then set
        await self.session.execute(
            update(AgentAnthropicCredential)
            .where(
                AgentAnthropicCredential.user_id == user_id,
                AgentAnthropicCredential.is_active.is_(True),
            )
            .values(is_active=False)
        )
        await self.session.flush()
        cred.is_active = True
        await self.session.flush()

    async def delete(self, cred_id: int) -> bool:
        """Delete a non-active credential.

        Returns:
            True: deleted; False: credential does not exist.

        Raises:
            ValueError: attempted to delete the currently active credential.


        Returns:

        Raises:
        """
        cred = await self.get(cred_id)
        if cred is None:
            return False
        if cred.is_active:
            raise ValueError("cannot delete active credential; activate another first")
        await self.session.execute(delete(AgentAnthropicCredential).where(AgentAnthropicCredential.id == cred_id))
        await self.session.flush()
        return True
