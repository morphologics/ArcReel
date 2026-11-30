"""Bundled subtitle font: Source Han Sans CN Bold (the region-subset OTF of Source Han Sans 2.005).

The font file is distributed as is, not subset by us, and lives under ``fonts/``; for the licence (SIL Open Font
License 1.1) see ``fonts/LICENSE.txt``. When burning subtitles into the final cut, :data:`SUBTITLE_FONT_FILE` is
handed to libass via ``fontsdir``; JianYing drafts use JianYing's built-in equivalent ``SourceHanSansCN_Bold``.
:func:`missing_glyphs` pre-checks, via the font's cmap, which characters in the subtitle text the font does not cover.
"""

from __future__ import annotations

import bisect
import functools
import struct
import unicodedata
from pathlib import Path

SUBTITLE_FONT_DIR = Path(__file__).resolve().parent / "fonts"
SUBTITLE_FONT_FILE = SUBTITLE_FONT_DIR / "SourceHanSansCN-Bold.otf"
SUBTITLE_FONT_FAMILY = "Source Han Sans CN"
"""字体的家族名；ASS 样式按它选字，粗细由样式的粗体开关选到 Bold。"""

_UNICODE_FULL_REPERTOIRE = ((3, 10), (0, 4), (0, 6))
"""cmap 里按 Unicode 全字库编码的子表（平台 ID, 编码 ID），按优先顺序；它们都用 format 12。"""


class SubtitleFontError(RuntimeError):
    """The bundled font is missing or not in the expected OpenType form."""


def _table_offsets(data: bytes) -> dict[bytes, int]:
    (num_tables,) = struct.unpack_from(">H", data, 4)
    offsets: dict[bytes, int] = {}
    for index in range(num_tables):
        tag, _checksum, offset, _length = struct.unpack_from(">4sIII", data, 12 + 16 * index)
        offsets[tag] = offset
    return offsets


def _table(data: bytes, tag: bytes) -> int:
    offset = _table_offsets(data).get(tag)
    if offset is None:
        raise SubtitleFontError(f"Subtitle font has no {tag.decode()} table")
    return offset


def _cmap_groups(data: bytes) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Read the code point ranges of the cmap format 12 subtable: two sorted tuples of range starts and range ends."""
    cmap_offset = _table(data, b"cmap")
    (num_subtables,) = struct.unpack_from(">H", data, cmap_offset + 2)
    subtables: dict[tuple[int, int], int] = {}
    for index in range(num_subtables):
        platform, encoding, offset = struct.unpack_from(">HHI", data, cmap_offset + 4 + 8 * index)
        subtables[(platform, encoding)] = cmap_offset + offset
    subtable = next((subtables[key] for key in _UNICODE_FULL_REPERTOIRE if key in subtables), None)
    if subtable is None or struct.unpack_from(">H", data, subtable)[0] != 12:
        raise SubtitleFontError("Subtitle font has no format 12 Unicode cmap subtable")
    (num_groups,) = struct.unpack_from(">I", data, subtable + 12)
    starts: list[int] = []
    ends: list[int] = []
    for index in range(num_groups):
        start, end, start_glyph = struct.unpack_from(">III", data, subtable + 16 + 12 * index)
        if start_glyph == 0:
            # Code points mapped to glyph 0 (.notdef) count as missing; the range starts from the next code point.
            start += 1
        if start <= end:
            starts.append(start)
            ends.append(end)
    return tuple(starts), tuple(ends)


@functools.cache
def _font_data() -> bytes:
    try:
        return SUBTITLE_FONT_FILE.read_bytes()
    except OSError as exc:
        raise SubtitleFontError(f"Bundled subtitle font is unreadable: {exc}") from exc


@functools.cache
def _coverage() -> tuple[tuple[int, ...], tuple[int, ...]]:
    return _cmap_groups(_font_data())


@functools.cache
def cell_height_per_em() -> float:
    """Ratio of the font's line box height (sum of OS/2 winAscent and winDescent) to the em size.

    libass interprets the ASS font size by line box height; final-cut subtitles use this to convert em pixels into an ASS font size.
    """
    data = _font_data()
    (units_per_em,) = struct.unpack_from(">H", data, _table(data, b"head") + 18)
    win_ascent, win_descent = struct.unpack_from(">HH", data, _table(data, b"OS/2") + 74)
    return (win_ascent + win_descent) / units_per_em


def _covered(codepoint: int) -> bool:
    starts, ends = _coverage()
    index = bisect.bisect_right(starts, codepoint) - 1
    return index >= 0 and codepoint <= ends[index]


def _needs_glyph(character: str) -> bool:
    """Whitespace, control and format characters draw no glyph and do not count as missing."""
    return not character.isspace() and not unicodedata.category(character).startswith("C")


def missing_glyphs(text: str) -> str:
    """Characters in ``text`` (NFC-normalised first) that the subtitle font does not cover, deduplicated and joined in order of first appearance."""
    missing = dict.fromkeys(
        character
        for character in unicodedata.normalize("NFC", text)
        if _needs_glyph(character) and not _covered(ord(character))
    )
    return "".join(missing)


__all__ = [
    "SUBTITLE_FONT_DIR",
    "SUBTITLE_FONT_FAMILY",
    "SUBTITLE_FONT_FILE",
    "SubtitleFontError",
    "cell_height_per_em",
    "missing_glyphs",
]
