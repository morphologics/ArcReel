"""Pricing provider calls by the model catalog: the entry point shared by settlement and pre-submit estimates.

The price table is that of the entry the provider model maps to; the multiplier is the product of the provider
multiplier (a user preference, read by the caller via :func:`lib.billing.multipliers.get_provider_multiplier`) and the
provider model multiplier; then :func:`lib.billing.metering.price_requests` computes it (docs/adr/0100).

- Built-in providers: entries from the provider model reference list; the provider model multiplier ships with the catalog data.
- Custom providers: provider models map to entries by entry binding or by name (docs/adr/0105), the provider model
  multiplier is filled in by the user; when no entry matches it is recorded as unpriced (docs/adr/0106).
- Agent sessions: model names map to entries by the entry binding of the Agent credential tier or by name; the
  multiplier has only one level, the Agent credential multiplier (docs/adr/0102).
"""

from __future__ import annotations

from collections.abc import Sequence

from lib.billing.metering import Cost, Usage, price_requests
from lib.catalog import query as catalog


def is_builtin_provider(provider: str) -> bool:
    """Built-in providers in the registry; the rest (custom providers, Agent credentials) don't look up entries via the list."""
    # Import the registry inside the function: the registry imports this module via dashscope_shared→usage_repo, a module-level import would be circular.
    from lib.config.registry import PROVIDER_REGISTRY

    return provider in PROVIDER_REGISTRY


def price_builtin_call(
    *,
    provider: str,
    model: str,
    media_type: str,
    requests: Sequence[Usage],
    provider_multiplier: float,
    estimate: bool = False,
) -> Cost:
    """Reference cost of one built-in provider call.

    ``requests`` is the usage of each provider request in this call, each placed in its context tier, priced separately
    and summed; for the meaning of ``estimate`` see :func:`lib.billing.metering.price_usage`.
    """
    target = catalog.provider_model_price(provider, model, media_type)
    multiplier = provider_multiplier * (target.multiplier if target is not None else 1.0)
    return price_requests(
        target.price if target is not None else None,
        requests,
        multiplier=multiplier,
        entry_found=target is not None and target.entry_found,
        estimate=estimate,
    )


def price_custom_call(
    *,
    model: str,
    media_type: str,
    entry_binding: str | None,
    requests: Sequence[Usage],
    provider_multiplier: float,
    model_multiplier: float,
    estimate: bool = False,
) -> Cost:
    """Reference cost of one custom provider call.

    ``model`` is the API model name, ``entry_binding`` is the entry binding on the model row ("model vendor/official model
    name"), ``media_type`` is this call's media type; for the entry mapping rules see :func:`lib.catalog.query.find_entry`.
    When the product of the two multiplier levels is 0 it is recorded as 0 directly. Other parameters as in :func:`price_builtin_call`.
    """
    entry = catalog.find_entry(model, media_type=media_type, binding=catalog.binding_key(entry_binding, media_type))
    return price_requests(
        entry.price if entry is not None else None,
        requests,
        multiplier=provider_multiplier * model_multiplier,
        entry_found=entry is not None,
        estimate=estimate,
    )


def price_agent_call(
    *,
    model: str,
    entry_binding: str | None,
    requests: Sequence[Usage],
    multiplier: float,
) -> Cost:
    """Reference cost of one model for one turn in an Agent session (docs/adr/0102).

    ``model`` is the API model name, ``entry_binding`` is the entry binding of the tier this model is in on the Agent
    credential; for entry mapping rules see :func:`lib.catalog.query.find_entry`; ``multiplier`` is the Agent credential
    multiplier, the only level, and when it is 0 the cost is recorded as 0 directly. ``requests`` is the usage of each
    request in this turn, each placed in its context tier, priced separately and summed.
    """
    entry = catalog.find_entry(model, media_type="text", binding=catalog.binding_key(entry_binding, "text"))
    return price_requests(
        entry.price if entry is not None else None,
        requests,
        multiplier=multiplier,
        entry_found=entry is not None,
    )
