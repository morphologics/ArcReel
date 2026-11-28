"""Audition pictures (YouReel G27): request validation and enqueue of POST /projects/{name}/generate/audition/{id}.

试镜图（YouReel G27）：POST /projects/{name}/generate/audition/{id} 的请求校验与入队。"""

import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from lib.config.resolver import ConfigResolver, ProviderModel
from lib.project.resource_paths import resource_relative_path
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

    async def _resolve(self, project, payload, *, generation_type):
        lanes.append(generation_type)
        return ProviderModel(*resolved)

    monkeypatch.setattr(ConfigResolver, "resolve_image_backend", _resolve)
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
