"""Resolving the T2I slot's image resolution tier, and the grid size gating built on it.

The 4×4 / 5×5 sizes are only allowed when the image resolution tier is 4K (see
``lib.script.grid.layout.large_grid_allowed``). The check must share one resolution with actual enqueueing and
cost estimation, otherwise the frontend preview, the estimate and the number of grids actually generated drift
apart, so all three paths get the tier through this module; the same resolution is also the pricing tier
source for both kinds of storyboard images (grid / plain) in cost estimation.
"""

from __future__ import annotations

import logging

from lib.catalog import query as catalog
from lib.config.resolver import ConfigResolver, project_resolution
from lib.script.grid.layout import GRID_FALLBACK_RESOLUTION, large_grid_allowed
from lib.video_runtime.image_resolution import ImageRuntime

logger = logging.getLogger(__name__)


async def resolve_image_resolution(r: ConfigResolver, project: dict) -> str | None:
    """The effective image resolution tier of the project's T2I slot; ``None`` means not configured (callers apply
    their own fallback tier).

    Resolves using the T2I slot identity: ``execute_grid_task`` uses the I2I slot when there are reference images,
    and if the two slots resolve to different models, gating and actual rendering may get different tiers -- the
    gate must fix the tier at enqueue time, when reference image collection has not happened yet, so it takes the
    T2I slot, which represents the main grid path among the orthogonal capability slots. This uses the registry
    identity ``model_id`` rather than the constructed backend identity, to avoid constructing a backend for a
    single gating check; the execution side gets the tier by backend identity, and the two may land on different
    tiers for providers whose model identities diverge.

    Resolution failure (no image provider configured, etc.) is treated as not configured: gating errs on the
    restrictive side, so no tier means large grids are not allowed. This degradation makes a project configured
    for 4K silently fall back to 3×3, so a warning is logged to aid troubleshooting.
    """
    try:
        resolved, default_resolution = await ImageRuntime(r).read_identity(project, "t2i")
        return project_resolution(project, resolved.provider_id, resolved.model_id) or default_resolution
    except Exception as exc:
        logger.warning("cannot get the T2I image resolution option; grid gating treats it as unconfigured, pricing uses the minimum option: %s", exc)
        return None


def grid_image_size(image_resolution: str | None, provider_id: str, model_id: str) -> str | None:
    """The resolution tier sent for grid images, shared by execution and estimation: the configured tier if set,
    otherwise ``GRID_FALLBACK_RESOLUTION``.

    If the model catalog declares tiers for this model but not the fallback tier, pass nothing (``None``, see
    ``docs/adr/0019``) and let the upstream use its default tier: the call channel sends the tier as-is
    (``docs/adr/0104``); sending a fallback tier outside the catalog would be rejected upstream, and the estimate
    could not find a unit price either.
    """
    if image_resolution:
        return image_resolution
    model = catalog.get_model(provider_id, model_id, media_type="image")
    if model is not None and model.resolutions and GRID_FALLBACK_RESOLUTION not in model.resolutions:
        return None
    return GRID_FALLBACK_RESOLUTION


async def resolve_large_grid_allowed(project: dict) -> bool:
    """Gating entry point that opens its own session, for HTTP routes and grid submission planning.

    Callers that already hold a :class:`ConfigResolver` session (cost estimation) use
    :func:`resolve_image_resolution` + ``large_grid_allowed`` instead, without opening an extra session.
    """
    from lib.db import async_session_factory

    resolver = ConfigResolver(async_session_factory)
    async with resolver.session() as r:
        return large_grid_allowed(await resolve_image_resolution(r, project))


__all__ = ["grid_image_size", "resolve_image_resolution", "resolve_large_grid_allowed"]
