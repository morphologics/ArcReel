"""Tests for lib.speech.speech_rate, the single source of truth for speech rate estimation.

Only public behaviour is tested (rate by language, duration by measure, fallback when missing); numeric assertions come from the single source of truth's
helpers / constants rather than hard-coded values, to avoid coupling with tunable constants.
"""

import pytest

from lib.speech.speech_rate import (
    DEFAULT_SPEECH_RATE_UPS,
    MAX_SPEECH_RATE_UPS,
    MIN_SPEECH_RATE_UPS,
    SPEECH_RATE_FIELD,
    estimate_spoken_seconds,
    is_valid_speech_rate,
    project_speech_rate_override,
    speech_rate_units_per_second,
)


class TestSpeechRateUnitsPerSecond:
    def test_none_and_empty_fall_back_to_default(self):
        assert speech_rate_units_per_second(None) == DEFAULT_SPEECH_RATE_UPS
        assert speech_rate_units_per_second("") == DEFAULT_SPEECH_RATE_UPS

    def test_unregistered_language_falls_back_to_default(self):
        assert speech_rate_units_per_second("klingon") == DEFAULT_SPEECH_RATE_UPS

    def test_registered_languages_return_positive_rate(self):
        assert speech_rate_units_per_second("zh") > 0
        assert speech_rate_units_per_second("en") > 0
        assert speech_rate_units_per_second("vi") > 0
        assert speech_rate_units_per_second("ru") > 0

    def test_ru_shares_latin_word_rate(self):
        assert speech_rate_units_per_second("ru") == speech_rate_units_per_second("en")
        assert speech_rate_units_per_second("ru") == speech_rate_units_per_second("vi")

    def test_language_code_is_case_insensitive(self):
        assert speech_rate_units_per_second("EN") == speech_rate_units_per_second("en")


class TestEstimateSpokenSeconds:
    def test_empty_or_whitespace_is_zero(self):
        assert estimate_spoken_seconds("", "zh") == 0.0
        assert estimate_spoken_seconds("   ", "zh") == 0.0

    def test_none_text_is_zero(self):
        assert estimate_spoken_seconds(None, "zh") == 0.0

    def test_duration_is_reading_units_over_rate(self):
        # 5 Chinese reading units ÷ zh speech rate; the measure comes from the single-source-of-truth helper, seconds not hard-coded.
        expected = 5 / speech_rate_units_per_second("zh")
        assert estimate_spoken_seconds("一二三四五", "zh") == pytest.approx(expected)

    def test_longer_text_takes_longer(self):
        short = estimate_spoken_seconds("一二", "zh")
        longer = estimate_spoken_seconds("一二三四五六七八", "zh")
        assert longer > short

    def test_language_changes_timing(self):
        # With the same 5 reading units, zh (counts characters) and en (counts words) each convert at their own language's speech rate:
        # language decides both how reading units are counted and the speech rate, and neither may fall back to the default.
        zh = estimate_spoken_seconds("一二三四五", "zh")
        en = estimate_spoken_seconds("one two three four five", "en")
        assert zh == pytest.approx(5 / speech_rate_units_per_second("zh"))
        assert en == pytest.approx(5 / speech_rate_units_per_second("en"))
        assert zh != en

    def test_unknown_language_uses_default_rate(self):
        expected = 5 / DEFAULT_SPEECH_RATE_UPS
        assert estimate_spoken_seconds("一二三四五", None) == pytest.approx(expected)


class TestSpeechRateOverride:
    def test_override_wins_over_language_default(self):
        assert speech_rate_units_per_second("zh", 3.0) == 3.0
        assert speech_rate_units_per_second("en", 3.0) == 3.0

    def test_none_override_falls_back_to_language_default(self):
        assert speech_rate_units_per_second("en", None) == speech_rate_units_per_second("en")

    def test_out_of_range_override_falls_back_to_language_default(self):
        for bad in (0.0, -1.0, MAX_SPEECH_RATE_UPS + 0.1, float("inf"), float("nan")):
            assert speech_rate_units_per_second("zh", bad) == speech_rate_units_per_second("zh")

    def test_estimate_uses_override(self):
        assert estimate_spoken_seconds("一二三四五", "zh", 2.0) == pytest.approx(2.5)

    def test_boundary_values(self):
        # Pin the range literals: if the assertions were all derived from the constants, they would still pass after the constants were mistakenly changed to 0.00095 / 20.0005
        assert MIN_SPEECH_RATE_UPS == 0.001
        assert MAX_SPEECH_RATE_UPS == 20.0
        assert is_valid_speech_rate(MIN_SPEECH_RATE_UPS)
        assert is_valid_speech_rate(MAX_SPEECH_RATE_UPS)
        assert not is_valid_speech_rate(0.0)
        assert not is_valid_speech_rate(0.0009)
        assert not is_valid_speech_rate(MAX_SPEECH_RATE_UPS + 0.001)

    def test_rate_below_the_lower_bound_is_out_of_range(self):
        # A speech rate below the lower bound would push the estimated duration toward the double-precision limit, and the downstream microsecond conversion would overflow; reject it once at the entry
        # instead of adding finiteness checks to each downstream multiplier
        assert not is_valid_speech_rate(1e-302)
        assert not is_valid_speech_rate(1e-308)
        assert not is_valid_speech_rate(5e-324)
        # A rejected override is treated as no override; multiple reading units are estimated at the language default rate as usual
        assert estimate_spoken_seconds("你好世界", "zh", 1e-308) == pytest.approx(0.8)

    def test_lower_bound_keeps_downstream_microseconds_within_int64(self):
        # Basis for the lower bound value: a hypothetical text of probe length estimated at the lower bound, converted to microseconds, stays far within the int64 limit
        probe_units = 1e6
        seconds = probe_units / MIN_SPEECH_RATE_UPS
        assert int(seconds * 1_000_000) < 2**63 - 1

    def test_bool_is_not_a_rate(self):
        # bool is an int subclass and float(True) falls within the valid range; the predicate's input domain includes values parsed from project.json, so it rejects it itself
        assert not is_valid_speech_rate(True)
        assert not is_valid_speech_rate(False)

    def test_integer_beyond_float_range_is_out_of_range(self):
        # JSON integer literals have no width limit; integers beyond the double-precision range are rejected as out of range rather than raising OverflowError
        assert not is_valid_speech_rate(10**400)
        assert not is_valid_speech_rate(-(10**400))


class TestProjectSpeechRateOverride:
    def test_missing_field_is_none(self):
        assert project_speech_rate_override({}) is None
        assert project_speech_rate_override(None) is None

    def test_valid_value_is_returned(self):
        assert project_speech_rate_override({SPEECH_RATE_FIELD: 6}) == 6.0
        assert project_speech_rate_override({SPEECH_RATE_FIELD: 6.5}) == 6.5

    @pytest.mark.parametrize("dirty", ["6", None, [], {}, True, False])
    def test_dirty_value_is_none(self, dirty):
        assert project_speech_rate_override({SPEECH_RATE_FIELD: dirty}) is None

    @pytest.mark.parametrize("bad", [0, -3, MAX_SPEECH_RATE_UPS + 1, 10**400, float("inf"), float("nan")])
    def test_out_of_range_value_is_none(self, bad):
        # A hand-edited project.json can contain integers beyond the double-precision range: treated as a dirty value falling back to the language default, so generation does not crash here
        assert project_speech_rate_override({SPEECH_RATE_FIELD: bad}) is None
