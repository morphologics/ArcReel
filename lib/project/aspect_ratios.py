"""The aspect ratios a project may use (YouReel, owner 2026-11-24).

A project's ``aspect_ratio`` is one of these whole-number ratios. 21:9 stands for the cinema "scope" shapes (≈ 2.39:1):
decimal ratios are not stored, because ratio parsers elsewhere disagree about them. The front end mirrors this list in
``frontend/src/data/aspect-ratios.ts``; keep the two in step.


"""

from __future__ import annotations

# Order (owner 2026-11-25): 16:9, 9:16, 1:1, then each landscape shape next to its portrait one, 21:9 last
SUPPORTED_ASPECT_RATIOS: tuple[str, ...] = ("16:9", "9:16", "1:1", "4:3", "3:4", "2:3", "4:5", "21:9")


def is_supported_aspect_ratio(value: object) -> bool:
    """Whether ``value`` is exactly one of :data:`SUPPORTED_ASPECT_RATIOS`."""
    return isinstance(value, str) and value in SUPPORTED_ASPECT_RATIOS
