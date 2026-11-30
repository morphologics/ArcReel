"""Lightweight metric counting "reading units" per source language.

`count_reading_units` is a semantic-level "reading unit" counter tailored to the source language, matching the user's
mental model of "N characters per episode" (as opposed to character-level, language-agnostic offset metrics).

Input conventions:
- callers should pass NFC-normalized text. NFD/combining-accent forms of Vietnamese etc. make the `\\w` word boundary
  split combining marks into tokens, so words like ``Hôm`` (``H + o + ̂ + m``) are counted as multiple tokens.
  Callers just do ``unicodedata.normalize("NFC", text)`` at the file-read boundary. lib itself doesn't normalize, to
  keep pure string processing + offsets in the same coordinate system as the input text.

Design constraints:
- this module depends on no lib/ internal module, so agent skill scripts can import it cleanly after sys.path
  injection.
- stable interface: adding a language only adds a branch, without breaking callers.
"""

from __future__ import annotations

import re

# zh: CJK Unified Ideographs (basic block + Extension A) + CJK Compatibility Ideographs + CJK Symbols and Punctuation +
# fullwidth forms + SIP plane CJK Ext B-H (rare / classical / rare name and place characters, U+20000-U+323AF)
_ZH_UNIT_PATTERN = re.compile("[㐀-鿿豈-﫿　-〿＀-￯𠀀-𲎯]")

# Word-counted languages such as en / vi / ru (Latin, Cyrillic scripts) use the unicode word boundary
_LATIN_WORD_PATTERN = re.compile(r"\b\w+\b", re.UNICODE)


def _pattern_for(language: str | None) -> re.Pattern[str]:
    code = (language or "").strip().lower()
    if code in ("en", "vi", "ru"):
        return _LATIN_WORD_PATTERN
    return _ZH_UNIT_PATTERN


def count_reading_units(text: str, language: str | None) -> int:
    """Count "reading units" per source language.

    zh: Han characters + CJK punctuation / fullwidth symbols
    en / vi / ru: unicode word-boundary word count (numbers count as words; contractions like "don't" are split by the
        word-boundary rule into ``don`` + ``t``. Counting contractions as a single token needs a different regex.)
    unknown / None / empty language: handled via the zh path (backward compatible with old projects lacking
        source_language)
    """
    if not text:
        return 0
    return len(_pattern_for(language).findall(text))


def reading_unit_noun(language: str | None) -> str:
    """该语言『阅读单位』的中文量词：词（按词计的 en / vi / ru 等）/ 字（zh 及未知语言按字计）。

    量词名直接由 ``_pattern_for`` 的分类派生，与 ``count_reading_units`` 天然同源——
    新增按词计的语言只在 ``_pattern_for`` 加分支，本函数自动跟随，避免各调用点各写一套
    「词 / 字」映射而与实际计数口径漂移（prompt 里「N 词 / 秒」「N 字一集」等描述据此取名）。
    """
    return "词" if _pattern_for(language) is _LATIN_WORD_PATTERN else "字"


def find_reading_unit_offset(text: str, target_units: int, language: str | None) -> int:
    """返回第 ``target_units`` 个阅读单位末尾的字符偏移（含尾）。

    与 ``count_reading_units`` 共用度量口径。按原文顺序累计扫描，避免全局比例换算
    在 ASCII/数字分布不均（en/vi/ru 或 zh 混排）时把目标单位映射到错误位置。

    - ``target_units <= 0`` 或 ``text`` 为空 → 返回 0
    - text 中阅读单位数 < target_units → 返回 ``len(text)``
    """
    if target_units <= 0 or not text:
        return 0
    for count, match in enumerate(_pattern_for(language).finditer(text), start=1):
        if count >= target_units:
            return match.end()
    return len(text)
