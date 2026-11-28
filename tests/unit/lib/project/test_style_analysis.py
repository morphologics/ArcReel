"""The style picture's deferred text analysis (lib/project/style_analysis.py)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from lib.infra.api_errors import BadRequestError
from lib.project import style_analysis


class _Projects:
    """Only what style_analysis uses of a ProjectManager, over one in-memory project."""

    def __init__(self, root: Path, project: dict) -> None:
        self.root, self.project, self.updates = root, project, 0

    def load_project(self, name: str) -> dict:
        if name != "demo":
            raise FileNotFoundError(name)
        return dict(self.project)

    def get_project_path(self, name: str) -> Path:
        return self.root / name

    def update_project(self, name: str, mutate) -> dict:
        data = dict(self.project)
        mutate(data)
        self.project = data
        self.updates += 1
        return data


@pytest.mark.parametrize(
    ("project", "pending"),
    [
        ({"style_image": "style_reference.png", "style_description": ""}, True),
        ({"style_image": "style_reference.png"}, True),
        ({"style_image": "style_reference.png", "style_description": "  "}, True),
        ({"style_image": "style_reference.png", "style_description": "soft watercolour"}, False),
        ({"style_image": "", "style_description": ""}, False),
        ({"style": "template text"}, False),
    ],
)
def test_style_analysis_pending(project, pending):
    assert style_analysis.style_analysis_pending(project) is pending


async def test_enqueue_check_refuses_a_pending_picture_without_a_text_model(tmp_path, monkeypatch):
    pm = _Projects(tmp_path, {"style_image": "style_reference.png", "style_description": ""})

    async def no_text_model(project_name):
        raise BadRequestError("style_image_needs_text_provider")

    monkeypatch.setattr(style_analysis, "_style_generator", no_text_model)
    with pytest.raises(BadRequestError) as exc_info:
        await style_analysis.assert_style_analysis_possible("demo", pm)
    assert exc_info.value.key == "style_image_needs_text_provider"


async def test_enqueue_check_ignores_projects_without_a_pending_picture(tmp_path, monkeypatch):
    calls = []

    async def generator(project_name):
        calls.append(project_name)

    monkeypatch.setattr(style_analysis, "_style_generator", generator)
    await style_analysis.assert_style_analysis_possible(
        "demo", _Projects(tmp_path, {"style_image": "s.png", "style_description": "done"})
    )
    await style_analysis.assert_style_analysis_possible("missing", _Projects(tmp_path, {}))
    assert calls == []


async def test_worker_step_writes_the_description_once(tmp_path, monkeypatch):
    pm = _Projects(tmp_path, {"style_image": "style_reference.png", "style_description": ""})
    monkeypatch.setattr("lib.project.project_manager.get_project_manager", lambda: pm)
    analysed = []

    async def analyse(project_name, image_path):
        analysed.append(image_path)
        await asyncio.sleep(0)
        return "ink wash, muted greens"

    monkeypatch.setattr(style_analysis, "analyse_style_picture", analyse)
    await asyncio.gather(*(style_analysis.ensure_style_description("demo") for _ in range(3)))
    assert pm.project["style_description"] == "ink wash, muted greens"
    assert analysed == [tmp_path / "demo" / "style_reference.png"]

    await style_analysis.ensure_style_description("demo")
    assert len(analysed) == 1


async def test_worker_step_does_not_describe_a_replaced_picture(tmp_path, monkeypatch):
    pm = _Projects(tmp_path, {"style_image": "style_reference.png", "style_description": ""})
    monkeypatch.setattr("lib.project.project_manager.get_project_manager", lambda: pm)

    async def analyse(project_name, image_path):
        pm.project = {"style_image": "style_reference.jpg", "style_description": ""}
        return "describes the old picture"

    monkeypatch.setattr(style_analysis, "analyse_style_picture", analyse)
    await style_analysis.ensure_style_description("demo")
    assert pm.project["style_description"] == ""


async def test_worker_step_fails_with_the_reason_when_no_text_model(tmp_path, monkeypatch):
    pm = _Projects(tmp_path, {"style_image": "style_reference.png", "style_description": ""})
    monkeypatch.setattr("lib.project.project_manager.get_project_manager", lambda: pm)

    async def no_text_model(project_name):
        raise BadRequestError("style_image_needs_text_provider")

    monkeypatch.setattr(style_analysis, "_style_generator", no_text_model)
    with pytest.raises(BadRequestError) as exc_info:
        await style_analysis.ensure_style_description("demo")
    assert exc_info.value.key == "style_image_needs_text_provider"
    assert pm.updates == 0
