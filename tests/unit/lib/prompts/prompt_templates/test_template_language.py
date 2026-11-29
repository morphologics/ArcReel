"""YouReel: the template language switch (lib/prompts/prompt_templates/builtin.py, owner 2026-11-29). The English
templates (templates_en/) load and match the Chinese ones template for template; builtin_templates follows
use_template_language(), then ARCREEL_PROMPT_TEMPLATE_LANG, else zh."""

import pytest

from lib.prompts.prompt_templates.builtin import (
    TEMPLATE_LANGUAGE_ENV,
    builtin_templates,
    template_language,
    templates_for,
    use_template_language,
)

VIDEO = {"body": "Action: a door opens."}


def test_english_templates_load_and_match_the_chinese_ones():
    zh, en = templates_for("zh"), templates_for("en")
    zh_meta = {m.id: m for m in zh.list_templates()}
    en_meta = {m.id: m for m in en.list_templates()}
    assert en_meta.keys() == zh_meta.keys()
    for template_id, meta in zh_meta.items():
        other = en_meta[template_id]
        assert other.slots.keys() == meta.slots.keys(), template_id
        assert other.applies_to == meta.applies_to, template_id
        assert other.stage == meta.stage, template_id
    assert zh.render("storyboard/video", **VIDEO) != en.render("storyboard/video", **VIDEO)


def test_default_is_chinese(monkeypatch):
    monkeypatch.delenv(TEMPLATE_LANGUAGE_ENV, raising=False)
    assert template_language() == "zh"
    assert builtin_templates.render("storyboard/video", **VIDEO) == templates_for("zh").render("storyboard/video", **VIDEO)


def test_environment_setting_switches_and_a_bad_value_falls_back(monkeypatch):
    monkeypatch.setenv(TEMPLATE_LANGUAGE_ENV, "en")
    assert builtin_templates.render("storyboard/video", **VIDEO) == templates_for("en").render("storyboard/video", **VIDEO)
    monkeypatch.setenv(TEMPLATE_LANGUAGE_ENV, "fr")
    assert template_language() == "zh"


def test_use_template_language_wins_over_the_environment(monkeypatch):
    monkeypatch.setenv(TEMPLATE_LANGUAGE_ENV, "zh")
    with use_template_language("en"):
        assert template_language() == "en"
        english = builtin_templates.render("storyboard/video", **VIDEO)
    assert template_language() == "zh"
    assert english == templates_for("en").render("storyboard/video", **VIDEO)
    with pytest.raises(ValueError):
        with use_template_language("fr"):
            pass
