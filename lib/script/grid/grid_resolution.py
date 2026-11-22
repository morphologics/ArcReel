"""Resolving the T2I slot's image resolution tier, and the grid size gating built on it.

The 4×4 / 5×5 sizes are only allowed when the image resolution tier is 4K (see
``lib.script.grid.layout.large_grid_allowed``). The check must share one resolution with actual enqueueing and
cost estimation, otherwise the frontend preview, the estimate and the number of grids actually generated drift
apart, so all three paths get the tier through this module; the same resolution is also the pricing tier
source for both kinds of storyboard images (grid / plain) in cost estimation.

T2I 槽图像分辨率解析，及其上的宫格档位门控。

4×4 / 5×5 档只在图像分辨率档为 4K 时放行（见 ``lib.script.grid.layout.large_grid_allowed``）。
判定必须与实际入队、费用估算共用同一份解析，否则前端预览、估价与真正生成的宫格张数会漂移，
故三条路径都经本模块取档；同一次解析还是费用估算里两路分镜图（宫格 / 普通）的计价档来源。
"""

from __future__ import annotations

import logging

from lib.catalog import query as catalog
from lib.config.resolver import ConfigResolver
from lib.script.grid.layout import GRID_FALLBACK_RESOLUTION, large_grid_allowed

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

    项目 T2I 槽生效的图像分辨率档；``None`` 表示未配置（由调用方按各自保底档处理）。

    以 T2I 槽解析身份：``execute_grid_task`` 在有参考图时走 I2I 槽，两槽解析到不同型号时门控与
    实际渲染可能取到不同档位——门控须在入队时就定档，那时还没有参考图收集结果，取正交能力槽中
    代表宫格主路径的 T2I。这里取 registry 身份 ``model_id`` 而非构造后的 backend 身份，避免为
    一次门控判定构造 backend；执行侧按 backend 身份取档，两者在型号身份分叉的供应商上可能落到
    不同档位。

    解析失败（未配置图像供应商等）按未配置处理：门控是收紧方向，取不到档位即不放行大宫格。
    这条降级会让已配置 4K 的项目静默退回 3×3，故留一条 warning 便于排查。
    """
    try:
        resolved = await r.resolve_image_backend(project, None, generation_type="t2i")
        return await r.resolve_resolution(project, resolved.provider_id, resolved.model_id or "")
    except Exception as exc:
        logger.warning(
            "cannot get the T2I image resolution option; grid gating treats it as unconfigured, pricing uses the minimum "
            "option: %s",
            exc,
        )
        return None


def grid_image_size(image_resolution: str | None, provider_id: str, model_id: str) -> str | None:
    """The resolution tier sent for grid images, shared by execution and estimation: the configured tier if set,
    otherwise ``GRID_FALLBACK_RESOLUTION``.

    If the model catalog declares tiers for this model but not the fallback tier, pass nothing (``None``, see
    ``docs/adr/0019``) and let the upstream use its default tier: the call channel sends the tier as-is
    (``docs/adr/0104``); sending a fallback tier outside the catalog would be rejected upstream, and the estimate
    could not find a unit price either.

    宫格图下发的分辨率档，执行与估价共用：已配置取配置，未配置取 ``GRID_FALLBACK_RESOLUTION``。

    模型目录给该型号声明了档位、却不含保底档时不传（``None``，见 ``docs/adr/0019``），由上游取默认档：
    调用通道原样下发档位（``docs/adr/0104``），发出目录外的保底档会被上游拒绝、估价也查不到单价。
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

    自开 session 的门控入口，供 HTTP 路由与宫格提交规划使用。

    已持有 :class:`ConfigResolver` session 的调用方（费用估算）改用
    :func:`resolve_image_resolution` + ``large_grid_allowed``，不额外开 session。
    """
    from lib.db import async_session_factory

    resolver = ConfigResolver(async_session_factory)
    async with resolver.session() as r:
        return large_grid_allowed(await resolve_image_resolution(r, project))


__all__ = ["grid_image_size", "resolve_image_resolution", "resolve_large_grid_allowed"]
