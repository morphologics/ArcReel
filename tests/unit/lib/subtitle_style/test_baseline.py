"""Subtitle style baseline across the supported ratios (YouReel, owner 2026-11-24).

字幕样式基线在各支持比例下的取值（YouReel，2026-11-24）。"""

import pytest

from lib.subtitle_style.baseline import SubtitleStyleBaseline, subtitle_style_baseline


def test_portrait_and_landscape_are_unchanged() -> None:
    assert subtitle_style_baseline(1080, 1920) == SubtitleStyleBaseline(size=12.0, max_line_width=0.82, transform_y=-0.75)
    assert subtitle_style_baseline(1920, 1080) == SubtitleStyleBaseline(size=8.0, max_line_width=0.6, transform_y=-0.8)


def test_wider_than_16_9_takes_the_landscape_style() -> None:
    assert subtitle_style_baseline(2520, 1080) == subtitle_style_baseline(1920, 1080)


@pytest.mark.parametrize(("w", "h"), [(1080, 1080), (1080, 1350), (1080, 1620), (1440, 1080), (1080, 1440)])
def test_square_and_near_square_sit_between_the_two(w: int, h: int) -> None:
    style = subtitle_style_baseline(w, h)
    assert 8.0 < style.size < 12.0
    assert 0.6 < style.max_line_width < 0.82
    assert -0.8 < style.transform_y < -0.75


def test_square_is_about_a_third_of_the_way_to_landscape() -> None:
    style = subtitle_style_baseline(1080, 1080)
    assert style.size == pytest.approx(10.56, abs=0.01)
    assert style.max_line_width == pytest.approx(0.741, abs=0.001)
