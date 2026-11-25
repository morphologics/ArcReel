"""The aspect ratios a project may use (YouReel, owner 2026-11-24).

A project's ``aspect_ratio`` is one of these whole-number ratios. 21:9 stands for the cinema "scope" shapes (≈ 2.39:1):
decimal ratios are not stored, because ratio parsers elsewhere disagree about them. The front end mirrors this list in
``frontend/src/data/aspect-ratios.ts``; keep the two in step.

项目可用的画面比例（YouReel，2026-11-24 所有者决定）。

项目的 ``aspect_ratio`` 取下列整数比之一。21:9 代表影院「宽银幕」画幅（≈ 2.39:1）：不存小数比例，
因为别处的比例解析对小数处理不一致。前端在 ``frontend/src/data/aspect-ratios.ts`` 有同一份清单，两边保持一致。
"""

from __future__ import annotations

# Order (owner 2026-11-25): 16:9, 9:16, 1:1, then each landscape shape next to its portrait one, 21:9 last
SUPPORTED_ASPECT_RATIOS: tuple[str, ...] = ("16:9", "9:16", "1:1", "4:3", "3:4", "2:3", "4:5", "21:9")


def is_supported_aspect_ratio(value: object) -> bool:
    """Whether ``value`` is exactly one of :data:`SUPPORTED_ASPECT_RATIOS`.

    ``value`` 是否恰为 :data:`SUPPORTED_ASPECT_RATIOS` 之一。"""
    return isinstance(value, str) and value in SUPPORTED_ASPECT_RATIOS
