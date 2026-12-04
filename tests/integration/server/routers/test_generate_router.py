import asyncio
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lib.artifacts.artifact_activation import ArtifactKey, register_current_artifact_if_provable
from lib.i18n import _ as i18n_message
from lib.project.project_schema import CURRENT_PROJECT_SCHEMA_VERSION
from server.auth import CurrentUserInfo, get_current_user
from server.error_handlers import register_error_handlers
from server.routers import generate
from tests.auth_deps import AUTH_DEPENDENCIES
from tests.factories import make_display_names
from tests.fakes import use_generation_queue, use_image_admission_context, use_project_manager
from tests.integration.server.services.tasks.generation_tasks_support import FakeGenerator, fake_resolve_ctx
from tests.speech_contract_cases import SPEECH_CONTRACT_CASES, SpeechContractCase


class _FakeQueue:
    """Mock GenerationQueue that records enqueue calls."""

    def __init__(self):
        self.calls = []
        self.active_by_user: dict[str, list[dict[str, str]]] = {}
        self.active_queries: list[dict[str, object]] = []

    async def enqueue_task(self, **kwargs):
        self.calls.append(kwargs)
        return {"task_id": f"task-{len(self.calls)}", "deduped": False}

    async def get_active_tasks_for_resources(self, **kwargs):
        self.active_queries.append(kwargs)
        return self.active_by_user.get(str(kwargs.get("user_id")), [])


class _FakePM:
    def __init__(self, project_path: Path):
        self.project_path = project_path
        self.project = {
            # Production projects are always on the current schema, and scripts are always bound in the episodes ledger --
            # the artifact manifest is the single source for reading generated artifacts; missing either is not a real shape.
            "schema_version": CURRENT_PROJECT_SCHEMA_VERSION,
            "episodes": [{"episode": 1, "script_file": "episode_1.json"}],
            "generation_mode": "storyboard",
            "style": "Anime",
            "style_description": "cinematic",
            "content_mode": "narration",
            "characters": {
                "Alice": {
                    "character_sheet": "characters/Alice.png",
                    "reference_image": "characters/refs/Alice_ref.png",
                    "description": "hero",
                }
            },
            "scenes": {
                "祠堂": {
                    "scene_sheet": "scenes/祠堂.png",
                    "description": "scene",
                }
            },
            "props": {
                "玉佩": {
                    "prop_sheet": "props/玉佩.png",
                    "description": "prop",
                }
            },
            "products": {
                "保温杯": {
                    "product_sheet": "",
                    "brand": "",
                    "reference_images": ["products/refs/保温杯_1.jpg"],
                    "selling_points": [],
                    "description": "product",
                }
            },
        }
        self.script = {
            "episode": 1,
            "content_mode": "narration",
            "segments": [
                {
                    "segment_id": "E1S01",
                    "duration_seconds": 4,
                    "novel_text": "风吹过旷野。",
                    "image_prompt": {
                        "scene": "旷野",
                        "composition": {"shot_type": "medium", "lighting": "natural", "ambiance": "calm"},
                    },
                    "video_prompt": {},
                    "segment_break": False,
                    "characters_in_segment": [],
                    "scenes": [],
                    "props": [],
                    "generated_assets": {"storyboard_image": "storyboards/scene_E1S01.png"},
                },
                {
                    "segment_id": "E1S02",
                    "duration_seconds": 4,
                    "novel_text": "风吹过旷野。",
                    "image_prompt": {
                        "scene": "旷野",
                        "composition": {"shot_type": "medium", "lighting": "natural", "ambiance": "calm"},
                    },
                    "video_prompt": {},
                    "segment_break": False,
                    "characters_in_segment": ["Alice"],
                    "scenes": ["祠堂"],
                    "props": ["玉佩"],
                    "generated_assets": {"storyboard_image": "storyboards/scene_E1S02.png"},
                },
                {
                    "segment_id": "E1S03",
                    "duration_seconds": 4,
                    "novel_text": "风吹过旷野。",
                    "image_prompt": {
                        "scene": "旷野",
                        "composition": {"shot_type": "medium", "lighting": "natural", "ambiance": "calm"},
                    },
                    "video_prompt": {},
                    "segment_break": True,
                    "characters_in_segment": ["Alice"],
                    "scenes": ["祠堂"],
                    "props": ["玉佩"],
                    "generated_assets": {"storyboard_image": "storyboards/scene_E1S03.png"},
                },
            ],
        }

    def sync_disk(self):
        """Persist the in-memory project and script -- the artifact manifest compares against the real project on disk."""

        (self.project_path / "scripts").mkdir(parents=True, exist_ok=True)
        (self.project_path / "project.json").write_text(json.dumps(self.project), encoding="utf-8")
        (self.project_path / "scripts" / "episode_1.json").write_text(json.dumps(self.script), encoding="utf-8")

    def register_storyboards(self) -> None:
        """Register the persisted sheets and storyboard images into the artifact manifest in turn -- unregistered artifacts
        are not admitted to production.

        Sheets before storyboard images: a storyboard image's basis references sheets, and it does not hold when the
        referenced sheet is unregistered.
        """

        self.sync_disk()
        for asset_type, bucket in (("character", "characters"), ("scene", "scenes"), ("prop", "props")):
            for name in self.project.get(bucket) or {}:
                register_current_artifact_if_provable(self.project_path, ArtifactKey.asset_sheet(asset_type, name))
        for container in ("segments", "shots", "scenes", "units"):
            for item in self.script.get(container) or []:
                unit_id = item.get("segment_id") or item.get("shot_id") or item.get("scene_id") or item.get("unit_id")
                if unit_id:
                    register_current_artifact_if_provable(
                        self.project_path,
                        ArtifactKey.episode_storyboard(1, str(unit_id)),
                    )

    def load_project(self, project_name):
        self.sync_disk()
        return self.project

    def get_project_path(self, project_name):
        return self.project_path

    def load_script(self, project_name, script_file):
        self.sync_disk()
        return self.script


def _prepare_files(tmp_path: Path) -> Path:
    project_path = tmp_path / "projects" / "demo"
    for folder in ("storyboards", "characters/refs", "scenes", "props", "products/refs", "source", "scripts"):
        (project_path / folder).mkdir(parents=True, exist_ok=True)

    (project_path / "characters" / "refs" / "Alice_ref.png").write_bytes(b"png")
    (project_path / "products" / "refs" / "保温杯_1.jpg").write_bytes(b"jpg")

    for segment_id in ("E1S01", "E1S02", "E1S03"):
        (project_path / "storyboards" / f"scene_{segment_id}.png").write_bytes(b"png")
    (project_path / "characters" / "Alice.png").write_bytes(b"png")
    (project_path / "scenes" / "祠堂.png").write_bytes(b"png")
    (project_path / "props" / "玉佩.png").write_bytes(b"png")
    return project_path


async def _noop_bucket_precheck(project, generation_type):
    return None


def _client(monkeypatch, fake_pm, fake_queue, *, register_storyboards=True, user_id="default"):
    if register_storyboards:
        fake_pm.register_storyboards()
    else:
        fake_pm.sync_disk()
    use_project_manager(monkeypatch, fake_pm)
    monkeypatch.setattr("lib.generation.generation_queue.get_generation_queue", lambda: fake_queue)
    use_generation_queue(monkeypatch, fake_queue)
    # The video bucket pre-check needs the DB (system_settings); router unit tests have no DB, the capability gate
    # behavior is covered by test_config_resolver / test_validators_video_bucket; here we only keep the happy path open
    monkeypatch.setattr(generate, "require_video_bucket_capability", _noop_bucket_precheck)
    # Same for the audio switch pre-check; its behavior is covered by test_validators_audio_switch
    monkeypatch.setattr(generate, "require_audio_switch_supported", _noop_bucket_precheck)

    app = FastAPI()
    register_error_handlers(app)
    app.dependency_overrides[get_current_user] = lambda: CurrentUserInfo(id=user_id, sub="testuser", role="admin")
    app.include_router(generate.router, prefix="/api/v1", dependencies=AUTH_DEPENDENCIES)
    # raise_server_exceptions=False: after the app-level Exception handler builds the 500 response, Starlette re-raises,
    # and the default config would throw it into the test instead of returning the response
    return TestClient(app, raise_server_exceptions=False)


class TestGenerateRouter:
    def test_storyboard_enqueue_success(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            sb = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S02",
                json={
                    "script_file": "episode_1.json",
                    "prompt": {
                        "scene": "雨夜",
                        "composition": {"shot_type": "Medium Shot", "lighting": "暖光", "ambiance": "薄雾"},
                    },
                },
            )
            assert sb.status_code == 200
            body = sb.json()
            assert body["success"] is True
            assert body["task_id"] == "task-1"
            assert "message" in body

            # Verify enqueue was called correctly
            call = fake_queue.calls[0]
            assert call["project_name"] == "demo"
            assert call["task_type"] == "storyboard"
            assert call["media_type"] == "image"
            assert call["resource_id"] == "E1S02"
            assert call["source"] == "webui"

    @pytest.mark.parametrize(
        ("route", "payload", "excess"),
        [
            ("storyboard/E1S01", {"script_file": "episode_1.json", "prompt": "雨夜"}, "Alice"),
            ("product/保温杯", None, "保温杯"),
            ("character/Alice/derivatives/winter", None, "Alice"),
        ],
    )
    def test_single_image_generation_exposes_limit_diagnostic(self, tmp_path, monkeypatch, route, payload, excess):
        fake_pm = _FakePM(_prepare_files(tmp_path))
        fake_pm.project["characters"]["Alice"]["derivatives"] = {"winter": {"description": "Winter coat"}}
        fake_pm.script["segments"][0]["characters_in_segment"] = ["Alice"]
        use_image_admission_context(
            monkeypatch,
            fake_resolve_ctx(FakeGenerator(), image_max_reference_images=0),
        )
        fake_queue = _FakeQueue()
        with _client(monkeypatch, fake_pm, fake_queue) as client:
            result = client.post(f"/api/v1/projects/demo/generate/{route}", json=payload)

        assert result.status_code == 400, result.text
        assert result.json()["detail"] == i18n_message(
            "image_reference_images_exceeded", model="GPT Image 2", count=1, limit=0, names=excess
        )
        assert result.json()["diagnostic"] == {
            "code": "image_reference_images_exceeded",
            "params": {"model": "gpt-image-2", "count": 1, "limit": 0, "names": excess},
        }
        assert fake_queue.calls == []

    @pytest.mark.parametrize("previous_state", ["active-pending", "available"])
    def test_storyboard_counts_active_or_available_previous_image_against_limit(
        self, tmp_path, monkeypatch, previous_state
    ):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        first, target, _ = fake_pm.script["segments"]
        target["products_in_shot"] = ["保温杯"]
        fake_queue = _FakeQueue()
        if previous_state == "active-pending":
            first["generated_assets"] = {}
            (project_path / "storyboards" / "scene_E1S01.png").unlink()
            fake_queue.active_by_user["default"] = [{"task_id": "prev-1", "resource_id": "E1S01", "status": "running"}]
        use_image_admission_context(monkeypatch, fake_resolve_ctx(FakeGenerator(), image_max_reference_images=4))
        with _client(monkeypatch, fake_pm, fake_queue) as client:
            response = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S02",
                json={"script_file": "episode_1.json", "prompt": "雨夜"},
            )

        assert response.status_code == 400, response.text
        assert response.json()["diagnostic"] == {
            "code": "image_reference_images_exceeded",
            "params": {
                "model": "gpt-image-2",
                "count": 5,
                "limit": 4,
                "names": "E1S01",
                "previous_storyboard": "E1S01",
            },
        }
        assert fake_queue.calls == []
        assert fake_queue.active_queries == [
            {
                "project_name": "demo",
                "task_type": "storyboard",
                "resource_ids": ["E1S01"],
                "script_file": "episode_1.json",
                "user_id": "default",
            }
        ]

    @pytest.mark.parametrize(
        "previous",
        ["first-shot", "chapter-break", "previous-idle", "available-no-double-count", "shared-path-no-double-count"],
    )
    def test_storyboard_admits_four_planned_references(self, tmp_path, monkeypatch, previous):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        first, target, _ = fake_pm.script["segments"]
        fake_queue = _FakeQueue()
        segment_id = "E1S02"
        if previous == "first-shot":
            segment_id = "E1S01"
            first["characters_in_segment"] = ["Alice"]
            first["scenes"] = ["祠堂"]
            first["props"] = ["玉佩"]
            first["products_in_shot"] = ["保温杯"]
        elif previous == "chapter-break":
            target["products_in_shot"] = ["保温杯"]
            target["segment_break"] = True
            fake_queue.active_by_user["default"] = [{"task_id": "prev-1", "resource_id": "E1S01", "status": "queued"}]
        elif previous == "previous-idle":
            target["products_in_shot"] = ["保温杯"]
            first["generated_assets"] = {}
            (project_path / "storyboards" / "scene_E1S01.png").unlink()
        elif previous == "available-no-double-count":
            target["products_in_shot"] = ["保温杯"]
            target["props"] = []
            fake_queue.active_by_user["default"] = [
                {"task_id": "prev-regen", "resource_id": "E1S01", "status": "running"}
            ]
        elif previous == "shared-path-no-double-count":
            target["products_in_shot"] = ["保温杯"]
            first["generated_assets"] = {}
            fake_pm.project["products"]["保温杯"]["reference_images"] = ["storyboards/scene_E1S01.png"]
            fake_queue.active_by_user["default"] = [
                {"task_id": "prev-regen", "resource_id": "E1S01", "status": "running"}
            ]
        use_image_admission_context(monkeypatch, fake_resolve_ctx(FakeGenerator(), image_max_reference_images=4))
        with _client(monkeypatch, fake_pm, fake_queue) as client:
            response = client.post(
                f"/api/v1/projects/demo/generate/storyboard/{segment_id}",
                json={"script_file": "episode_1.json", "prompt": "雨夜"},
            )

        assert response.status_code == 200, response.text
        assert response.json()["task_id"] == "task-1"
        assert [call["resource_id"] for call in fake_queue.calls] == [segment_id]

    def test_storyboard_reloads_script_when_previous_finishes_before_queue_probe(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)

        class _SnapshotPM(_FakePM):
            def load_script(self, project_name, script_file):
                return json.loads(json.dumps(super().load_script(project_name, script_file)))

        fake_pm = _SnapshotPM(project_path)
        first, target, _ = fake_pm.script["segments"]
        first["generated_assets"] = {}
        target["products_in_shot"] = ["保温杯"]
        previous_path = project_path / "storyboards" / "scene_E1S01.png"
        previous_path.unlink()

        class _CommitDuringProbeQueue(_FakeQueue):
            async def get_active_tasks_for_resources(self, **kwargs):
                def _commit_previous():
                    previous_path.write_bytes(b"png")
                    first["generated_assets"] = {"storyboard_image": "storyboards/scene_E1S01.png"}
                    fake_pm.register_storyboards()

                await asyncio.to_thread(_commit_previous)
                return await super().get_active_tasks_for_resources(**kwargs)

        fake_queue = _CommitDuringProbeQueue()
        use_image_admission_context(monkeypatch, fake_resolve_ctx(FakeGenerator(), image_max_reference_images=4))
        with _client(monkeypatch, fake_pm, fake_queue) as client:
            response = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S02",
                json={"script_file": "episode_1.json", "prompt": "雨夜"},
            )

        assert response.status_code == 400, response.text
        assert response.json()["diagnostic"] == {
            "code": "image_reference_images_exceeded",
            "params": {
                "model": "gpt-image-2",
                "count": 5,
                "limit": 4,
                "names": "E1S01",
                "previous_storyboard": "E1S01",
            },
        }
        assert fake_queue.calls == []

    def test_storyboard_refuses_a_pending_image_prompt_before_enqueue(self, tmp_path, monkeypatch):
        """The shot's image_prompt in the final script is not filled in yet (None): the single endpoint returns 409 and does
        not enqueue.
        """
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.script["segments"][1]["image_prompt"] = None
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            response = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S02",
                json={"script_file": "episode_1.json", "prompt": "请求体里带的提示词不算数"},
            )
            assert response.status_code == 409
            assert "未命名集 · S02" in str(response.json()["detail"])
            assert fake_queue.calls == []

    def test_video_refuses_a_pending_video_prompt_before_enqueue(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.script["segments"][0]["video_prompt"] = None
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            response = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "duration_seconds": 5, "prompt": "跑"},
            )
            assert response.status_code == 409
            assert "未命名集 · S01" in str(response.json()["detail"])
            assert fake_queue.calls == []

    def test_video_refuses_pending_authoring_even_when_video_prompt_is_non_empty(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.script["segments"][0]["video_prompt"] = "碰巧非空的视频提示词"
        fake_pm.script["segments"][0]["pending_authoring"] = True
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            response = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "duration_seconds": 5, "prompt": "跑"},
            )
            assert response.status_code == 409
            assert "第 1 集 · S01" in str(response.json()["detail"])
            assert fake_queue.calls == []

    def test_video_enqueue_success(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            video = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={
                    "script_file": "episode_1.json",
                    "duration_seconds": 5,
                    "prompt": {
                        "action": "奔跑",
                        "camera_motion": "Static",
                        "ambiance_audio": "雨声",
                    },
                },
            )
            assert video.status_code == 200
            body = video.json()
            assert body["success"] is True
            assert body["task_id"] == "task-1"

            call = fake_queue.calls[0]
            assert call["task_type"] == "video"
            assert call["media_type"] == "video"
            assert call["payload"]["duration_seconds"] == 5

    def test_video_payload_is_identical_for_tts_and_post_production_projects(self, tmp_path, monkeypatch):
        """The project's narration delivery does not take part in the video request: the enqueued request duration and
        request facts come only from the request and the script.
        """
        payloads = []
        for index, narration in enumerate(
            (
                {"narration_delivery": "post_production"},
                {
                    "narration_delivery": "use_tts",
                    "audio_backend": "dashscope/qwen3-tts-flash",
                    "narration_voice": "Cherry",
                },
            )
        ):
            project_path = _prepare_files(tmp_path / str(index))
            fake_pm = _FakePM(project_path)
            fake_pm.project.update(narration)
            fake_queue = _FakeQueue()
            client = _client(monkeypatch, fake_pm, fake_queue)
            with client:
                response = client.post(
                    "/api/v1/projects/demo/generate/video/E1S01",
                    json={"script_file": "episode_1.json", "duration_seconds": 5, "prompt": "跑"},
                )
            assert response.status_code == 200, response.text
            assert "narration_delivery" not in response.json()
            payloads.append(fake_queue.calls[0]["payload"])

        post_production, use_tts = payloads
        assert use_tts == post_production
        assert use_tts["duration_seconds"] == 5
        assert "narration_delivery_options" not in use_tts

    @pytest.mark.parametrize("delivery", ["post_production", "use_tts"])
    def test_video_rejects_the_retired_narration_delivery_field(self, tmp_path, monkeypatch, delivery):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            response = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "跑", "narration_delivery": delivery},
            )

        assert response.status_code == 422, response.text
        assert [(item["type"], item["loc"][-1]) for item in response.json()["detail"]] == [
            ("extra_forbidden", "narration_delivery")
        ]
        assert fake_queue.calls == []

    def test_legacy_drama_dialogue_can_enqueue_single_video(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["content_mode"] = "drama"
        fake_pm.script = {
            "episode": 1,
            "content_mode": "drama",
            "scenes": [
                {
                    "scene_id": "E1S01",
                    "image_prompt": {
                        "scene": "旷野",
                        "composition": {"shot_type": "medium", "lighting": "natural", "ambiance": "calm"},
                    },
                    "video_prompt": {
                        "action": "阿离转身",
                        "camera_motion": "Static",
                        "ambiance_audio": "风声",
                        "dialogue": [{"speaker": "Alice", "line": "跟紧我。"}],
                    },
                    "voiceover": [],
                    "generated_assets": {"storyboard_image": "storyboards/scene_E1S01.png"},
                }
            ],
        }
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            response = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "阿离转身"},
            )

        assert response.status_code == 200, response.text
        assert len(fake_queue.calls) == 1

    def test_speech_free_legacy_drama_can_enqueue_single_video(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["content_mode"] = "drama"
        fake_pm.script = {
            "episode": 1,
            "content_mode": "drama",
            "scenes": [
                {
                    "scene_id": "E1S01",
                    "image_prompt": {
                        "scene": "旷野",
                        "composition": {"shot_type": "medium", "lighting": "natural", "ambiance": "calm"},
                    },
                    "video_prompt": {
                        "action": "阿离转身",
                        "camera_motion": "Static",
                        "ambiance_audio": "风声",
                    },
                    "generated_assets": {"storyboard_image": "storyboards/scene_E1S01.png"},
                }
            ],
        }
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            response = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "阿离转身"},
            )

        assert response.status_code == 200, response.text
        assert len(fake_queue.calls) == 1

    def test_legacy_narration_string_prompt_can_enqueue_single_video(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.script["segments"][0]["video_prompt"] = "Slow pan across the field"
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            response = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "Slow pan across the field"},
            )

        assert response.status_code == 200, response.text
        assert len(fake_queue.calls) == 1

    @pytest.mark.parametrize(
        ("content_mode", "root", "id_field", "narrator_field"),
        [
            ("narration", "segments", "segment_id", "novel_text"),
            ("ad", "shots", "shot_id", "voiceover_text"),
        ],
    )
    def test_narrator_video_request_admits_the_saved_unit_not_the_request_prompt(
        self, tmp_path, monkeypatch, content_mode, root, id_field, narrator_field
    ):
        """The worker executes the on-disk video_prompt: when the on-disk unit has only narration, character dialogue in the
        request prompt does not block the enqueue.
        """
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["content_mode"] = content_mode
        fake_pm.script = {
            "episode": 1,
            "content_mode": content_mode,
            root: [
                {
                    id_field: "E1S01",
                    narrator_field: "风吹过旷野。",
                    "image_prompt": {
                        "scene": "旷野",
                        "composition": {"shot_type": "medium", "lighting": "natural", "ambiance": "calm"},
                    },
                    "video_prompt": {"action": "风吹草动", "camera_motion": "Static"},
                    "generated_assets": {"storyboard_image": "storyboards/scene_E1S01.png"},
                }
            ],
        }
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            response = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={
                    "script_file": "episode_1.json",
                    "prompt": {
                        "action": "阿离回头",
                        "camera_motion": "Static",
                        "dialogue": [{"speaker": "阿离", "line": "快走。"}],
                    },
                },
            )

        assert response.status_code == 200, response.text
        assert len(fake_queue.calls) == 1

    @pytest.mark.parametrize(
        "case",
        [case for case in SPEECH_CONTRACT_CASES if case.generation_mode == "storyboard"],
        ids=lambda case: case.route_id,
    )
    def test_three_storyboard_web_video_entries_return_structured_speech_admission_without_enqueuing(
        self, tmp_path, monkeypatch, case: SpeechContractCase
    ):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project.update({"content_mode": case.content_mode, "generation_mode": "storyboard"})
        fake_pm.script = case.script()
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            response = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "奔跑"},
            )

        assert response.status_code == 409
        detail = response.json()["detail"]
        problem = detail["problems"][0]
        assert detail["allowed"] is False
        assert detail["unit_id"] == "E1S01"
        assert problem["code"] == "mixed_speech"
        assert [tuple(location["path"]) for location in problem["locations"]] == list(case.expected_locations)
        assert problem["reason"] == "character_and_narrator_mixed"
        assert problem["action"] == "replan_unit"
        assert fake_queue.calls == []

    def test_video_enqueue_bucket_capability_error_returns_400(self, tmp_path, monkeypatch):
        """i2v bucket pre-check fails (e.g. the default model lacks first-frame capability) -> the submit entry returns 400 +
        fix guidance and does not enqueue.
        """
        from lib.infra.api_errors import BadRequestError

        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        async def _reject(project, generation_type):
            assert generation_type == "i2v"
            raise BadRequestError("video_capability_missing_i2v", provider="dashscope", model="happyhorse-1.0-r2v")

        monkeypatch.setattr(generate, "require_video_bucket_capability", _reject)

        with client:
            res = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )
        assert res.status_code == 400
        assert res.json()["detail"] == i18n_message(
            "video_capability_missing_i2v",
            **make_display_names().apply({"provider": "dashscope", "model": "happyhorse-1.0-r2v"}),
        )
        assert fake_queue.calls == []

    @pytest.mark.parametrize("delivery", ["post_production", "use_tts"])
    def test_video_enqueue_rejected_when_audio_switch_unsupported(self, tmp_path, monkeypatch, delivery):
        """An always-with-sound model meets an "audio off" config -> the submit entry returns 400 and does not enqueue (silent
        trimming must not run carrying an impossible intent).

        The project's narration delivery does not change this gate: both kinds of project go through the same pre-check.
        """
        from lib.infra.api_errors import BadRequestError

        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project.update(
            {
                "video_provider_i2v": "dashscope/wan2.7-i2v",
                "video_generate_audio": False,
                "narration_delivery": delivery,
            }
        )
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        async def _reject(_project, _generation_type):
            raise BadRequestError("video_audio_switch_not_supported", provider="dashscope", model="wan2.7-i2v")

        monkeypatch.setattr(generate, "require_audio_switch_supported", _reject)

        with client:
            res = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )
        assert res.status_code == 400
        assert res.json()["detail"] == i18n_message(
            "video_audio_switch_not_supported",
            **make_display_names().apply({"provider": "dashscope", "model": "wan2.7-i2v"}),
        )
        assert fake_queue.calls == []

    def test_video_enqueue_grid_mode_uses_first_frame(self, tmp_path, monkeypatch):
        """Grid mode: storyboard writes _first.png and records it in generated_assets; the route should recognize that path."""
        project_path = _prepare_files(tmp_path)
        (project_path / "storyboards" / "scene_E1S02_first.png").write_bytes(b"png")

        fake_pm = _FakePM(project_path)
        fake_pm.script["segments"][1]["generated_assets"] = {"storyboard_image": "storyboards/scene_E1S02_first.png"}
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            video = client.post(
                "/api/v1/projects/demo/generate/video/E1S02",
                json={
                    "script_file": "episode_1.json",
                    "prompt": "宫格切片后的动作",
                },
            )
            assert video.status_code == 200, video.text
            assert video.json()["success"] is True

    def test_video_generated_assets_non_dict_is_refused_without_attribute_error(self, tmp_path, monkeypatch):
        """When the generated_assets container itself is corrupted by an external edit into a non-dict (e.g. list), refuse as
        "no registered storyboard image" rather than raising an uncaught AttributeError (dirty non-dict data has no
        .get()).
        """
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.script["segments"][0]["generated_assets"] = ["bad"]
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            video = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )
            assert video.status_code == 400, video.text
            assert video.json()["detail"] == i18n_message("generate_storyboard_first", segment_id="未命名集 · S01")
            assert fake_queue.calls == []

    def test_video_does_not_infer_storyboard_from_same_name_file(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.script["segments"][0]["generated_assets"] = {}
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            video = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )

        assert video.status_code == 400, video.text
        assert video.json()["detail"] == i18n_message("generate_storyboard_first", segment_id="未命名集 · S01")
        assert fake_queue.calls == []

    def test_storyboard_rejects_an_unbound_script_before_enqueue(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["episodes"] = []
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            response = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )

        assert response.status_code == 400, response.text
        assert response.json()["detail"] == i18n_message("invalid_script_file", name="「未命名集」的剧本")
        assert fake_queue.calls == []

    def test_video_reports_an_unbound_script_before_storyboard_validation(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["episodes"] = []
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            response = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )

        assert response.status_code == 400, response.text
        assert response.json()["detail"] == i18n_message("invalid_script_file", name="「未命名集」的剧本")
        assert fake_queue.calls == []

    def test_video_rejects_an_explicit_but_unregistered_storyboard(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_queue = _FakeQueue()
        # The storyboard image is on disk but not in the artifact manifest -- admission is based on manifest registration.
        client = _client(monkeypatch, fake_pm, fake_queue, register_storyboards=False)

        with client:
            response = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )

        assert response.status_code == 400
        assert response.json()["detail"] == i18n_message("generate_storyboard_first", segment_id="未命名集 · S01")
        assert fake_queue.calls == []

    def test_video_invalid_end_frame_has_its_own_error_message(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.script["segments"][0]["generated_assets"] = {"storyboard_image": "storyboards/scene_E1S01.png"}
        fake_pm.script["segments"][0]["end_frame_image"] = "end_frames/scene_E1S01.png"
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            response = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )

        assert response.status_code == 400
        assert response.json()["detail"] == i18n_message("invalid_end_frame_image_path", segment_id="未命名集 · S01")
        assert fake_queue.calls == []

    def test_video_storyboard_image_non_string_returns_400(self, tmp_path, monkeypatch):
        """When storyboard_image is dirty data in the script JSON (non-string) it should fail readably with 400, rather than
        let `project_path / storyboard_rel` raise an unhandled TypeError and become 500.
        """
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.script["segments"][0]["generated_assets"] = {"storyboard_image": 123}
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            video = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )
            assert video.status_code == 400, video.text
            assert video.json()["detail"] == i18n_message("invalid_storyboard_image_path", segment_id="未命名集 · S01")
            assert fake_queue.calls == []

    def test_video_storyboard_image_absolute_path_returns_400(self, tmp_path, monkeypatch):
        """When storyboard_image is an absolute path it should fail readably with 400, not reference files outside the project."""
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.script["segments"][0]["generated_assets"] = {"storyboard_image": "/etc/passwd"}
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            video = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )
            assert video.status_code == 400, video.text
            assert video.json()["detail"] == i18n_message("invalid_storyboard_image_path", segment_id="未命名集 · S01")
            assert fake_queue.calls == []

    def test_video_storyboard_image_path_traversal_returns_400(self, tmp_path, monkeypatch):
        """When storyboard_image contains `..` escaping the project directory it should fail readably with 400, not reference
        files outside the project.
        """
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.script["segments"][0]["generated_assets"] = {"storyboard_image": "../../outside.png"}
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            video = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )
            assert video.status_code == 400, video.text
            assert video.json()["detail"] == i18n_message("invalid_storyboard_image_path", segment_id="未命名集 · S01")
            assert fake_queue.calls == []

    def test_video_dirty_script_fail_fast_400(self, tmp_path, monkeypatch):
        """With a dirty script (shot array key corrupted), /generate/video should fail with 4xx at the router layer, rather
        than silently take the default storyboard path and keep enqueueing -- the latter would show the user "submitted
        successfully" first, then fail only when the worker parses the script, breaking the submit-execute expectation.

        This test keeps the default `storyboards/scene_E1S01.png` present (otherwise the "generate the storyboard image
        first" branch at line 192 would block it and the surprise path could not be exposed).
        """
        from lib.script.script_editor import ScriptEditError

        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)

        def _raise_dirty(*args, **kwargs):
            raise ScriptEditError("segments must be a list, got NoneType")

        fake_pm.load_script = _raise_dirty
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            video = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={
                    "script_file": "episode_1.json",
                    "duration_seconds": 5,
                    "prompt": "fail fast",
                },
            )
            assert video.status_code == 400, video.text
            # detail goes through i18n and does not expose the internal str(e) directly
            assert (
                "segments" not in video.json()["detail"]
                or "script" in video.json()["detail"].lower()
                or "kịch bản" in video.json()["detail"]
                or "损坏" in video.json()["detail"]
            )
            # Task not enqueued
            assert fake_queue.calls == []

    def test_video_missing_script_fail_fast_404(self, tmp_path, monkeypatch):
        """When the script file is missing (FileNotFoundError), /generate/video should fail fast with 404, rather than
        silently take the default storyboard path and keep enqueueing -- the latter would show the user "submitted
        successfully" first, then fail only when the worker parses the script, breaking the submit-execute expectation.

        This test keeps the default `storyboards/scene_E1S01.png` present (a leftover from old grid projects), verifying
        that even when the default file happens to exist, a missing script is not quietly let through.
        """
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        missing_script_path = project_path / "scripts" / "episode_1.json"

        def _raise_missing(*args, **kwargs):
            raise FileNotFoundError(f"剧本文件不存在: {missing_script_path}")

        fake_pm.load_script = _raise_missing
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            video = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={
                    "script_file": "episode_1.json",
                    "duration_seconds": 5,
                    "prompt": "fail fast",
                },
            )
            assert video.status_code == 404, video.text
            assert str(missing_script_path) not in video.text
            # Task not enqueued
            assert fake_queue.calls == []

    def test_video_missing_segment_404(self, tmp_path, monkeypatch):
        """When segment_id does not exist in the script at all, /generate/video should return 404 rather than quietly take the
        default storyboard path -- even if the default file happens to exist (e.g. a name collision with old data), a
        nonexistent segment must not be treated as passing validation and enqueued.
        """
        project_path = _prepare_files(tmp_path)
        # The default path happens to exist: it collides with the default file name of a nonexistent segment
        (project_path / "storyboards" / "scene_E1S99.png").write_bytes(b"png")
        fake_pm = _FakePM(project_path)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            video = client.post(
                "/api/v1/projects/demo/generate/video/E1S99",
                json={
                    "script_file": "episode_1.json",
                    "duration_seconds": 5,
                    "prompt": "fail fast",
                },
            )
            assert video.status_code == 404, video.text
            # Task not enqueued
            assert fake_queue.calls == []

    def test_character_enqueue_success(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            character = client.post(
                "/api/v1/projects/demo/generate/character/Alice",
            )
            assert character.status_code == 200
            body = character.json()
            assert body["success"] is True
            assert body["task_id"] == "task-1"

            call = fake_queue.calls[0]
            assert call["task_type"] == "character"
            assert call["media_type"] == "image"
            assert call["resource_id"] == "Alice"
            # The description comes only from the stored entry; the enqueue carries no prompt snapshot.
            assert call["payload"] == {}

    @pytest.mark.parametrize(
        ("path", "bucket", "name"),
        [
            ("character/Alice", "characters", "Alice"),
            ("scene/祠堂", "scenes", "祠堂"),
            ("prop/玉佩", "props", "玉佩"),
            ("product/保温杯", "products", "保温杯"),
        ],
    )
    def test_asset_without_a_stored_description_is_refused_before_enqueue(
        self, tmp_path, monkeypatch, path, bucket, name
    ):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project[bucket][name]["description"] = "  "
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            resp = client.post(f"/api/v1/projects/demo/generate/{path}", headers={"Accept-Language": "zh"})

        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"] == f"资产「{name}」还没有填写描述，无法生成资产图"
        assert fake_queue.calls == []

    def test_character_enqueue_resolves_nfd_registered_key(self, tmp_path, monkeypatch):
        """The path parameter and the bucket key can differ in form: after the registration gate normalizes to NFC,
        generation must still be startable with the NFD original, and the enqueued resource_id uses the real persisted key,
        not a newly invented encoding.
        """
        import unicodedata

        name_nfc = unicodedata.normalize("NFC", "Hiếu")
        name_nfd = unicodedata.normalize("NFD", "Hiếu")

        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["characters"] = {name_nfd: {"description": "存量 NFD 角色"}}
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            resp = client.post(
                f"/api/v1/projects/demo/generate/character/{name_nfc}",
            )
            assert resp.status_code == 200, resp.text
            assert fake_queue.calls[0]["resource_id"] == name_nfd

    def test_scene_enqueue_success(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            scene = client.post(
                "/api/v1/projects/demo/generate/scene/祠堂",
            )
            assert scene.status_code == 200
            body = scene.json()
            assert body["success"] is True
            assert body["task_id"] == "task-1"

            call = fake_queue.calls[0]
            assert call["task_type"] == "scene"
            assert call["media_type"] == "image"
            assert call["resource_id"] == "祠堂"

    def test_prop_enqueue_success(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            prop = client.post(
                "/api/v1/projects/demo/generate/prop/玉佩",
            )
            assert prop.status_code == 200
            body = prop.json()
            assert body["success"] is True
            assert body["task_id"] == "task-1"

            call = fake_queue.calls[0]
            assert call["task_type"] == "prop"
            assert call["media_type"] == "image"
            assert call["resource_id"] == "玉佩"

    def test_product_enqueue_success(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            product = client.post(
                "/api/v1/projects/demo/generate/product/保温杯",
            )
            assert product.status_code == 200
            body = product.json()
            assert body["success"] is True

            call = fake_queue.calls[0]
            assert call["task_type"] == "product"
            assert call["media_type"] == "image"
            assert call["resource_id"] == "保温杯"

    def test_product_enqueue_unknown_product_404(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/product/不存在",
            )
            assert resp.status_code == 404
            assert fake_queue.calls == []

    def test_error_paths(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            # Bad storyboard prompt (structured but missing scene)
            bad_prompt = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S02",
                json={"script_file": "episode_1.json", "prompt": {"composition": {}}},
            )
            assert bad_prompt.status_code == 400

            # Nonexistent segment
            not_found = client.post(
                "/api/v1/projects/demo/generate/storyboard/MISSING",
                json={"script_file": "episode_1.json", "prompt": "test"},
            )
            assert not_found.status_code == 404

            # Video without storyboard
            (project_path / "storyboards" / "scene_E1S01.png").unlink()
            no_storyboard = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "text"},
            )
            assert no_storyboard.status_code == 400

            # Bad video prompt
            bad_video_prompt = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": {"action": ""}},
            )
            assert bad_video_prompt.status_code in (400, 500)

            # Empty string prompt for storyboard route (segment exists, prompt is empty str)
            empty_storyboard_prompt = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S02",
                json={"script_file": "episode_1.json", "prompt": ""},
            )
            assert empty_storyboard_prompt.status_code == 400

            # Whitespace-only string prompt for video route — ensure storyboard exists first
            # so we hit the prompt check, not the missing-storyboard check
            (project_path / "storyboards" / "scene_E1S02.png").write_bytes(b"png")
            empty_video_prompt = client.post(
                "/api/v1/projects/demo/generate/video/E1S02",
                json={"script_file": "episode_1.json", "prompt": "   "},
            )
            assert empty_video_prompt.status_code == 400

            # Missing character
            fake_pm.project["characters"] = {}
            missing_char = client.post(
                "/api/v1/projects/demo/generate/character/Alice",
            )
            assert missing_char.status_code == 404

            # Missing scene
            fake_pm.project["scenes"] = {}
            missing_scene = client.post(
                "/api/v1/projects/demo/generate/scene/祠堂",
            )
            assert missing_scene.status_code == 404

            # Missing prop
            fake_pm.project["props"] = {}
            missing_prop = client.post(
                "/api/v1/projects/demo/generate/prop/玉佩",
            )
            assert missing_prop.status_code == 404


class TestUnexpectedErrorMapsTo500:
    """Unexpected exception -> generic 500 without leaking internal exception details.

    Each endpoint calls get_project_manager() first (storyboard/video/tts inside _sync, character/scene/prop/product
    inside _sync of _enqueue_asset_generation); monkeypatch it to raise RuntimeError. RuntimeError bypasses dedicated
    handlers like FileNotFoundError/ScriptEditError and lands in the app-level Exception handler; assert 500 and that
    the sentinel string does not appear in the response body.
    """

    def _client_with_leak(self, monkeypatch, sentinel: str) -> TestClient:
        def _boom():
            raise RuntimeError(sentinel)

        monkeypatch.setattr(generate, "get_project_manager", _boom)
        app = FastAPI()
        register_error_handlers(app)
        app.dependency_overrides[get_current_user] = lambda: CurrentUserInfo(id="default", sub="testuser", role="admin")
        app.include_router(generate.router, prefix="/api/v1", dependencies=AUTH_DEPENDENCIES)
        return TestClient(app, raise_server_exceptions=False)

    def test_storyboard_unexpected_error_maps_to_500(self, monkeypatch):
        client = self._client_with_leak(monkeypatch, "LEAK_storyboard")
        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )
            assert resp.status_code == 500
            assert "LEAK_storyboard" not in resp.text

    def test_video_unexpected_error_maps_to_500(self, monkeypatch):
        client = self._client_with_leak(monkeypatch, "LEAK_video")
        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )
            assert resp.status_code == 500
            assert "LEAK_video" not in resp.text

    def test_tts_segment_unexpected_error_maps_to_500(self, monkeypatch):
        client = self._client_with_leak(monkeypatch, "LEAK_tts_segment")
        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/tts/E1S01",
                json={"script_file": "episode_1.json"},
            )
            assert resp.status_code == 500
            assert "LEAK_tts_segment" not in resp.text

    def test_tts_batch_unexpected_error_maps_to_500(self, monkeypatch):
        client = self._client_with_leak(monkeypatch, "LEAK_tts_batch")
        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/tts",
                json={"script_file": "episode_1.json"},
            )
            assert resp.status_code == 500
            assert "LEAK_tts_batch" not in resp.text

    def test_character_unexpected_error_maps_to_500(self, monkeypatch):
        client = self._client_with_leak(monkeypatch, "LEAK_character")
        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/character/Alice",
            )
            assert resp.status_code == 500
            assert "LEAK_character" not in resp.text

    def test_scene_unexpected_error_maps_to_500(self, monkeypatch):
        client = self._client_with_leak(monkeypatch, "LEAK_scene")
        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/scene/祠堂",
            )
            assert resp.status_code == 500
            assert "LEAK_scene" not in resp.text

    def test_prop_unexpected_error_maps_to_500(self, monkeypatch):
        client = self._client_with_leak(monkeypatch, "LEAK_prop")
        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/prop/玉佩",
            )
            assert resp.status_code == 500
            assert "LEAK_prop" not in resp.text

    def test_product_unexpected_error_maps_to_500(self, monkeypatch):
        client = self._client_with_leak(monkeypatch, "LEAK_product")
        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/product/保温杯",
            )
            assert resp.status_code == 500
            assert "LEAK_product" not in resp.text


class TestVideoRouteGate:
    """Per-item video generation endpoints are routed by the project generation mode: reference-to-video is rejected at
    the submit entry.
    """

    def _reference_pm(self, project_path: Path, *, storyboard_script: bool = False) -> _FakePM:
        """Reference-to-video project.

        When ``storyboard_script`` is true, keep ``_FakePM``'s storyboard-family default script, simulating a legacy script
        and storyboard image artifacts that do not match the current generation mode.
        """
        fake_pm = _FakePM(project_path)
        fake_pm.project["generation_mode"] = "reference_video"
        if not storyboard_script:
            fake_pm.script = {
                "episode": 1,
                "content_mode": "narration",
                "video_units": [{"unit_id": "E1U01", "prompt": "镜头1：奔跑"}],
            }
        return fake_pm

    def test_reference_route_rejected_with_route_guidance(self, tmp_path, monkeypatch):
        """Reference-to-video: reject and guide to the reference-to-video flow, not "generate the storyboard image first"."""
        project_path = _prepare_files(tmp_path)
        fake_pm = self._reference_pm(project_path)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/video/E1U01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )
        assert resp.status_code == 409
        assert resp.json()["detail"] == i18n_message("video_route_is_reference_video")
        assert fake_queue.calls == []

    def test_reference_route_rejected_even_with_leftover_storyboard(self, tmp_path, monkeypatch):
        """Leftover storyboard images do not change the decision: the generation mode takes project.json as the single source
        of truth, and does not switch paths by on-disk artifacts.
        """
        project_path = _prepare_files(tmp_path)
        # Storyboard image artifact scene_E1S01.png is written by _prepare_files
        fake_pm = self._reference_pm(project_path, storyboard_script=True)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )
        assert resp.status_code == 409
        assert resp.json()["detail"] == i18n_message("video_route_is_reference_video")
        assert fake_queue.calls == []

    def test_storyboard_route_enqueues_with_i2v_bucket(self, tmp_path, monkeypatch):
        """Storyboard mode: behavior unchanged; the bucket pre-check is still by i2v."""
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["generation_mode"] = "storyboard"
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        seen: list[str] = []

        async def _record(project, generation_type):
            seen.append(generation_type)

        monkeypatch.setattr(generate, "require_video_bucket_capability", _record)

        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/video/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )
        assert resp.status_code == 200
        assert seen == ["i2v"]
        assert fake_queue.calls[0]["task_type"] == "video"


class TestReferenceAdmissionAtGenerationEntries:
    """Submit entries for storyboard images and image-to-video: a reference gap rejects and lists names; no task is
    created, nothing is billed.
    """

    @pytest.mark.parametrize("endpoint", ["storyboard", "video"], ids=["storyboard image", "图生视频"])
    def test_unregistered_reference_blocks_and_names_it(self, tmp_path, monkeypatch, endpoint: str):
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.script["segments"][1]["characters_in_segment"] = ["Alice", "李四"]
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            resp = client.post(
                f"/api/v1/projects/demo/generate/{endpoint}/E1S02",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )

        assert resp.status_code == 400
        assert resp.json()["detail"] == i18n_message("reference_asset_unregistered", missing_text="李四")
        assert fake_queue.calls == []

    @pytest.mark.parametrize("endpoint", ["storyboard", "video"], ids=["storyboard image", "图生视频"])
    def test_deleted_asset_leaves_a_blocking_reference(self, tmp_path, monkeypatch, endpoint: str):
        """A reference left after deleting an asset has the same way out as a name never registered; it is not silently
        dropped.
        """
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        del fake_pm.project["scenes"]["祠堂"]
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            resp = client.post(
                f"/api/v1/projects/demo/generate/{endpoint}/E1S02",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )

        assert resp.status_code == 400
        assert resp.json()["detail"] == i18n_message("reference_asset_unregistered", missing_text="祠堂")
        assert fake_queue.calls == []

    @pytest.mark.parametrize("endpoint", ["storyboard", "video"], ids=["storyboard image", "图生视频"])
    def test_character_without_sheet_blocks_even_with_an_original(self, tmp_path, monkeypatch, endpoint: str):
        """The original image is only an input for generating the sheet; it does not stand in for the sheet to let this
        generation through.
        """
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["characters"]["Alice"]["character_sheet"] = ""
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            resp = client.post(
                f"/api/v1/projects/demo/generate/{endpoint}/E1S02",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )

        assert resp.status_code == 400
        assert resp.json()["detail"] == i18n_message("reference_asset_missing", missing_text="character: Alice")
        assert fake_queue.calls == []

    def test_product_without_sheet_still_enqueues(self, tmp_path, monkeypatch):
        """A product original image is the fidelity acceptance anchor; lacking a sheet does not block (ADR 0034)."""
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.script["segments"][0]["products_in_shot"] = ["保温杯"]
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )

        assert resp.status_code == 200
        assert fake_queue.calls[0]["resource_id"] == "E1S01"


class TestAdStoryboardRegeneration:
    """Ad scripts (flat shots[]) keep using the existing shot generation/regeneration endpoints -- regeneration after
    manual review uses the same entry.
    """

    def _ad_pm(self, project_path: Path) -> _FakePM:
        fake_pm = _FakePM(project_path)
        fake_pm.project["content_mode"] = "ad"
        fake_pm.script = {
            "episode": 1,
            "content_mode": "ad",
            "shots": [
                {
                    "shot_id": "E1S01",
                    "section": "product_reveal",
                    "duration_seconds": 4,
                    "voiceover_text": "商品亮相",
                    "characters_in_shot": [],
                    "scenes": [],
                    "props": [],
                    "products_in_shot": ["保温杯"],
                    "image_prompt": {
                        "scene": "旷野",
                        "composition": {"shot_type": "medium", "lighting": "natural", "ambiance": "calm"},
                    },
                    "generated_assets": {"storyboard_image": "storyboards/scene_E1S01.png"},
                },
            ],
        }
        return fake_pm

    def test_ad_shot_storyboard_enqueue_success(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = self._ad_pm(project_path)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S01",
                json={"script_file": "episode_1.json", "prompt": "商品特写"},
            )
            assert resp.status_code == 200
            assert resp.json()["success"] is True
            call = fake_queue.calls[0]
            assert call["task_type"] == "storyboard"
            assert call["resource_id"] == "E1S01"

    def test_ad_shot_not_found_is_404(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        fake_pm = self._ad_pm(project_path)
        fake_queue = _FakeQueue()
        client = _client(monkeypatch, fake_pm, fake_queue)

        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/storyboard/E9S99",
                json={"script_file": "episode_1.json", "prompt": "商品特写"},
            )
            assert resp.status_code == 404


class TestNoServerPathLeak:
    """404/400/500 response shape: detail must not contain fragments of absolute server paths.

    The message of a lib-layer FileNotFoundError carries an absolute path (e.g. load_script's "script file does not
    exist: /abs/path"); the app-level handler must sanitize it into a generic 404 message.
    """

    _PATH_SENTINELS = ("/Users", "/var", "/private", "\\Users")

    def _assert_no_path(self, resp) -> None:
        detail = resp.json()["detail"]
        assert isinstance(detail, str)
        assert detail
        for sentinel in self._PATH_SENTINELS:
            assert sentinel not in detail, f"detail 泄露路径片段 {sentinel!r}: {detail}"

    def _client_project_missing(self, tmp_path, monkeypatch) -> TestClient:
        """load_project raises FileNotFoundError carrying an absolute server path (every endpoint triggers it as its first
        step).
        """
        fake_pm = _FakePM(tmp_path / "projects" / "demo")

        def _raise(*args, **kwargs):
            raise FileNotFoundError(f"项目元数据文件不存在: {tmp_path / 'projects' / 'demo' / 'project.json'}")

        fake_pm.load_project = _raise
        return _client(monkeypatch, fake_pm, _FakeQueue())

    def test_file_not_found_404_hides_path_for_all_endpoints(self, tmp_path, monkeypatch):
        client = self._client_project_missing(tmp_path, monkeypatch)
        requests = [
            ("/api/v1/projects/demo/generate/storyboard/E1S01", {"script_file": "episode_1.json", "prompt": "x"}),
            ("/api/v1/projects/demo/generate/video/E1S01", {"script_file": "episode_1.json", "prompt": "x"}),
            ("/api/v1/projects/demo/generate/tts/E1S01", {"script_file": "episode_1.json"}),
            ("/api/v1/projects/demo/generate/tts", {"script_file": "episode_1.json"}),
            ("/api/v1/projects/demo/generate/character/Alice", {"prompt": "x"}),
            ("/api/v1/projects/demo/generate/scene/祠堂", {"prompt": "x"}),
            ("/api/v1/projects/demo/generate/prop/玉佩", {"prompt": "x"}),
            ("/api/v1/projects/demo/generate/product/保温杯", {"prompt": "x"}),
        ]
        with client:
            for url, payload in requests:
                resp = client.post(url, json=payload)
                assert resp.status_code == 404, f"{url}: {resp.status_code} {resp.text}"
                assert "/Users" not in resp.text, f"{url} 泄露路径: {resp.text}"
                self._assert_no_path(resp)

    def test_script_file_not_found_404_hides_path(self, tmp_path, monkeypatch):
        """load_script's FileNotFoundError is the original leak source (the message contains an absolute path)."""
        project_path = _prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)

        def _raise(*args, **kwargs):
            raise FileNotFoundError(f"剧本文件不存在: {project_path / 'scripts' / 'episode_1.json'}")

        fake_pm.load_script = _raise
        client = _client(monkeypatch, fake_pm, _FakeQueue())

        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )
            assert resp.status_code == 404, resp.text
            self._assert_no_path(resp)

    def test_bad_prompt_400_shape(self, tmp_path, monkeypatch):
        """TaskSpecValidationError -> the app-level handler translates it to 400, with no path fragments."""
        project_path = _prepare_files(tmp_path)
        client = _client(monkeypatch, _FakePM(project_path), _FakeQueue())

        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S02",
                json={"script_file": "episode_1.json", "prompt": ""},
            )
            assert resp.status_code == 400, resp.text
            self._assert_no_path(resp)

    def test_unexpected_error_500_hides_path(self, tmp_path, monkeypatch):
        """When an unexpected exception message contains a path, the 500 response is still the generic message."""
        fake_pm = _FakePM(tmp_path / "projects" / "demo")

        def _raise(*args, **kwargs):
            raise RuntimeError(f"boom at {tmp_path / 'projects' / 'demo' / 'project.json'}")

        fake_pm.load_project = _raise
        client = _client(monkeypatch, fake_pm, _FakeQueue())

        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S01",
                json={"script_file": "episode_1.json", "prompt": "x"},
            )
            assert resp.status_code == 500, resp.text
            assert "boom" not in resp.text
            self._assert_no_path(resp)


class _FakeDedupeHitQueue(_FakeQueue):
    """Simulates a dedupe index hit: returns the existing task row instead of creating one."""

    async def enqueue_task(self, **kwargs):
        self.calls.append(kwargs)
        return {"task_id": "task-existing", "deduped": True, "existing_task_id": "task-existing"}


class TestDedupedPassthrough:
    """The enqueue response exposes the queue layer's deduped fact, so the frontend can tell "no new task was created
    this time".
    """

    def test_fresh_enqueue_reports_deduped_false(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        client = _client(monkeypatch, _FakePM(project_path), _FakeQueue())

        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S01",
                json={
                    "script_file": "episode_1.json",
                    "prompt": {"scene": "雨夜", "composition": {"shot_type": "Medium Shot"}},
                },
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["deduped"] is False

    def test_dedupe_hit_reports_deduped_true_with_existing_task_id(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        client = _client(monkeypatch, _FakePM(project_path), _FakeDedupeHitQueue())

        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/storyboard/E1S01",
                json={
                    "script_file": "episode_1.json",
                    "prompt": {"scene": "雨夜", "composition": {"shot_type": "Medium Shot"}},
                },
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["deduped"] is True
            assert body["task_id"] == "task-existing"

    def test_asset_generation_exposes_deduped(self, tmp_path, monkeypatch):
        project_path = _prepare_files(tmp_path)
        client = _client(monkeypatch, _FakePM(project_path), _FakeDedupeHitQueue())

        with client:
            resp = client.post(
                "/api/v1/projects/demo/generate/character/Alice",
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["deduped"] is True


@pytest.mark.parametrize("submitted_duration", [None, 6])
def test_end_frame_out_of_range_duration_refused_before_enqueue_and_http(
    tmp_path, monkeypatch, db_engine, respx_mock, submitted_duration
):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from arcreel_catalog_core import DurationConstraints
    from lib.catalog.query import catalog_data
    from lib.config.resolver import ConfigResolver
    from tests.catalog_support import install_catalog, with_entry_facts

    install_catalog(
        monkeypatch,
        with_entry_facts(
            catalog_data(),
            "gemini-vertex",
            "veo-3.1-generate-001",
            duration_constraints=DurationConstraints(with_end_frame=(4, 6)),
        ),
    )
    project_path = _prepare_files(tmp_path)
    fake_pm = _FakePM(project_path)
    fake_pm.project["video_provider_i2v"] = "gemini-vertex/veo-3.1-generate-001"
    item = fake_pm.script["segments"][0]
    item.update(duration_seconds=8, end_frame_image="end_frames/scene_E1S01.png")
    (project_path / "end_frames").mkdir()
    from PIL import Image

    Image.new("RGB", (8, 8)).save(project_path / item["end_frame_image"])
    fake_queue = _FakeQueue()
    monkeypatch.setattr(
        generate,
        "ConfigResolver",
        lambda _factory: ConfigResolver(async_sessionmaker(db_engine, expire_on_commit=False)),
    )
    with _client(monkeypatch, fake_pm, fake_queue) as client:
        response = client.post(
            "/api/v1/projects/demo/generate/video/E1S01",
            json={"script_file": "episode_1.json", "prompt": "转身", "duration_seconds": submitted_duration},
        )
    assert response.status_code == 422, response.text
    assert "首尾帧" in response.json()["detail"]
    assert fake_queue.calls == []
    assert len(respx_mock.calls) == 0
    assert item["duration_seconds"] == 8
