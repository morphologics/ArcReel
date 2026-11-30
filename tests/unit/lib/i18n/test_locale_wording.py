"""Punctuation of zh messages, kept to the same measure as the frontend's frontend/src/i18n/locale-wording.test.ts."""

import re

import pytest

from lib.i18n import MESSAGES

# Matches the frontend's \p{Script=Han}: the basic block, Extension A, the compatibility block, and Extension B onwards
HAN = r"[㐀-䶿一-鿿豈-﫿\U00020000-\U0003134f]"

ZH_RULES = [
    ("中文后用全角冒号", re.compile(rf"{HAN}\s?:")),
    ("省略号用「…」", re.compile(r"\.\.\.|……")),
    ("引号用「」", re.compile(r'"[^"]*"')),
    # It only counts as a range if an endpoint contains a placeholder or percent sign, or is followed by a unit; with bare numbers at both ends it is syntax the user types literally
    (
        "数值范围用「～」",
        re.compile(
            rf"\{{\w+\}}\s?[-–]\s?(\d|\{{)|\d\s?[-–]\s?\{{|\d%\s?[-–]\s?\d|\d\s?[-–]\s?\d+(\.\d+)?(%|\s?({HAN}|[A-Za-z]))"
        ),
    ),
]


@pytest.mark.parametrize(("rule", "pattern"), ZH_RULES, ids=[r for r, _ in ZH_RULES])
def test_zh_messages_follow_punctuation_rule(rule, pattern):
    offenders = {key: text for key, text in MESSAGES["zh"].items() if pattern.search(text)}
    assert offenders == {}, rule
