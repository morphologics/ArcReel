"""语速估算单一真相源。

把「一段口播文本朗读需多少秒」收敛到一处，供时长建议、分集体量折算与说话量对场景
时长的上界校验共用，避免各处各自维护一套语速常量而漂移。字幕定时不读语速。

语速以「阅读单位 / 秒」表示，阅读单位的语言裁剪口径复用 ``lib.infra.text_metrics``
（zh 计汉字 / CJK 标点，en / vi / ru 计词）——因此单位换算天然随语言切换，不必为
中英文各写一套字符规则。语速值可调、按 ``source_language`` 覆盖、缺省回退默认；
新增语言只在 ``SPEECH_RATE_UPS_BY_LANGUAGE`` 登记，调用点不写死任何数值。

取值优先级：项目级覆盖（``project.json`` 顶层 ``speech_rate_units_per_second``，经
``project_speech_rate_override`` 解析）> 语言默认 > 全局默认。覆盖只在这里叠加，
消费方仍只经本模块两个函数取值，不各自读 project.json 字段。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from lib.infra.text_metrics import count_reading_units

#: Default speech rate (reading units / second). Intelligible Chinese voiceover is commonly about 4–6 characters / second; 5 is the median.
#: Unregistered / missing languages fall back to this value (aligned with ``count_reading_units`` counting unknown languages as zh characters).
DEFAULT_SPEECH_RATE_UPS: float = 5.0

#: Per-language speech rate override (reading units / second), keyed by the project's ``source_language`` (zh / en / vi / ru).
#: For en / vi / ru the reading unit is the "word"; normal speech is about 2–3 words / second, 2.5 is used; this is not directly
#: comparable with zh's "characters / second", so it must be registered per language rather than as one global number. Values
#: are tunable estimates, fine-tune them against actual voiceover pacing.
SPEECH_RATE_UPS_BY_LANGUAGE: dict[str, float] = {
    "zh": 5.0,
    "en": 2.5,
    "vi": 2.5,
    "ru": 2.5,
}


#: Top-level field name in ``project.json`` for the project-level speech rate override (reading units / second).
#: Different from the TTS provider's voiceover multiplier ``narration_speed``: that is a multiplier, this is an absolute rate.
SPEECH_RATE_FIELD: str = "speech_rate_units_per_second"

#: Hard range (inclusive, reading units / second) of the project-level speech rate override. The loose range only blocks obvious
#: mis-entries (such as a TTS multiplier or a millisecond value); within the range no preference hints are given.
#:
#: The lower bound does more than block ≤0; it also leaves headroom for downstream time representations: a hypothetical single
#: text of 1e6 reading units (far beyond any real spoken text) at 0.001 reading units / second estimates to 1e9 seconds, which is
#: 1e15 in JianYing draft microseconds, still three orders of magnitude below the int64 limit. If the lower bound only required
#: "the estimate is finite", acceptable rates could go down to around 1e-302, at which point any downstream multiplier (microsecond
#: conversion is one) could push a finite value back to inf or overflow the integer type -- what must be guarded is headroom, not
#: finiteness. 0.001 means 1000 seconds per reading unit; real speech is far above that.
#:
MIN_SPEECH_RATE_UPS: float = 0.001
MAX_SPEECH_RATE_UPS: float = 20.0


def is_valid_speech_rate(value: float) -> bool:
    """Whether the value lies within the hard range of the project-level speech rate override (``0.001 <= value <= 20``).

    Frontend input validation, request model validation and the post-persistence read guard share this one yardstick,
    so the three places don't each write their own bounds.
    The input may be a value parsed directly from project.json, so two input pathologies are handled here and callers
    don't need to: JSON integer literals have no width limit and ``float()`` raises ``OverflowError`` for integers
    beyond double range; a JSON boolean parses to ``bool``, a subclass of ``int``, and ``float(True)`` gives ``1.0``,
    which would fall in the valid range. Both are judged "unusable". The range itself excludes ``inf`` and ``nan``
    (comparisons with the bounds are false for both), and values within the range guarantee that downstream duration
    conversion does not overflow; see ``MIN_SPEECH_RATE_UPS`` for the rationale.
    """
    if isinstance(value, bool):
        return False
    try:
        rate = float(value)
    except OverflowError:
        return False
    return MIN_SPEECH_RATE_UPS <= rate <= MAX_SPEECH_RATE_UPS


def project_speech_rate_override(project: Mapping[str, Any] | None) -> float | None:
    """Parse the project-level speech rate override from project.json; unset / dirty / out-of-range values all return ``None``.

    Returning ``None`` means "no override"; callers pass it unchanged to the two functions below, which fall back to the
    language default -- projects without the field are always estimated with the language default. The write side
    (create / PATCH request models) already rejects out-of-range values with the same yardstick; the guard here is the
    read-time fallback for hand-edited project.json and legacy dirty data: an estimated speech rate is not worth crashing
    an already-paid generation on a dirty field.
    """
    if not isinstance(project, Mapping):
        return None
    raw = project.get(SPEECH_RATE_FIELD)
    # bool is a subclass of int and True would be taken as 1.0; exclude it explicitly so dirty data doesn't push the rate to 1 unit / second.
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    # Check the range before converting to float: values in range always convert safely; huge integers are rejected as out of range inside is_valid_speech_rate.
    return float(raw) if is_valid_speech_rate(raw) else None


def speech_rate_units_per_second(language: str | None = None, override: float | None = None) -> float:
    """Return the effective speech rate (reading units / second): ``override`` first, otherwise the language default.

    ``override`` is the project-level override (parsed by ``project_speech_rate_override``); out-of-range / non-finite
    values are treated as no override. Language codes are case-insensitive; ``None`` / empty / unregistered languages
    fall back to ``DEFAULT_SPEECH_RATE_UPS``.
    """
    if override is not None and is_valid_speech_rate(override):
        return float(override)
    if not language:
        return DEFAULT_SPEECH_RATE_UPS
    return SPEECH_RATE_UPS_BY_LANGUAGE.get(language.strip().lower(), DEFAULT_SPEECH_RATE_UPS)


def estimate_spoken_seconds(text: str | None, language: str | None = None, override: float | None = None) -> float:
    """Estimate the seconds needed to read ``text`` aloud in ``language``.

    Rule: number of reading units ÷ speech rate (see ``lib.infra.text_metrics.count_reading_units`` for counting reading
    units; see ``speech_rate_units_per_second`` for rate precedence). None / empty string / whitespace-only /
    punctuation-only (no reading units) all count as 0 seconds -- it is a single term of the speech-volume sum, and
    call sites share the same conversion rather than each repeating it.
    """
    if not text:
        return 0.0
    units = count_reading_units(text, language)
    if units <= 0:
        return 0.0
    return units / speech_rate_units_per_second(language, override)
