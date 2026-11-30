"""YouReel: prompt template overrides (lib/prompts/prompt_templates/builtin.py, server/routers/prompt_overrides.py;
owner 2026-11-29, SBI deploy/studio/PROMPT-TEMPLATE-EDITOR.md). Three layers per language, most specific wins: the
project's override, the common override, the built-in file. Saves are checked by the studio's own loader; protected
files are refused; a project override applies only to that project's requests."""

import json
import os
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.testclient import TestClient

from lib.prompts.prompt_templates import builtin
from lib.prompts.prompt_templates.builtin import (
    TEMPLATE_DIRECTORIES,
    builtin_templates,
    reload_overrides,
    templates_for,
)
from server.prompt_language import PromptLanguageMiddleware

PATH = "partials/shared/video_avoid.md"
VIDEO = {"body": "Action: a door opens."}


@pytest.fixture
def data_root():
    root = Path(os.environ["ARCREEL_DATA_DIR"])
    (root / "projects" / "ab-trial").mkdir(parents=True, exist_ok=True)
    (root / "projects" / "ab-trial" / "project.json").write_text(json.dumps({"title": "AB"}), encoding="utf-8")
    yield root
    for language in TEMPLATE_DIRECTORIES:
        for project in (None, "ab-trial"):
            directory = builtin.project_overrides_dir(language, project) if project else builtin.common_overrides_dir(language)
            for file in directory.rglob("*.md") if directory.is_dir() else []:
                file.unlink()
            reload_overrides(language, project)


def _client() -> TestClient:
    from fastapi import FastAPI

    from server.routers import prompt_overrides

    async def render(_request) -> JSONResponse:
        return JSONResponse({"text": builtin_templates.render("storyboard/video", **VIDEO)})

    api = FastAPI()
    api.include_router(prompt_overrides.router, prefix="/api/v1")
    app = Starlette(routes=[Route("/api/v1/projects/{name}/render", render), Route("/render", render), Mount("/", api)])
    app.add_middleware(PromptLanguageMiddleware)
    return TestClient(app)


def _base(language: str = "en") -> str:
    return (TEMPLATE_DIRECTORIES[language] / PATH).read_text(encoding="utf-8")


def test_layers_common_then_project(data_root):
    client = _client()
    plain = client.get("/render", headers={"X-Prompt-Template-Lang": "en"}).json()["text"]
    common = _base().replace("BGM", "BGM, sighing")
    r = client.put("/api/v1/prompt-overrides", json={"language": "en", "path": PATH, "source": common})
    assert r.status_code == 200, r.text
    everyone = client.get("/render", headers={"X-Prompt-Template-Lang": "en"}).json()["text"]
    assert "sighing" in everyone and everyone != plain
    project_text = _base().replace("BGM", "BGM, breathing sounds")
    r = client.put("/api/v1/prompt-overrides", json={"language": "en", "path": PATH, "source": project_text, "project": "ab-trial"})
    assert r.status_code == 200, r.text
    in_project = client.get("/api/v1/projects/ab-trial/render", headers={"X-Prompt-Template-Lang": "en"}).json()["text"]
    assert "breathing sounds" in in_project and "sighing" not in in_project
    assert "sighing" in client.get("/render", headers={"X-Prompt-Template-Lang": "en"}).json()["text"]   # others keep common
    assert client.get("/render").json()["text"] == templates_for("zh").render("storyboard/video", **VIDEO)  # zh untouched
    source = client.get("/api/v1/prompt-overrides/source", params={"language": "en", "path": PATH, "project": "ab-trial"}).json()
    assert source["layer"] == "project" and source["common"] == common and source["base"] == _base()
    assert client.delete("/api/v1/prompt-overrides", params={"language": "en", "path": PATH, "project": "ab-trial"}).json()["removed"]
    assert "sighing" in client.get("/api/v1/projects/ab-trial/render", headers={"X-Prompt-Template-Lang": "en"}).json()["text"]


def test_bad_edits_are_refused(data_root):
    client = _client()
    broken = client.post("/api/v1/prompt-overrides/check", json={"language": "en", "path": "storyboard/video.md",
                                                                  "source": "---\nid: storyboard/video\n---\n{{ unknown_slot }"})
    assert broken.status_code == 422
    assert client.put("/api/v1/prompt-overrides", json={"language": "en", "path": "../x.md", "source": "x"}).status_code == 422
    assert client.put("/api/v1/prompt-overrides", json={"language": "en", "path": "nope/missing.md", "source": "x"}).status_code == 404
    protected = next(f for f in client.get("/api/v1/prompt-overrides/files", params={"language": "zh"}).json()["files"] if f["protected"])
    r = client.put("/api/v1/prompt-overrides", json={"language": "zh", "path": protected["path"], "source": "x"})
    assert r.status_code == 422 and "protected" in r.json()["detail"]


def test_dropping_a_code_marker_is_reported(data_root):
    client = _client()
    path = "text/ad_storyboard_prompt_authoring.md"
    text = (TEMPLATE_DIRECTORIES["en"] / path).read_text(encoding="utf-8").replace("【待编写】", "[pending]")
    r = client.post("/api/v1/prompt-overrides/check", json={"language": "en", "path": path, "source": text})
    assert r.status_code == 200 and any("【待编写】" in w for w in r.json()["warnings"])


def test_search_finds_words_in_the_text_in_force(data_root):
    client = _client()
    r = client.get("/api/v1/prompt-overrides/search", params={"language": "en", "q": "diegetic footsteps"}).json()
    assert any(f["path"] == "partials/shared/ambiance_audio_writing_guide.md" for f in r["files"])
    assert all(f["lines"] for f in r["files"])
    client.put("/api/v1/prompt-overrides", json={"language": "en", "path": PATH, "source": _base().replace("BGM", "BGM, zebrafish")})
    found = client.get("/api/v1/prompt-overrides/search", params={"language": "en", "q": "ZEBRAFISH"}).json()["files"]
    assert [f["path"] for f in found] == [PATH]   # the override in force is what is searched
    zh = client.get("/api/v1/prompt-overrides/search", params={"language": "zh", "q": "画外音"}).json()["files"]
    assert zh and all(any("画外音" in l["text"] for l in f["lines"]) for f in zh)


def test_files_count_the_chinese_lines_in_the_text_in_force(data_root):
    """owner 2026-11-30: the editor's "contains Chinese" filter; the code-matched strings (【待编写】, 图N …) don't count."""
    from server.routers.prompt_overrides import chinese_lines

    assert chinese_lines("plain\n画外音 here\n【待编写】 and 图3 and @图片2\n竖屏构图") == 1
    from server.routers.prompt_overrides import token_lines

    assert token_lines("plain\n画外音 here\n【待编写】 and 图3 and @图片2\n竖屏构图") == 2
    client = _client()
    files = {f["path"]: f for f in client.get("/api/v1/prompt-overrides/files", params={"language": "en"}).json()["files"]}
    assert files[PATH]["chinese_lines"] == 0
    client.put("/api/v1/prompt-overrides", json={"language": "en", "path": PATH, "source": _base() + "\n不要字幕\n还有一行"})
    files = {f["path"]: f for f in client.get("/api/v1/prompt-overrides/files", params={"language": "en"}).json()["files"]}
    assert files[PATH]["chinese_lines"] == 2   # the override in force is what is counted
