"""Model tiers of an Agent credential: the model name each tier actually calls, and the catalog entry it maps to (docs/adr/0102).

The tiers are the main model plus Claude Code's four model routes: the three capability levels ``haiku`` / ``sonnet`` /
``opus`` and subagents. Environment variable assembly, the pricing basis snapshot at session connect, and the tier
pricing status on the settings page share the "model name the tier actually calls" defined here, so all three get the
same names for the same credential.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from arcreel_catalog_core import normalize_model_name
from lib.catalog import query as catalog

if TYPE_CHECKING:
    from lib.db.models.agent_credential import AgentAnthropicCredential

Tier = Literal["model", "haiku", "sonnet", "opus", "subagent"]

#: Fixed order of tiers: main model first. When a model name appears in several tiers, the first tier with a binding is used.
TIERS: tuple[Tier, ...] = ("model", "haiku", "sonnet", "opus", "subagent")

#: Anthropic official preset: empty tiers are resolved by the CLI itself, not filled with the main model on the user's behalf.
OFFICIAL_PRESET_ID = "anthropic-official"

_CREDENTIAL_FIELDS: Mapping[Tier, str] = {
    "model": "model",
    "haiku": "haiku_model",
    "sonnet": "sonnet_model",
    "opus": "opus_model",
    "subagent": "subagent_model",
}

#: Legacy keys of the tiers in system settings: used as fallback when a tier on the credential is empty (the configuration method before credentials).
TIER_SETTING_KEYS: Mapping[Tier, str] = {
    "model": "anthropic_model",
    "haiku": "anthropic_default_haiku_model",
    "sonnet": "anthropic_default_sonnet_model",
    "opus": "anthropic_default_opus_model",
    "subagent": "claude_code_subagent_model",
}


def tier_models(credential: AgentAnthropicCredential, settings: Mapping[str, str]) -> dict[Tier, str]:
    """The model name each tier actually calls; an empty string means it is left to the CLI.

    Tiers left empty on the credential first take the legacy value from system settings. When the credential is not
    the Anthropic official preset, the four route tiers that are still empty are filled with the main model name, so the
    CLI doesn't fall back to the default Claude model name.
    """
    names: dict[Tier, str] = {
        tier: (getattr(credential, field) or settings.get(TIER_SETTING_KEYS[tier], "").strip())
        for tier, field in _CREDENTIAL_FIELDS.items()
    }
    main_model = names["model"]
    if main_model and credential.preset_id != OFFICIAL_PRESET_ID:
        for tier in TIERS[1:]:
            if not names[tier]:
                names[tier] = main_model
    return names


@dataclass(frozen=True)
class AgentPricing:
    """Pricing basis of an Agent session: the Agent credential whose environment variables were injected at session connect, with its multiplier and tier entry bindings at the time (docs/adr/0102).

    Taken from the same credential row together with the environment variables at session connect; all turns of that
    connection are priced by it: changing the credential's multiplier or tier bindings during a session doesn't affect
    sessions already started, only sessions started or resumed afterwards are priced with the new values. The defaults
    correspond to having no effective credential, with environment variables falling back to system settings.
    """

    credential_id: int | None = None
    multiplier: float = 1.0
    #: Tiers with a binding, in :data:`TIERS` order: (model name the tier actually calls, entry binding "model vendor/official model name").
    tier_bindings: tuple[tuple[str, str], ...] = ()

    def entry_binding_for(self, model: str) -> str | None:
        """Entry binding of the tier the API model name ``model`` belongs to; model name comparison ignores case and namespace. When the same
        model name is in several tiers the first tier with a binding is used; ``None`` when there is none, and the model name maps to an entry by name.
        """
        target = normalize_model_name(model)
        return next((ref for name, ref in self.tier_bindings if normalize_model_name(name) == target), None)


def agent_pricing(credential: AgentAnthropicCredential, settings: Mapping[str, str]) -> AgentPricing:
    """Snapshot of the credential's current pricing basis; tier model name rules are the same as :func:`tier_models`."""
    bindings = credential.tier_bindings or {}
    names = tier_models(credential, settings)
    return AgentPricing(
        credential_id=credential.id,
        multiplier=credential.multiplier,
        tier_bindings=tuple((names[tier], ref) for tier in TIERS if (ref := bindings.get(tier)) and names[tier]),
    )


@dataclass(frozen=True)
class TierStatus:
    """Pricing status of one tier, looked up against the current catalog, not stored.

    ``model_name`` being ``None`` means the tier is empty and the CLI decides which model to call; then only the two
    binding fields are meaningful. ``manually_bound`` means the tier's entry binding points to an entry in the catalog
    and the mapping comes from the binding; when the bound entry is no longer in the catalog it falls back to mapping by
    model name and this is false. ``binding_stale`` means the tier stores a binding but the bound entry is no longer in
    the catalog (the official data delisted it): the mapping has fallen back to model name but the binding is still
    stored, so the UI still offers "unbind". ``priced`` means the mapped entry has a price table the current code recognizes.
    """

    tier: Tier
    model_name: str | None
    entry_display_name: str | None
    manually_bound: bool
    binding_stale: bool
    priced: bool


def tier_statuses(credential: AgentAnthropicCredential, settings: Mapping[str, str]) -> list[TierStatus]:
    """Pricing status of all of the credential's tiers, in :data:`TIERS` order."""
    bindings = credential.tier_bindings or {}
    statuses: list[TierStatus] = []
    for tier, name in tier_models(credential, settings).items():
        ref = bindings.get(tier)
        bound = catalog.find_bound_entry(ref, "text") if ref else None
        stale = bool(ref) and bound is None
        if not name:
            # When the tier is empty the binding doesn't take effect but is still stored: report it truthfully so the user can clear it.
            statuses.append(
                TierStatus(tier, None, None, manually_bound=bound is not None, binding_stale=stale, priced=False)
            )
            continue
        entry = bound or catalog.find_entry(name, media_type="text")
        statuses.append(
            TierStatus(
                tier,
                name,
                entry.display_name if entry is not None else None,
                manually_bound=bound is not None,
                binding_stale=stale,
                priced=entry is not None and entry.price is not None and entry.price.is_priceable,
            )
        )
    return statuses
