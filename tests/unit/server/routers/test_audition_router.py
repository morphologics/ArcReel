"""Audition pictures (YouReel G27): request validation and enqueue of POST /projects/{name}/generate/audition/{id}.

试镜图（YouReel G27）：POST /projects/{name}/generate/audition/{id} 的请求校验与入队。"""

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from lib.config.resolver import ProviderModel
from lib.project.resource_paths import resource_relative_path
from lib.video_runtime.resolution import VideoRuntime
from server.auth import CurrentUserInfo, get_current_user
from server.error_handlers import register_error_handlers
from server.routers import generate
from tests.auth_deps import AUTH_DEPENDENCIES
from tests.fakes import use_generation_queue, use_project_manager


class _FakeQueue:
    def __init__(self):
        self.calls = []

    async def enqueue_task(self, **kwargs):
        self.calls.append(kwargs)
        return {"task_id": f"task-{len(self.calls)}", "deduped": False}


class _FakePM:
    def __init__(self, project_path: Path):
        self.project_path = project_path

    def load_project(self, project_name):
        return {"name": "demo", "aspect_ratio": "16:9", "characters": {}}

    def get_project_path(self, project_name):
        return self.project_path


def _client(monkeypatch, tmp_path: Path, queue: _FakeQueue, *, resolved=("runware", "flux-dev")):
    project_path = tmp_path / "projects" / "demo"
    (project_path / "characters").mkdir(parents=True)
    Image.new("RGB", (4, 4)).save(project_path / "characters" / "Alice.png")
    (project_path / "notes.txt").write_text("not a picture", encoding="utf-8")
    use_project_manager(monkeypatch, _FakePM(project_path))
    use_generation_queue(monkeypatch, queue)
    lanes = []

    async def _chosen(project, lane, provider, model, resolver):
        # the generation gate: resolves to the configured fake model, refused when that isn't the one asked for
        lanes.append(lane)
        if (provider, model) != tuple(resolved):
            raise ValueError("resolves to another model")
        return ProviderModel(*resolved), None

    monkeypatch.setattr(generate, "chosen_image_identity", _chosen)
    app = FastAPI()
    register_error_handlers(app)
    app.dependency_overrides[get_current_user] = lambda: CurrentUserInfo(id="default", sub="testuser", role="admin")
    app.include_router(generate.router, prefix="/api/v1", dependencies=AUTH_DEPENDENCIES)
    return TestClient(app, raise_server_exceptions=False), lanes


def test_audition_resource_path():
    assert resource_relative_path("auditions", "j12-b3-2") == "auditions/j12-b3-2.png"


def test_enqueues_one_picture_with_the_callers_inputs(tmp_path, monkeypatch):
    queue = _FakeQueue()
    client, lanes = _client(monkeypatch, tmp_path, queue)
    with client:
        resp = client.post(
            "/api/v1/projects/demo/generate/audition/j12-b3-2",
            json={
                "prompt": "  a red-haired girl, studio light  ",
                "image_model": "runware/flux-dev",
                "aspect_ratio": "9:16",
                "image_size": "2K",
                "reference_images": ["characters/Alice.png"],
            },
            headers={"X-Client": "director"},
        )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"success": True, "task_id": "task-1", "deduped": False, "file_path": "auditions/j12-b3-2.png"}
    (call,) = queue.calls
    assert call["task_type"] == "audition" and call["media_type"] == "image" and call["resource_id"] == "j12-b3-2"
    assert call["source"] == "director"
    assert call["payload"] == {
        "prompt": "a red-haired girl, studio light",
        "reference_images": ["characters/Alice.png"],
        "aspect_ratio": "9:16",
        "image_size": "2K",
        "image_provider": "runware",
        "image_model": "flux-dev",
    }
    # with references the chosen model is checked on the i2i lane / 有参考图时按 i2i 槽核对所选模型
    assert lanes == ["i2i"]


def test_without_references_the_model_is_checked_for_t2i(tmp_path, monkeypatch):
    queue = _FakeQueue()
    client, lanes = _client(monkeypatch, tmp_path, queue)
    with client:
        resp = client.post("/api/v1/projects/demo/generate/audition/a1", json={"prompt": "x", "image_model": "runware/flux-dev"})
    assert resp.status_code == 200, resp.text
    assert lanes == ["t2i"]
    assert queue.calls[0]["payload"]["reference_images"] == []


def test_a_model_the_lane_cant_use_is_refused(tmp_path, monkeypatch):
    queue = _FakeQueue()
    client, _ = _client(monkeypatch, tmp_path, queue, resolved=("runware", "other-model"))
    with client:
        resp = client.post("/api/v1/projects/demo/generate/audition/a1", json={"prompt": "x", "image_model": "runware/flux-dev"})
    assert resp.status_code == 400
    assert resp.json()["code"] == "image_model_unavailable"
    assert queue.calls == []


def test_bad_ids_and_references_are_refused_before_queueing(tmp_path, monkeypatch):
    queue = _FakeQueue()
    client, _ = _client(monkeypatch, tmp_path, queue)
    with client:
        bad_id = client.post("/api/v1/projects/demo/generate/audition/..x", json={"prompt": "x"})
        outside = client.post(
            "/api/v1/projects/demo/generate/audition/a1", json={"prompt": "x", "reference_images": ["../../etc/passwd"]}
        )
        missing = client.post(
            "/api/v1/projects/demo/generate/audition/a1", json={"prompt": "x", "reference_images": ["characters/Bob.png"]}
        )
        not_picture = client.post(
            "/api/v1/projects/demo/generate/audition/a1", json={"prompt": "x", "reference_images": ["notes.txt"]}
        )
        blank = client.post("/api/v1/projects/demo/generate/audition/a1", json={"prompt": "   "})
    assert bad_id.status_code == 400 and bad_id.json()["code"] == "audition_id_invalid"
    for resp in (outside, missing, not_picture):
        assert resp.status_code == 400 and resp.json()["code"] == "audition_reference_invalid", resp.text
    assert blank.status_code == 400 and blank.json()["code"] == "audition_prompt_required"
    assert queue.calls == []


def test_a_director_call_is_queued_under_the_director_lane(tmp_path, monkeypatch):
    from tests.unit.lib.director_hook.test_director_hook import _call

    queue = _FakeQueue()
    client, lanes = _client(monkeypatch, tmp_path, queue)
    with client:
        resp = client.post("/api/v1/projects/demo/generate/audition/j12-b3-3",
                           json={"prompt": "a red-haired girl", "image_model": "runware/flux-dev", "director_call": _call()})
        bad = client.post("/api/v1/projects/demo/generate/audition/j12-b3-4",
                          json={"prompt": "a red-haired girl", "director_call": _call(version=9)})
    assert resp.status_code == 200, resp.text
    (call,) = queue.calls
    assert call["provider_id"] == "director" and call["payload"]["director_call"]["model_id"] == "bfl:3@1"
    assert "image_provider" not in call["payload"] and lanes == []   # the studio's own models aren't consulted
    assert bad.status_code == 400 and bad.json()["code"] == "director_call_invalid"


# ---- audition videos (YouReel Director): POST /projects/{name}/generate/audition-video/{id} ----


def _video_client(monkeypatch, tmp_path: Path, queue: _FakeQueue, *, resolved=("runware", "minimax:4@1")):
    client, _ = _client(monkeypatch, tmp_path, queue)
    (tmp_path / "projects" / "demo" / "storyboards").mkdir()
    Image.new("RGB", (4, 4)).save(tmp_path / "projects" / "demo" / "storyboards" / "scene_E1S01.png")
    buckets = []

    async def _read_bucket(self, project, bucket, *, payload=None):
        buckets.append((bucket, dict(payload or {})))
        provider_id, model_id = resolved
        return SimpleNamespace(snapshot=SimpleNamespace(provider_id=provider_id, model_id=model_id))

    monkeypatch.setattr(VideoRuntime, "read_bucket", _read_bucket)
    return client, buckets


def test_audition_video_resource_path():
    assert resource_relative_path("audition_videos", "v-1") == "auditions/v-1.mp4"


def test_enqueues_one_audition_video_with_the_callers_inputs(tmp_path, monkeypatch):
    queue = _FakeQueue()
    client, buckets = _video_client(monkeypatch, tmp_path, queue)
    with client:
        resp = client.post(
            "/api/v1/projects/demo/generate/audition-video/v-1",
            json={
                "prompt": " she turns ",
                "start_image": "storyboards/scene_E1S01.png",
                "end_image": "characters/Alice.png",
                "duration_seconds": 5,
                "aspect_ratio": "16:9",
                "resolution": "720p",
                "generate_audio": False,
                "video_model": "runware/minimax:4@1",
            },
            headers={"X-Client": "director"},
        )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"success": True, "task_id": "task-1", "deduped": False, "file_path": "auditions/v-1.mp4"}
    (call,) = queue.calls
    assert call["task_type"] == "audition_video" and call["media_type"] == "video" and call["resource_id"] == "v-1"
    assert call["source"] == "director" and call["provider_id"] is None
    assert call["payload"] == {
        "prompt": "she turns",
        "start_image": "storyboards/scene_E1S01.png",
        "end_image": "characters/Alice.png",
        "duration_seconds": 5,
        "aspect_ratio": "16:9",
        "resolution": "720p",
        "generate_audio": False,
        "video_model_override": "runware/minimax:4@1",
    }
    # with a start picture the chosen model is checked on the i2v bucket
    assert buckets == [("i2v", {"video_model_override": "runware/minimax:4@1"})]


def test_an_audition_video_without_frames_or_model(tmp_path, monkeypatch):
    queue = _FakeQueue()
    client, buckets = _video_client(monkeypatch, tmp_path, queue)
    with client:
        resp = client.post("/api/v1/projects/demo/generate/audition-video/v1", json={"prompt": "x"})
        chosen = client.post(
            "/api/v1/projects/demo/generate/audition-video/v2", json={"prompt": "x", "video_model": "runware/minimax:4@1"}
        )
    assert resp.status_code == 200 and chosen.status_code == 200, resp.text
    assert queue.calls[0]["payload"] == {"prompt": "x"}
    assert buckets == [(None, {"video_model_override": "runware/minimax:4@1"})]   # text-to-video: no bucket


def test_a_video_model_that_cant_be_used_is_refused(tmp_path, monkeypatch):
    queue = _FakeQueue()
    client, _ = _video_client(monkeypatch, tmp_path, queue, resolved=("runware", "other"))
    with client:
        resp = client.post(
            "/api/v1/projects/demo/generate/audition-video/v1", json={"prompt": "x", "video_model": "runware/minimax:4@1"}
        )
    assert resp.status_code == 400 and resp.json()["code"] == "video_model_unavailable"
    assert queue.calls == []


def test_bad_audition_video_requests_are_refused_before_queueing(tmp_path, monkeypatch):
    queue = _FakeQueue()
    client, _ = _video_client(monkeypatch, tmp_path, queue)
    url = "/api/v1/projects/demo/generate/audition-video/"
    with client:
        bad_id = client.post(url + "..x", json={"prompt": "x"})
        blank = client.post(url + "v1", json={"prompt": "   "})
        outside = client.post(url + "v1", json={"prompt": "x", "start_image": "../../etc/passwd"})
        missing = client.post(url + "v1", json={"prompt": "x", "start_image": "storyboards/nope.png"})
        not_picture = client.post(url + "v1", json={"prompt": "x", "start_image": "notes.txt"})
        end_only = client.post(url + "v1", json={"prompt": "x", "end_image": "characters/Alice.png"})
        too_long = client.post(url + "v1", json={"prompt": "x", "duration_seconds": 61})
    assert bad_id.status_code == 400 and bad_id.json()["code"] == "audition_id_invalid"
    assert blank.status_code == 400 and blank.json()["code"] == "audition_prompt_required"
    for resp in (outside, missing, not_picture, end_only):
        assert resp.status_code == 400 and resp.json()["code"] == "audition_reference_invalid", resp.text
    assert too_long.status_code == 422
    assert queue.calls == []


def test_a_video_director_call_is_queued_under_the_director_lane(tmp_path, monkeypatch):
    from tests.unit.lib.director_hook.test_director_hook import _call, _video_call

    queue = _FakeQueue()
    client, buckets = _video_client(monkeypatch, tmp_path, queue)
    url = "/api/v1/projects/demo/generate/audition-video/"
    with client:
        resp = client.post(url + "v1", json={"prompt": "x", "video_model": "runware/minimax:4@1",
                                             "start_image": "storyboards/scene_E1S01.png",
                                             "director_call": _video_call()})
        image_call = client.post(url + "v2", json={"prompt": "x", "director_call": _call()})
    assert resp.status_code == 200, resp.text
    (call,) = queue.calls
    assert call["provider_id"] == "director" and call["payload"]["director_call"]["model_id"] == "minimax:4@1"
    assert "video_model_override" not in call["payload"] and buckets == []   # the studio's models aren't consulted
    assert image_call.status_code == 400 and image_call.json()["code"] == "director_call_invalid"
    assert "media" in image_call.json()["detail"] or "media" in image_call.text


# ---- video edits: input_video (a provider-side media reference) and reference pictures ----

_CLIP = "3f2a9c1e-5b7d-4e8f-9a01-23456789abcd"


def test_an_edit_needs_no_frames_and_carries_the_clip_and_references(tmp_path, monkeypatch):
    from tests.unit.lib.director_hook.test_director_hook import _video_call

    queue = _FakeQueue()
    client, _ = _video_client(monkeypatch, tmp_path, queue)
    url = "/api/v1/projects/demo/generate/audition-video/"
    with client:
        uuid_clip = client.post(url + "e1", json={"prompt": "make it snow", "input_video": _CLIP,
                                                  "reference_images": ["characters/Alice.png"],
                                                  "director_call": _video_call()})
        url_clip = client.post(url + "e2", json={"prompt": "x", "input_video": "https://media.example/c.mp4",
                                                 "director_call": _video_call()})
    assert uuid_clip.status_code == 200 and url_clip.status_code == 200, uuid_clip.text
    first, second = (call["payload"] for call in queue.calls)
    assert first["input_video"] == _CLIP and first["reference_images"] == ["characters/Alice.png"]
    assert "start_image" not in first and "duration_seconds" not in first
    assert second["input_video"] == "https://media.example/c.mp4" and "reference_images" not in second


def test_bad_clips_and_references_are_refused_before_queueing(tmp_path, monkeypatch):
    from tests.unit.lib.director_hook.test_director_hook import _video_call

    queue = _FakeQueue()
    client, _ = _video_client(monkeypatch, tmp_path, queue)
    url = "/api/v1/projects/demo/generate/audition-video/v1"
    call = _video_call()
    with client:
        refused = [
            client.post(url, json={"prompt": "x", "input_video": value, "director_call": call})
            for value in ("auditions/a.mp4", "http://media.example/c.mp4", "data:video/mp4;base64,AAAA",
                          "3f2a9c1e5b7d4e8f9a0123456789abcd", "https:// x")
        ]
        no_director = client.post(url, json={"prompt": "x", "input_video": _CLIP})
        bad_ref = client.post(url, json={"prompt": "x", "reference_images": ["../../etc/passwd"]})
        not_picture = client.post(url, json={"prompt": "x", "reference_images": ["notes.txt"]})
        too_many = client.post(url, json={"prompt": "x", "reference_images": ["characters/Alice.png"] * 17})
    for resp in refused:
        assert resp.status_code == 400 and resp.json()["code"] == "audition_reference_invalid", resp.text
        assert "input_video must be a media UUID or an https URL" in resp.text
    assert no_director.status_code == 400 and "director_call" in no_director.text
    for resp in (bad_ref, not_picture):
        assert resp.status_code == 400 and resp.json()["code"] == "audition_reference_invalid", resp.text
    assert too_many.status_code == 422
    assert queue.calls == []
