"""Audition pictures (YouReel G27): the task makes a version of auditions/{id}.png from the caller's inputs, never a sheet.

试镜图（YouReel G27）：任务按调用方的输入出 auditions/{id}.png 的一个版本，从不写资产图。"""

from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from server.services.tasks import audition_tasks


class _FakeGenerator:
    def __init__(self, project_path: Path):
        self.project_path = project_path
        self.calls = []

    async def generate_image_async(self, **kwargs):
        self.calls.append(kwargs)
        # the path only: the real generator writes the file off the event loop / 只给路径：真实生成器在事件循环外写文件
        return self.project_path / "auditions" / f"{kwargs['resource_id']}.png", 3


def _setup(monkeypatch, tmp_path: Path, *, max_refs=0, resolution="1K"):
    project_path = tmp_path / "demo"
    (project_path / "characters").mkdir(parents=True)
    for name in ("A", "B", "C"):
        Image.new("RGB", (4, 4)).save(project_path / "characters" / f"{name}.png")
    project = {"name": "demo", "aspect_ratio": "16:9", "characters": {"A": {"description": "untouched"}}}
    pm = SimpleNamespace(load_project=lambda _n: project, get_project_path=lambda _n: project_path)
    monkeypatch.setattr(audition_tasks, "get_project_manager", lambda: pm)
    generator = _FakeGenerator(project_path)
    lanes = []

    async def _context(project_name, payload, **kwargs):
        lanes.append(kwargs["image"].generation_type)
        return SimpleNamespace(
            generator=generator,
            image=SimpleNamespace(
                provider_model=SimpleNamespace(provider_id="runware"), max_reference_images=max_refs, resolution=resolution
            ),
        )

    monkeypatch.setattr(audition_tasks, "resolve_generation_context", _context)
    return project, project_path, generator, lanes


async def test_generates_a_version_of_the_audition_picture(monkeypatch, tmp_path):
    project, _path, generator, lanes = _setup(monkeypatch, tmp_path)
    result = await audition_tasks.execute_audition_task(
        "demo",
        "j1-b2-3",
        {"prompt": "a girl", "reference_images": ["characters/A.png"], "aspect_ratio": "9:16", "image_size": "2K"},
        task_id="t1",
    )
    (call,) = generator.calls
    assert call["resource_type"] == "auditions" and call["resource_id"] == "j1-b2-3"
    assert call["prompt"] == "a girl" and call["aspect_ratio"] == "9:16" and call["image_size"] == "2K"
    assert [p.name for p in call["reference_images"]] == ["A.png"]
    assert call["task_id"] == "t1" and call["source"] == "audition"
    assert lanes == ["i2i"]
    assert result == {
        "version": 3,
        "file_path": "auditions/j1-b2-3.png",
        "resource_type": "auditions",
        "resource_id": "j1-b2-3",
        "image_size": "2K",
        "aspect_ratio": "9:16",
    }
    # the asset is untouched / 资产不动
    assert project["characters"]["A"] == {"description": "untouched"}


async def test_defaults_come_from_the_project_and_the_model(monkeypatch, tmp_path):
    _project, _path, generator, lanes = _setup(monkeypatch, tmp_path, resolution="1K")
    await audition_tasks.execute_audition_task("demo", "a1", {"prompt": "x"})
    assert generator.calls[0]["aspect_ratio"] == "16:9" and generator.calls[0]["image_size"] == "1K"
    assert lanes == ["t2i"]


async def test_references_over_the_models_limit_are_trimmed_with_a_warning(monkeypatch, tmp_path):
    _project, _path, generator, _lanes = _setup(monkeypatch, tmp_path, max_refs=2)
    result = await audition_tasks.execute_audition_task(
        "demo", "a1", {"prompt": "x", "reference_images": ["characters/A.png", "characters/B.png", "characters/C.png"]}
    )
    assert [p.name for p in generator.calls[0]["reference_images"]] == ["A.png", "B.png"]
    assert result["warnings"] == [{"code": "audition_references_trimmed", "params": {"sent": 2, "given": 3}}]


async def test_a_reference_deleted_since_queueing_fails_before_paying(monkeypatch, tmp_path):
    _project, project_path, generator, _lanes = _setup(monkeypatch, tmp_path)
    (project_path / "characters" / "B.png").unlink()
    with pytest.raises(ValueError, match="characters/B.png"):
        await audition_tasks.execute_audition_task("demo", "a1", {"prompt": "x", "reference_images": ["characters/B.png"]})
    assert generator.calls == []


async def test_bad_id_or_empty_prompt_never_generates(monkeypatch, tmp_path):
    _project, _path, generator, _lanes = _setup(monkeypatch, tmp_path)
    with pytest.raises(ValueError):
        await audition_tasks.execute_audition_task("demo", "../x", {"prompt": "x"})
    with pytest.raises(ValueError):
        await audition_tasks.execute_audition_task("demo", "a1", {"prompt": "  "})
    assert generator.calls == []


async def test_the_providers_reported_cost_comes_back_with_the_result(monkeypatch, tmp_path):
    _project, _path, generator, _lanes = _setup(monkeypatch, tmp_path)
    seen = []

    def _versions(resource_type, resource_id):
        seen.append((resource_type, resource_id))
        return {"versions": [{"version": 2, "provider_cost_usd": 9.0}, {"version": 3, "provider_cost_usd": 0.0038}]}

    generator.versions = SimpleNamespace(get_versions=_versions)
    result = await audition_tasks.execute_audition_task("demo", "a1", {"prompt": "x"})
    assert result["provider_cost_usd"] == 0.0038 and seen == [("auditions", "a1")]
