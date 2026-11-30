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


# ---- audition videos (YouReel Director) ----


class _FakeVideoGenerator:
    def __init__(self, project_path: Path):
        self.project_path = project_path
        self.calls = []

    async def generate_video_async(self, **kwargs):
        self.calls.append(kwargs)
        return self.project_path / "auditions" / f"{kwargs['resource_id']}.mp4", 2, None, None


def _video_setup(monkeypatch, tmp_path: Path, *, resolution="720p", provider="runware"):
    project_path = tmp_path / "demo"
    (project_path / "storyboards").mkdir(parents=True)
    (project_path / "auditions").mkdir(parents=True)
    Image.new("RGB", (4, 4)).save(project_path / "storyboards" / "scene_E1S01.png")
    Image.new("RGB", (4, 4)).save(project_path / "auditions" / "end.png")
    project = {"name": "demo", "aspect_ratio": {"videos": "9:16", "characters": "3:4"}}
    pm = SimpleNamespace(load_project=lambda _n: project, get_project_path=lambda _n: project_path)
    monkeypatch.setattr(audition_tasks, "get_project_manager", lambda: pm)
    generator = _FakeVideoGenerator(project_path)
    lanes = []

    async def _context(project_name, payload, **kwargs):
        assert "image" not in kwargs
        lanes.append(kwargs["video"].generation_type)
        return SimpleNamespace(
            generator=generator,
            video=SimpleNamespace(provider_model=SimpleNamespace(provider_id=provider), resolution=resolution),
        )

    monkeypatch.setattr(audition_tasks, "resolve_generation_context", _context)
    return project_path, generator, lanes


async def test_generates_a_version_of_the_audition_video(monkeypatch, tmp_path):
    _path, generator, lanes = _video_setup(monkeypatch, tmp_path)
    result = await audition_tasks.execute_audition_video_task(
        "demo",
        "v1",
        {
            "prompt": " she turns ",
            "start_image": "storyboards/scene_E1S01.png",
            "end_image": "auditions/end.png",
            "duration_seconds": 5,
            "aspect_ratio": "16:9",
            "resolution": "1080p",
            "generate_audio": False,
        },
        task_id="t9",
        poll_timeout_seconds=1234,
    )
    (call,) = generator.calls
    assert call["resource_type"] == "audition_videos" and call["resource_id"] == "v1"
    assert call["prompt"] == "she turns" and call["aspect_ratio"] == "16:9" and call["resolution"] == "1080p"
    assert call["start_image"].name == "scene_E1S01.png" and call["end_image"].name == "end.png"
    assert call["duration_seconds"] == 5 and call["poll_timeout_seconds"] == 1234 and call["task_id"] == "t9"
    assert call["formal_output"] is False and call["generate_audio"] is False and call["source"] == "audition"
    assert lanes == ["i2v"]
    assert result == {
        "version": 2,
        "file_path": "auditions/v1.mp4",
        "resource_type": "audition_videos",
        "resource_id": "v1",
        "duration_seconds": 5,
        "aspect_ratio": "16:9",
        "resolution": "1080p",
    }


async def test_video_defaults_come_from_the_project_and_the_model(monkeypatch, tmp_path):
    _path, generator, lanes = _video_setup(monkeypatch, tmp_path, resolution="720p")
    result = await audition_tasks.execute_audition_video_task("demo", "v1", {"prompt": "x"})
    (call,) = generator.calls
    # text-to-video: no bucket; the project's video ratio; the lane's resolution; the planned default length
    assert lanes == [None] and call["start_image"] is None and call["end_image"] is None
    assert call["aspect_ratio"] == "9:16" and call["resolution"] == "720p" and call["duration_seconds"] == 8
    assert "generate_audio" not in call   # the project's audio setting applies
    assert result["duration_seconds"] == 8


async def test_a_director_call_snaps_the_length_and_drops_an_end_frame_it_cant_take(monkeypatch, tmp_path):
    from tests.unit.lib.director_hook.test_director_hook import _video_call

    _path, generator, _lanes = _video_setup(monkeypatch, tmp_path, provider="director")
    result = await audition_tasks.execute_audition_video_task(
        "demo",
        "v1",
        {
            "prompt": "x",
            "start_image": "storyboards/scene_E1S01.png",
            "end_image": "auditions/end.png",
            "duration_seconds": 7,
            "director_call": _video_call(),   # durations [6, 10], last_frame false
        },
        claimed_provider_id="director",
    )
    (call,) = generator.calls
    assert call["duration_seconds"] == 6 and call["end_image"] is None
    assert result["warnings"] == [
        {"code": "audition_duration_adjusted", "params": {"given": 7, "sent": 6}},
        {"code": "audition_end_image_dropped", "params": {}},
    ]


async def test_bad_frames_never_generate(monkeypatch, tmp_path):
    _path, generator, _lanes = _video_setup(monkeypatch, tmp_path)
    for payload, words in (
        ({"prompt": "x", "start_image": "../../etc/passwd"}, "start image"),
        ({"prompt": "x", "start_image": "storyboards/missing.png"}, "start image"),
        ({"prompt": "x", "end_image": "auditions/end.png"}, "needs a start image"),
        ({"prompt": " "}, "prompt"),
    ):
        with pytest.raises(ValueError, match=words):
            await audition_tasks.execute_audition_video_task("demo", "v1", payload)
    assert generator.calls == []


async def test_the_video_providers_reported_cost_comes_back(monkeypatch, tmp_path):
    _path, generator, _lanes = _video_setup(monkeypatch, tmp_path)
    seen = []

    def _versions(resource_type, resource_id):
        seen.append((resource_type, resource_id))
        return {"versions": [{"version": 2, "provider_cost_usd": 0.27}]}

    generator.versions = SimpleNamespace(get_versions=_versions)
    result = await audition_tasks.execute_audition_video_task("demo", "v1", {"prompt": "x"})
    assert result["provider_cost_usd"] == 0.27 and seen == [("audition_videos", "v1")]


async def test_an_audition_video_is_registered_with_the_video_timeout(monkeypatch):
    from server.services.tasks import generation_tasks

    seen = {}

    async def _fake(project_name, resource_id, payload, **kwargs):
        seen.update(kwargs)
        return {"ok": True}

    monkeypatch.setitem(generation_tasks._TASK_EXECUTORS, "audition_video", _fake)
    monkeypatch.setattr(generation_tasks, "run_noninterruptible_sync", _noop_async)
    await generation_tasks.execute_generation_task(
        {"task_type": "audition_video", "project_name": "demo", "resource_id": "v1", "payload": {"prompt": "x"},
         "task_id": "t1", "video_poll_timeout_seconds": 77},
        claimed_provider_id="director",
    )
    assert seen["poll_timeout_seconds"] == 77 and seen["claimed_provider_id"] == "director" and seen["task_id"] == "t1"


async def _noop_async(*_args, **_kwargs):
    return None


async def test_a_restarted_audition_video_is_not_resumed():
    from server.services.tasks.resume_executor import execute_resume_video_task

    with pytest.raises(NotImplementedError):
        await execute_resume_video_task(
            {"task_type": "audition_video", "project_name": "demo", "resource_id": "v1", "task_id": "t1"}, job_id="j"
        )


async def test_an_edit_passes_the_clip_and_references_without_frames(monkeypatch, tmp_path):
    from tests.unit.lib.director_hook.test_director_hook import _video_call

    project_path, generator, lanes = _video_setup(monkeypatch, tmp_path, provider="director")
    Image.new("RGB", (4, 4)).save(project_path / "auditions" / "look.png")
    clip = "3f2a9c1e-5b7d-4e8f-9a01-23456789abcd"
    result = await audition_tasks.execute_audition_video_task(
        "demo",
        "e1",
        {"prompt": "make it snow", "input_video": clip, "reference_images": ["auditions/look.png"],
         "director_call": _video_call()},
        claimed_provider_id="director",
    )
    (call,) = generator.calls
    assert call["input_video"] == clip and [p.name for p in call["reference_images"]] == ["look.png"]
    assert call["start_image"] is None and call["end_image"] is None
    assert lanes == ["r2v"]
    assert result["file_path"] == "auditions/e1.mp4" and "warnings" not in result


async def test_a_plain_video_sends_no_clip_or_references(monkeypatch, tmp_path):
    _path, generator, _lanes = _video_setup(monkeypatch, tmp_path)
    await audition_tasks.execute_audition_video_task("demo", "v1", {"prompt": "x"})
    assert "input_video" not in generator.calls[0] and "reference_images" not in generator.calls[0]


async def test_a_bad_clip_never_generates(monkeypatch, tmp_path):
    _path, generator, _lanes = _video_setup(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="input_video"):
        await audition_tasks.execute_audition_video_task("demo", "v1", {"prompt": "x", "input_video": "a.mp4"})
    assert generator.calls == []
