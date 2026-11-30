"""Grid layout calculator for grid-image-to-video feature."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from arcreel_market_core.aspect_size import parse_aspect_ratio
from lib.project.aspect_ratios import SUPPORTED_ASPECT_RATIOS

if TYPE_CHECKING:
    from collections.abc import Sequence

# Base resolution for grid rendering (width reference for 16:9)
_BASE_WIDTH = 1920


@dataclass(frozen=True)
class GridLayout:
    """Describes the layout of a grid composed of multiple scene images."""

    grid_size: str
    rows: int
    cols: int
    grid_aspect_ratio: str
    cell_count: int
    placeholder_count: int

    def pixel_dimensions(self) -> tuple[int, int]:
        """Return (width, height) in pixels based on grid_aspect_ratio."""
        w_str, h_str = self.grid_aspect_ratio.split(":")
        w_ratio = int(w_str)
        h_ratio = int(h_str)
        # Scale so that the larger dimension matches the base reference
        if w_ratio >= h_ratio:
            width = _BASE_WIDTH
            height = round(_BASE_WIDTH * h_ratio / w_ratio)
        else:
            height = _BASE_WIDTH
            width = round(_BASE_WIDTH * w_ratio / h_ratio)
        return width, height


# Tier actually sent by grid rendering when no resolution tier is configured (same source as ``execute_grid_task``)
GRID_FALLBACK_RESOLUTION = "2K"

# Image resolution tier required by large grids (4×4 / 5×5): per-cell resolution shrinks with the cell count, and
# below this tier a single cell no longer supports downstream video quality, so the grid is capped at 3×3 by tier.
_LARGE_GRID_RESOLUTION = "4K"

# Size ladder: all are N×N square splits, so the cell aspect ratio always equals the whole-image ratio, and the
# center-crop after splitting is nearly a no-op. The order is the selection order, (cell_count, grid_size, side).
_GRID_LADDER: tuple[tuple[int, str, int], ...] = (
    (4, "grid_4", 2),
    (9, "grid_9", 3),
    (16, "grid_16", 4),
    (25, "grid_25", 5),
)

# The whole-image ratio is the canonical orientation of the project's video aspect ratio; the cell ratio matches it
_ORIENTATION_ASPECT: dict[str, str] = {"horizontal": "16:9", "vertical": "9:16"}

# Whole-image ratio at write time of legacy grid_6 (once the only non-square size), indexed by (rows, cols)
_LEGACY_NON_SQUARE_ASPECT: dict[tuple[int, int], str] = {(3, 2): "4:3", (2, 3): "3:4"}

# The supported ratios by their reduced (width, height), e.g. (7, 3) → "21:9"
# The supported ratios by their reduced (width, height), e.g. (7, 3) → "21:9" / 支持比例按约简后的（宽, 高）索引
_SUPPORTED_BY_REDUCED: dict[tuple[int, int], str] = {parse_aspect_ratio(r): r for r in SUPPORTED_ASPECT_RATIOS}

_GATED_MAX_CELL_COUNT = 9
_MAX_CELL_COUNT = 25


def large_grid_allowed(image_resolution: str | None) -> bool:
    """Whether 4×4 / 5×5 are available: only when the grid's effective image resolution tier is 4K.

    ``None`` means the SDK resolution parameter is not passed at call time (see ``docs/adr/0019``) and is treated
    as the fallback tier.
    """
    return (image_resolution or GRID_FALLBACK_RESOLUTION).strip().upper() == _LARGE_GRID_RESOLUTION


def max_cell_count(*, allow_large_grid: bool) -> int:
    """Maximum cell count of a single grid; callers chunk groups that exceed it."""
    return _MAX_CELL_COUNT if allow_large_grid else _GATED_MAX_CELL_COUNT


def video_aspect_ratio_of(project: dict[str, Any]) -> str:
    """The project's video aspect ratio; the grid canvas and the cell ratio frozen on the record share this value.

    aspect_ratio in project.json may be explicitly written as null (the Pydantic model is str | None), and
    dict.get(key, default) does not fall back to the default for an existing key whose value is None, so it must be
    checked explicitly -- otherwise None flows all the way into canvas geometry, the prompt and the frozen value on
    the record.
    """
    raw = project.get("aspect_ratio")
    return raw if raw is not None else _ORIENTATION_ASPECT["vertical"]


def _orientation_of(aspect_ratio: str) -> str:
    """Determine orientation by comparing width and height numerically.

    YouReel: parsed by the shared ``parse_aspect_ratio`` so a value it can't read (a decimal, an old per-type dict,
    junk) falls back to 9:16 like everywhere else instead of raising (owner 2026-11-24).

    按宽高数值比较判定横竖。YouReel：用共用的 ``parse_aspect_ratio`` 解析，读不了的值（小数、旧的按类型
    字典、乱码）与别处一样回退 9:16，不再抛错。"""
    w_ratio, h_ratio = parse_aspect_ratio(aspect_ratio)
    return "horizontal" if w_ratio > h_ratio else "vertical"


def _square_grid_aspect(aspect_ratio: str) -> str:
    """The whole-image ratio of a square (N×N) grid: the project's own ratio when it is a supported one, so every cell
    has exactly that ratio and the split crops nothing (YouReel, owner 2026-11-24: 1:1 used to keep ~56 % of each cell,
    4:5 ~70 %); any other value keeps the old canonical orientation (16:9 / 9:16), so older grids are unchanged.

    方形（N×N）宫格的整图比例：项目比例在支持清单内时直接取之，单格恰为该比例，切格不再裁切（YouReel，
    2026-11-24：原先 1:1 每格只保留约 56%，4:5 约 70%）；其他值沿用原规范朝向（16:9 / 9:16），存量宫格不变。"""
    # spelling
    # the parser reduces to lowest terms ("21:9" → (7, 3)), so match on the reduced form and return the list's own
    # spelling / 解析器约到最简（"21:9" → (7, 3)），按约简形式比对，返回清单里的写法
    supported = _SUPPORTED_BY_REDUCED.get(parse_aspect_ratio(aspect_ratio))
    if supported is not None:
        return supported
    return _ORIENTATION_ASPECT[_orientation_of(aspect_ratio)]


def grid_aspect_ratio_for(rows: int, cols: int, aspect_ratio: str) -> str:
    """Get the whole-image ratio from the record's own rows/cols, for regenerating legacy records.

    For square sizes (rows == cols) the result is the video aspect ratio itself, consistent with
    :func:`calculate_grid_layout`. Non-square can only come from legacy grid_6 records; use the ratio at their write
    time: regeneration reuses the prompt frozen in the record, so the ratio sent must match the canvas that prompt
    describes; a geometrically consistent ratio derived from the cell ratio (3×2 → 32:27) both contradicts the
    prompt and is not in any image backend's size table, so it would silently fall back to a near-square image.
    Unregistered non-square geometry falls back to the video aspect ratio -- also a ratio every backend knows.
    """
    video_aspect = _square_grid_aspect(aspect_ratio)
    if rows == cols:
        return video_aspect
    return _LEGACY_NON_SQUARE_ASPECT.get((rows, cols), video_aspect)


def calculate_grid_layout(num_scenes: int, aspect_ratio: str, *, allow_large_grid: bool = False) -> GridLayout | None:
    """Calculate the appropriate grid layout for the given number of scenes.

    Args:
        num_scenes: Number of scenes to display in the grid.
        aspect_ratio: Aspect ratio string (e.g. "16:9", "9:16", "4:3").
        allow_large_grid: 是否放行 4×4 / 5×5 档（由调用方按生效分辨率档经
            :func:`large_grid_allowed` 判定）。默认关闭，未显式传入的调用方封顶 3×3。

    Returns:
        GridLayout if num_scenes >= 1, otherwise None.
    """
    if num_scenes < 1:
        return None

    cap = max_cell_count(allow_large_grid=allow_large_grid)
    effective = min(num_scenes, cap)
    cell_count, grid_size, side = next(cfg for cfg in _GRID_LADDER if effective <= cfg[0])

    rows = cols = side
    grid_aspect_ratio = _square_grid_aspect(aspect_ratio)
    placeholder_count = cell_count - effective

    return GridLayout(
        grid_size=grid_size,
        rows=rows,
        cols=cols,
        grid_aspect_ratio=grid_aspect_ratio,
        cell_count=cell_count,
        placeholder_count=placeholder_count,
    )


def plan_grid_chunks[T](
    group: Sequence[T],
    aspect_ratio: str,
    *,
    allow_large_grid: bool = False,
) -> list[tuple[list[T], GridLayout]]:
    """Split a scene group into chunks by the per-grid cell limit, returning each chunk and its layout.

    The single implementation of "group → chunk by :func:`max_cell_count` → layout": enqueueing, preview and cost
    estimation consume the same output, so grid counts and sizes don't drift apart. The first chunk picks its size
    from the whole group; a last chunk that doesn't fill a size drops to a smaller size and is padded with
    placeholder cells; chunks don't overlap, their union equals the whole group, and order follows the original
    group (the first/last frame chain is self-consistent within a chunk, not chained across chunks).

    Returns an empty list for an empty group.
    """
    layout = calculate_grid_layout(len(group), aspect_ratio, allow_large_grid=allow_large_grid)
    if layout is None:
        return []
    plans: list[tuple[list[T], GridLayout]] = []
    for i in range(0, len(group), layout.cell_count):
        chunk = list(group[i : i + layout.cell_count])
        chunk_layout = calculate_grid_layout(len(chunk), aspect_ratio, allow_large_grid=allow_large_grid)
        if chunk_layout is None:  # pragma: no cover — chunk 恒非空，不可达
            continue
        plans.append((chunk, chunk_layout))
    return plans
