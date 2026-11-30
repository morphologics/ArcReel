"""Unified size calculation: "aspect ratio first, clarity second".

The output aspect ratio of media generation has a single source, the project's `aspect_ratio`, which always takes priority. Resolution
(a preset tier or a custom value) only decides the clarity scale and **does not decide the ratio**. This module consolidates that principle into
two pure functions plus a table of tier short edges, for reuse by every backend that works in pixel sizes:

- :func:`aspect_size`: given a ratio and a short-edge target, compute an exact `(width, height)` that follows the ratio and is
  divisible by `round_to`. Valid sizes are integer multiples of `(aw·round_to, ah·round_to)`, so the ratio
  has zero deviation and width and height are naturally divisible (gpt-image-2 requires both to be divisible by 16, which this satisfies).
- :func:`resolution_to_short_edge`: normalize a resolution (`None` / tier word / custom `width*height`
  value / plain number) to a "short-edge pixel count"; a custom value has its own ratio stripped (take `min`).

The tier short-edge table is shared across backends (see `IMAGE_TIER_SHORT_EDGE` / `VIDEO_TIER_SHORT_EDGE`),
and each backend then clamps with `max_long_edge` / `max_total_pixels` per its own pixel constraints.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Sequence

logger = logging.getLogger(__name__)

DEFAULT_SHORT_EDGE = 720

# Tier → short-edge pixels, shared across backends. Each backend clamps by its own constraints
# (max_long_edge / max_total_pixels). Image: 512px / 1K / 2K / 4K; DashScope wan's 1K/2K/4K reuse
# this table.
IMAGE_TIER_SHORT_EDGE: dict[str, int] = {"512px": 512, "1K": 1024, "2K": 1440, "4K": 2160}
VIDEO_TIER_SHORT_EDGE: dict[str, int] = {"480p": 480, "720p": 720, "1080p": 1080, "4K": 2160}

# Default ratio: sources are controlled (projects are mostly fixed portrait short dramas); fall back to portrait 9:16 when unparseable, least surprise.
_DEFAULT_ASPECT: tuple[int, int] = (9, 16)

_WH_RE = re.compile(r"^\s*(\d+)\s*[xX×*]\s*(\d+)\s*$")
_RATIO_SEP_RE = re.compile(r"[:：]")


def parse_aspect_ratio(aspect_ratio: str) -> tuple[int, int]:
    """Parse `"9:16"` into the reduced coprime `(9, 16)`; an invalid value falls back to `(9, 16)` with a warning."""
    try:
        parts = _RATIO_SEP_RE.split(aspect_ratio.strip())
        if len(parts) != 2:
            raise ValueError(aspect_ratio)
        aw, ah = int(parts[0]), int(parts[1])
        if aw <= 0 or ah <= 0:
            raise ValueError(aspect_ratio)
    except (AttributeError, ValueError, IndexError):
        logger.warning("Could not parse aspect_ratio=%r, falling back to the default %d:%d", aspect_ratio, *_DEFAULT_ASPECT)
        return _DEFAULT_ASPECT
    g = math.gcd(aw, ah)
    return aw // g, ah // g


def aspect_size(
    aspect_ratio: str,
    short_edge: int,
    *,
    round_to: int = 16,
    max_long_edge: int | None = None,
    max_total_pixels: int | None = None,
    max_ratio: float | None = None,
) -> tuple[int, int]:
    """Compute the exact `(width, height)` that follows the ratio and is divisible by `round_to`, from a ratio and a short-edge target.

        Valid size = `(aw·round_to·t, ah·round_to·t)` (`aw:ah` is the reduced ratio, `t` a positive integer)
        → zero ratio deviation, and both sides divisible by `round_to`. `t` is chosen so the short edge is closest to `short_edge`,
        then clamped by `max_long_edge` / `max_total_pixels` (the stricter wins), with a floor of `t≥1`. Even if the
        smallest valid size exceeds the constraints, it is not reduced to 0; the smallest valid size is left for upstream/the API to judge.

        - `max_long_edge`: upper bound on long-edge pixels (e.g. 4K=3840 for gpt-image-2; 2048 per side for qwen-edit).
        - `max_total_pixels`: upper bound on the total pixel budget (e.g. DashScope standard 2048², 4K 4096²).
        - `max_ratio`: the most extreme ratio the backend supports (gpt-image-2=3 means 1:3~3:1, DashScope=8 means
          1:8~8:1); exceeding it only warns and does not raise, leaving the judgment to the API.
    """
    aw, ah = parse_aspect_ratio(aspect_ratio)

    if max_ratio is not None:
        ratio = max(aw / ah, ah / aw)
        if ratio > max_ratio + 1e-9:
            logger.warning(
                "aspect_ratio=%s ratio %.2f exceeds the backend maximum %.2f; the API may reject or crop it",
                aspect_ratio,
                ratio,
                max_ratio,
            )

    short_comp = min(aw, ah)
    long_comp = max(aw, ah)
    short_unit = round_to * short_comp

    t = max(1, round(short_edge / short_unit))

    # Clamp by the long-edge pixel limit. If the limit cannot even fit the smallest valid size (t=1),
    # still take t=1 (the smallest valid size), not 0: better to slightly exceed the limit and let the
    # API judge than to produce an invalid size of 0.
    if max_long_edge is not None:
        max_t_long = max_long_edge // (round_to * long_comp)
        t = min(t, max(1, max_t_long))

    # Clamp by the total pixel budget: total pixels = aw·ah·round_to²·t² ≤ max_total_pixels (again with a t≥1 floor)
    if max_total_pixels is not None:
        denom = aw * ah * round_to * round_to
        max_t_pixels = math.isqrt(max_total_pixels // denom) if denom > 0 else 0
        t = min(t, max(1, max_t_pixels))

    t = max(1, t)
    return aw * round_to * t, ah * round_to * t


def resolution_to_short_edge(
    resolution: str | None,
    *,
    tier_map: dict[str, int],
    default_short: int = DEFAULT_SHORT_EDGE,
) -> int:
    """Normalize a resolution to "short-edge pixels".

        - `None` / empty string → `default_short`
        - tier word (case-insensitive, e.g. `"2K"` / `"720p"`) → look up `tier_map`
        - custom `"width*height"` → take `min(width, height)`, **stripping its own ratio** (the ratio is decided only by aspect_ratio)
        - plain number → use directly as the short edge
        - cannot be parsed → `default_short` + warning
    """
    if resolution is None:
        return default_short
    s = resolution.strip()
    if not s:
        return default_short

    norm = {k.lower(): v for k, v in tier_map.items()}
    if s.lower() in norm:
        return norm[s.lower()]

    m = _WH_RE.match(s)
    if m:
        return min(int(m.group(1)), int(m.group(2)))

    if s.isdigit():
        return int(s)

    logger.warning("Could not parse resolution=%r, falling back to the default short side %d", resolution, default_short)
    return default_short


def short_edge_to_resolution(short_edge: int, *, tier_map: dict[str, int]) -> str:
    """Express a short-edge pixel count as display text: if it exactly matches a tier, report the tier word, otherwise report the pixels themselves.

        The display-side inverse of :func:`resolution_to_short_edge`. Tiers are discrete, so an arbitrary short edge need not land on a tier
        (the 848 a workflow author tuned is neither 720p nor 1080p), and this text appears where the question is "what do I get if I pick no tier".
        Describing 848 as the nearest 720p would make users think picking that tier gives the same picture, when the short edge would actually
        change from 848 to 720. So the tier word is used only on exact equality; otherwise the actual short edge is reported, so the user at least sees the real number.
    """
    for tier, edge in tier_map.items():
        if edge == short_edge:
            return tier
    return f"{short_edge}px"


def closest_size(width: int, height: int, sizes: Sequence[tuple[int, int]]) -> tuple[int, int]:
    """The allowed size nearest to ``width`` × ``height``: the closest aspect ratio first, then the closest area.

    For models that accept only a fixed list of sizes (Runware 400 ``unsupportedDimensions`` otherwise). Ratios
    within 2% of the best one count as equal, so a slightly different shape at the right size beats an exact
    shape at a far smaller or larger one. An empty list returns the size unchanged.
    """
    if not sizes:
        return width, height
    target_ratio = math.log(width / height)
    target_area = math.log(width * height)

    def ratio_gap(size: tuple[int, int]) -> float:
        return abs(math.log(size[0] / size[1]) - target_ratio)

    best = min(ratio_gap(size) for size in sizes)
    shaped = [size for size in sizes if ratio_gap(size) <= best + 0.02]
    return min(shaped, key=lambda size: abs(math.log(size[0] * size[1]) - target_area))

