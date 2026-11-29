"""YouReel: the template language switch (lib/prompts/prompt_templates/builtin.py, server/prompt_language.py; owner
2026-11-29). The English templates (templates_en/) load and match the Chinese ones template for template;
builtin_templates follows use_template_language() (a request: X-Prompt-Template-Lang header or ?prompt_lang=), else
ARCREEL_PROMPT_TEMPLATE_LANG, else zh."""

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from lib.prompts.prompt_templates.builtin import (
    TEMPLATE_LANGUAGE_ENV,
    builtin_templates,
    template_language,
    templates_for,
    use_template_language,
)
from server.prompt_language import PromptLanguageMiddleware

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


def test_default_is_chinese_and_the_block_switches(monkeypatch):
    monkeypatch.delenv(TEMPLATE_LANGUAGE_ENV, raising=False)
    assert template_language() == "zh"
    assert builtin_templates.render("storyboard/video", **VIDEO) == templates_for("zh").render("storyboard/video", **VIDEO)
    with use_template_language("EN"):
        assert template_language() == "en"
        english = builtin_templates.render("storyboard/video", **VIDEO)
    assert template_language() == "zh"
    assert english == templates_for("en").render("storyboard/video", **VIDEO)
    with pytest.raises(ValueError):
        with use_template_language("fr"):
            pass


def _client() -> TestClient:
    # plain Starlette (not FastAPI): FastAPI inspects a new route's source file on its first call, which the repo's
    # event-loop blocking check reports against the middleware
    async def render(_request) -> JSONResponse:
        return JSONResponse({"language": template_language(), "text": builtin_templates.render("storyboard/video", **VIDEO)})

    app = Starlette(routes=[Route("/render", render)])
    app.add_middleware(PromptLanguageMiddleware)
    return TestClient(app)


def test_environment_setting_is_the_fallback(monkeypatch):
    monkeypatch.setenv(TEMPLATE_LANGUAGE_ENV, "en")
    assert template_language() == "en"
    with use_template_language("zh"):
        assert template_language() == "zh"   # a request / block wins over the setting
    monkeypatch.setenv(TEMPLATE_LANGUAGE_ENV, "fr")
    assert template_language() == "zh"       # unknown value: Chinese


def test_request_picks_the_language(monkeypatch):
    monkeypatch.delenv(TEMPLATE_LANGUAGE_ENV, raising=False)
    client = _client()
    assert client.get("/render").json()["language"] == "zh"
    by_header = client.get("/render", headers={"X-Prompt-Template-Lang": "en"}).json()
    assert by_header == {"language": "en", "text": templates_for("en").render("storyboard/video", **VIDEO)}
    assert client.get("/render?prompt_lang=en").json()["language"] == "en"
    assert client.get("/render").json()["language"] == "zh"   # nothing left over from the earlier request
    refused = client.get("/render", headers={"X-Prompt-Template-Lang": "fr"})
    assert refused.status_code == 400 and refused.json()["code"] == "prompt_template_language_invalid"
