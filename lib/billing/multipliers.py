"""Provider multiplier: a price factor the user sets for a provider, applied to the reference cost of all that provider's calls (docs/adr/0100).

The provider multiplier is a user preference; all providers (built-in and custom) can set it, and it is not shipped by
the official sync. When unset the default is 1; the subscription-billed ``ark-agent-plan`` and custom providers using
the ComfyUI protocol default to 0. The value is stored in the ``provider_config`` table under this provider's
:data:`PROVIDER_MULTIPLIER_KEY` key.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from lib.backends.providers import PROVIDER_ARK_AGENT_PLAN
from lib.config.repository import ProviderConfigRepository

PROVIDER_MULTIPLIER_KEY: Final = "price_multiplier"

_DEFAULT_MULTIPLIERS: Final[Mapping[str, float]] = MappingProxyType({PROVIDER_ARK_AGENT_PLAN: 0.0})


def default_provider_multiplier(provider_id: str, *, discovery_format: str | None = None) -> float:
    """The value used when a provider has no multiplier set.

    ``discovery_format`` is the custom provider's model discovery protocol: ComfyUI-protocol providers run on the user's own
    machine and their names mostly don't map to model entries, so the default multiplier is 0 and calls are recorded as 0
    rather than unpriced; users who price by rented compute can change it to non-zero.
    """
    if discovery_format is not None:
        from lib.custom_provider.discovery_formats import is_comfyui_protocol

        if is_comfyui_protocol(discovery_format):
            return 0.0
    return _DEFAULT_MULTIPLIERS.get(provider_id, 1.0)


async def get_default_provider_multiplier(session: AsyncSession, provider_id: str) -> float:
    """The provider's default multiplier; for custom providers it depends on their model discovery protocol, see :func:`default_provider_multiplier`."""
    from lib.custom_provider import is_custom_provider, parse_provider_id

    discovery_format: str | None = None
    if is_custom_provider(provider_id):
        from lib.db.repositories.custom_provider_repo import CustomProviderRepository

        try:
            provider = await CustomProviderRepository(session).get_provider(parse_provider_id(provider_id))
        except ValueError:
            provider = None
        discovery_format = provider.discovery_format if provider is not None else None
    return default_provider_multiplier(provider_id, discovery_format=discovery_format)


def parse_multiplier(raw: str) -> float | None:
    """Parse a stored or submitted multiplier text into a non-negative finite number; returns ``None`` if invalid."""
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


async def get_provider_multiplier(session: AsyncSession, provider_id: str) -> float:
    """The provider's currently effective multiplier: the value the user set, otherwise the default."""
    raw = (await ProviderConfigRepository(session).get_all(provider_id)).get(PROVIDER_MULTIPLIER_KEY)
    parsed = parse_multiplier(raw) if raw is not None else None
    return parsed if parsed is not None else await get_default_provider_multiplier(session, provider_id)


async def set_provider_multiplier(session: AsyncSession, provider_id: str, value: float | None) -> None:
    """Set the provider multiplier; ``None`` means restore the default. The caller validates the value and commits the transaction."""
    repo = ProviderConfigRepository(session)
    if value is None:
        await repo.delete(provider_id, PROVIDER_MULTIPLIER_KEY)
    else:
        await repo.set(provider_id, PROVIDER_MULTIPLIER_KEY, repr(float(value)))
