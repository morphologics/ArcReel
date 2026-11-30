"""LoadedConfig — product of the async loading stage of the built-in backend construction seam, and the sole input of the sync construction stage.

Carries three things: (1) the credential overlay (api_key / access_key / secret_key / base_url etc. resolved from
db_config, key names are column names, per ADR 0037 "registry key name = column name = constructor parameter name =
config key"); (2) provider registry meta (sources of default_base_url / api_model_name); (3) the shared rate_limiter.

Construction closures only read this envelope to build the backend, never querying the DB or awaiting -- this divide is
the structural guarantee that "construction can be unit-tested directly without a DB" (hand-craft a LoadedConfig +
model_id and assert on the resulting constructor arguments).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lib.config.registry import ProviderMeta


@dataclass(frozen=True)
class LoadedConfig:
    """The sole input envelope of built-in build closures."""

    credentials: dict[str, str | None]
    provider_meta: ProviderMeta | None
    # The simple family's _build_simple doesn't consume rate_limiter (consistent with the pre-migration _fill_simple_provider_kwargs: rate limiting is
    # built into each simple backend's own httpx client); the envelope reserves this slot for build closures of special families migrated later (e.g. gemini media).
    rate_limiter: Any | None
    credential_id: int | None = None
