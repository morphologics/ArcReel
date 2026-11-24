"""Subtitle style baseline: the subtitle style of the JianYing draft; subtitles burned into the final cut are converted from it.

White text, bold, black outline and shadow; portrait: font size 12, line width 82% of the canvas width, vertical
position −0.75; landscape: font size 8, line width 60%, vertical position −0.8. The edit view preview converts the
subtitle appearance from the same set of values (frontend/src/components/canvas/edit/preview-tracks.ts
``subtitleLayout``); change both together.

字幕样式基线：剪映草稿的字幕样式，成片烧入的字幕按它换算。

白字、粗体、黑色描边与阴影；竖屏字号 12、行宽占画布宽度 82%、纵向位置 −0.75，横屏字号 8、行宽 60%、
纵向位置 −0.8。剪辑视图预览按同一组数值换算字幕外观（frontend/src/components/canvas/edit/preview-tracks.ts
``subtitleLayout``），改动时一并修改。
"""

from __future__ import annotations

from dataclasses import dataclass

JIANYING_FONT_PX_PER_SIZE = 5
"""剪映字号 1 在短边 1080 的画布上约合 5 像素字身。"""


@dataclass(frozen=True, slots=True)
class SubtitleStyleBaseline:
    """``size`` is the JianYing font size; ``max_line_width`` is the line width as a fraction of the canvas width;
    ``transform_y`` is JianYing's vertical position, in units of half the canvas height, −1 = bottom edge, 0 = centred.

    ``size`` 是剪映字号；``max_line_width`` 是行宽占画布宽度的比例；``transform_y`` 是剪映的纵向位置，
    以半个画布高为单位，−1 为底边、0 为居中。"""

    size: float
    max_line_width: float
    transform_y: float


_PORTRAIT = SubtitleStyleBaseline(size=12.0, max_line_width=0.82, transform_y=-0.75)
_LANDSCAPE = SubtitleStyleBaseline(size=8.0, max_line_width=0.6, transform_y=-0.8)
_PORTRAIT_RATIO = 9 / 16
_LANDSCAPE_RATIO = 16 / 9


def subtitle_style_baseline(width: int, height: int) -> SubtitleStyleBaseline:
    """Subtitle style baseline for the canvas.

    YouReel (owner 2026-11-24, eight supported ratios): blended by the canvas's width / height between the portrait
    style (9:16 and taller: exactly the portrait values) and the landscape style (16:9 and wider: exactly the landscape
    values), so 9:16 and 16:9 are unchanged and a square or 4:5 frame gets a style in between (1:1: size ≈ 10.6, line
    width ≈ 74 %). It used to be two styles, and a square canvas took the landscape one.

    按画布取字幕样式基线。YouReel（2026-11-24，八种支持比例）：按画布宽 / 高在竖屏样式（9:16 及更高：恰为竖屏值）
    与横屏样式（16:9 及更宽：恰为横屏值）之间插值，9:16 与 16:9 不变，方形或 4:5 取中间值。原先只有两档，方形取横屏样式。
    """
    if width <= 0 or height <= 0:
        return _LANDSCAPE
    t = min(1.0, max(0.0, (width / height - _PORTRAIT_RATIO) / (_LANDSCAPE_RATIO - _PORTRAIT_RATIO)))

    def mix(a: float, b: float) -> float:
        return a + (b - a) * t

    return SubtitleStyleBaseline(
        size=mix(_PORTRAIT.size, _LANDSCAPE.size),
        max_line_width=mix(_PORTRAIT.max_line_width, _LANDSCAPE.max_line_width),
        transform_y=mix(_PORTRAIT.transform_y, _LANDSCAPE.transform_y),
    )


__all__ = ["JIANYING_FONT_PX_PER_SIZE", "SubtitleStyleBaseline", "subtitle_style_baseline"]
