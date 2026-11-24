"""Tests for projects_creation_fields."""

import asyncio

import pytest

from lib.config.service import ConfigService
from tests.integration.server.routers.projects_router_support import (
    _FakePM,
    build_projects_client,
)


class TestProjectsRouter:
    def test_create_project_with_style_template_id_expands_prompt(self, tmp_path, monkeypatch):
        fake_pm = _FakePM(tmp_path)
        client = build_projects_client(monkeypatch, fake_pm)

        with client:
            resp = client.post(
                "/api/v1/projects",
                json={
                    "generation_mode": "storyboard",
                    "title": "模版项目",
                    "name": "tpl-1",
                    "style_template_id": "live_premium_drama",
                    "content_mode": "drama",
                    "aspect_ratio": "9:16",
                },
            )
            assert resp.status_code == 200
            data = fake_pm.project_data["tpl-1"]
            assert data["style_template_id"] == "live_premium_drama"
            assert "premium short-drama" in data["style"]

    def test_create_project_with_unknown_template_id_returns_400(self, tmp_path, monkeypatch):
        fake_pm = _FakePM(tmp_path)
        client = build_projects_client(monkeypatch, fake_pm)

        with client:
            resp = client.post(
                "/api/v1/projects",
                json={
                    "generation_mode": "storyboard",
                    "title": "坏模版",
                    "name": "bad-1",
                    "style_template_id": "no_such",
                },
            )
            assert resp.status_code == 400

    def test_create_project_with_model_fields_persists(self, tmp_path, monkeypatch):
        fake_pm = _FakePM(tmp_path)
        client = build_projects_client(monkeypatch, fake_pm)

        with client:
            resp = client.post(
                "/api/v1/projects",
                json={
                    "generation_mode": "storyboard",
                    "title": "模型项目",
                    "name": "m-1",
                    "video_backend": "gemini-aistudio/veo-3",
                    "image_provider_t2i": "gemini-aistudio/nano-banana",
                    "text_backend_simple": "gemini-aistudio/gemini-2.5",
                    "text_backend_complex": "gemini-aistudio/gemini-2.5-pro",
                    "default_text_backend": "gemini-aistudio/gemini-2.5",
                    "default_duration": 8,
                },
            )
            assert resp.status_code == 200
            data = fake_pm.project_data["m-1"]
            assert data["video_backend"] == "gemini-aistudio/veo-3"
            assert data["image_provider_t2i"] == "gemini-aistudio/nano-banana"
            assert data["text_backend_simple"] == "gemini-aistudio/gemini-2.5"
            assert data["text_backend_complex"] == "gemini-aistudio/gemini-2.5-pro"
            assert data["default_text_backend"] == "gemini-aistudio/gemini-2.5"
            assert data["default_duration"] == 8

    def test_create_project_persists_episode_target_duration(self, tmp_path, monkeypatch):
        """The per-episode target duration is written in the creation wizard; out-of-range values return 422 and leave no
        half-built project.

        单集目标时长在创建向导写入；越界值 422 且不留下半成品项目。"""
        fake_pm = _FakePM(tmp_path)
        client = build_projects_client(monkeypatch, fake_pm)

        with client:
            resp = client.post(
                "/api/v1/projects",
                json={
                    "generation_mode": "storyboard",
                    "name": "etd-ok",
                    "title": "目标时长",
                    "episode_target_duration": 120,
                },
            )
            assert resp.status_code == 200
            assert fake_pm.project_data["etd-ok"]["episode_target_duration"] == 120

            rejected = client.post(
                "/api/v1/projects",
                json={
                    "generation_mode": "storyboard",
                    "name": "etd-bad",
                    "title": "越界",
                    "episode_target_duration": 5,
                },
            )
            assert rejected.status_code == 422
            assert "etd-bad" not in fake_pm.project_data

    def test_create_project_with_image_default_layer(self, tmp_path, monkeypatch):
        """The project default image model (default_image_backend) can be written at creation without configuring buckets.

        项目默认图片模型（default_image_backend）可在创建时写入，不必配桶。"""
        fake_pm = _FakePM(tmp_path)
        client = build_projects_client(monkeypatch, fake_pm)

        with client:
            resp = client.post(
                "/api/v1/projects",
                json={
                    "generation_mode": "storyboard",
                    "title": "只配默认",
                    "name": "img-default",
                    "default_image_backend": "gemini-aistudio/nano-banana",
                },
            )
            assert resp.status_code == 200
            data = fake_pm.project_data["img-default"]
            assert data["default_image_backend"] == "gemini-aistudio/nano-banana"
            assert "image_provider_t2i" not in data
            assert "image_provider_i2i" not in data

    def test_video_bucket_fields_create_patch_and_clear(self, tmp_path, monkeypatch):
        """Project-level video bucket keys (video_provider_i2v/r2v) can be written at creation and set via PATCH; an empty
        value = clear, falling back to the default tier.

        项目级视频桶键（video_provider_i2v/r2v）可创建时写入、PATCH 设置；空值 = 清除、回退默认层。"""
        fake_pm = _FakePM(tmp_path)
        client = build_projects_client(monkeypatch, fake_pm)

        with client:
            created = client.post(
                "/api/v1/projects",
                json={
                    "generation_mode": "storyboard",
                    "title": "视频桶项目",
                    "name": "vb-1",
                    "video_provider_i2v": "minimax/MiniMax-Hailuo-2.3",
                    "video_provider_r2v": "minimax/S2V-01",
                },
            )
            assert created.status_code == 200
            data = fake_pm.project_data["vb-1"]
            assert data["video_provider_i2v"] == "minimax/MiniMax-Hailuo-2.3"
            assert data["video_provider_r2v"] == "minimax/S2V-01"

            updated = client.patch(
                "/api/v1/projects/ready",
                json={"video_provider_r2v": "openai/sora-2"},
            )
            assert updated.status_code == 200
            assert fake_pm.project_data["ready"]["video_provider_r2v"] == "openai/sora-2"

            cleared = client.patch(
                "/api/v1/projects/ready",
                json={"video_provider_r2v": ""},
            )
            assert cleared.status_code == 200
            assert "video_provider_r2v" not in fake_pm.project_data["ready"]

    def test_create_project_ignores_legacy_image_backend(self, tmp_path, monkeypatch):
        """The retired image_backend field was removed from the write model and is silently ignored when passed.

        退役的 image_backend 字段已从写模型移除，传入时被静默忽略。"""
        fake_pm = _FakePM(tmp_path)
        client = build_projects_client(monkeypatch, fake_pm)

        with client:
            resp = client.post(
                "/api/v1/projects",
                json={
                    "generation_mode": "storyboard",
                    "title": "旧字段项目",
                    "name": "legacy-1",
                    "image_backend": "gemini-aistudio/nano-banana",
                },
            )
            assert resp.status_code == 200
            # Key guarantee: a retired field must not land in project.json, otherwise the resolution chain ignores it and
            # silently mismatches the provider
            # 关键保证：退役字段不得落进 project.json，否则解析链会忽略它、静默错配供应商
            assert "image_backend" not in fake_pm.project_data["legacy-1"]

    def test_create_project_empty_model_fields_not_written(self, tmp_path, monkeypatch):
        fake_pm = _FakePM(tmp_path)
        client = build_projects_client(monkeypatch, fake_pm)

        with client:
            resp = client.post(
                "/api/v1/projects",
                json={
                    "generation_mode": "storyboard",
                    "title": "空字段项目",
                    "name": "e-1",
                    "video_backend": "",
                    "image_backend": None,
                },
            )
            assert resp.status_code == 200
            data = fake_pm.project_data["e-1"]
            assert "video_backend" not in data
            assert "image_backend" not in data

    def test_create_project_persists_speech_rate(self, tmp_path, monkeypatch):
        """Optional speech rate estimate at creation: persisted when in range, not persisted when unset (falls back to the
        language default).

        创建时可选填口播语速估算：区间内落盘，未填不落盘（回退语言默认）。"""
        fake_pm = _FakePM(tmp_path)
        client = build_projects_client(monkeypatch, fake_pm)

        with client:
            resp = client.post(
                "/api/v1/projects",
                json={
                    "generation_mode": "storyboard",
                    "title": "语速项目",
                    "name": "sr-1",
                    "speech_rate_units_per_second": 6.5,
                },
            )
            assert resp.status_code == 200
            assert fake_pm.project_data["sr-1"]["speech_rate_units_per_second"] == 6.5

            resp = client.post(
                "/api/v1/projects",
                json={"generation_mode": "storyboard", "title": "默认语速", "name": "sr-2"},
            )
            assert resp.status_code == 200
            assert "speech_rate_units_per_second" not in fake_pm.project_data["sr-2"]

    @pytest.mark.parametrize("bad", [0, -1, 20.5])
    def test_create_project_rejects_out_of_range_speech_rate(self, tmp_path, monkeypatch, bad):
        fake_pm = _FakePM(tmp_path)
        client = build_projects_client(monkeypatch, fake_pm)

        with client:
            resp = client.post(
                "/api/v1/projects",
                json={
                    "generation_mode": "storyboard",
                    "title": "越界语速",
                    "name": "sr-bad",
                    "speech_rate_units_per_second": bad,
                },
            )
            assert resp.status_code == 422

    @pytest.mark.parametrize("value", [True, False])
    def test_create_project_rejects_boolean_speech_rate(self, tmp_path, monkeypatch, value):
        """JSON booleans must not be folded by Pydantic into 1.0 / 0.0 and mixed into the speech rate override; both values
        should return 422 and create no directory.

        JSON 布尔不得被 Pydantic 折成 1.0 / 0.0 混进语速覆盖，两个取值都应 422 且不建目录。"""
        fake_pm = _FakePM(tmp_path)
        client = build_projects_client(monkeypatch, fake_pm)

        with client:
            resp = client.post(
                "/api/v1/projects",
                json={
                    "generation_mode": "storyboard",
                    "title": "布尔语速",
                    "name": "sr-bool",
                    "speech_rate_units_per_second": value,
                },
            )
            assert resp.status_code == 422
            assert "sr-bool" not in fake_pm.project_data

    def test_create_project_with_invalid_backend_returns_400(self, tmp_path, monkeypatch):
        """An illegal backend string should be rejected by the validator.

        非法 backend 字符串应被校验器拒绝。"""
        fake_pm = _FakePM(tmp_path)
        client = build_projects_client(monkeypatch, fake_pm)

        with client:
            resp = client.post(
                "/api/v1/projects",
                json={
                    "generation_mode": "storyboard",
                    "title": "Bad Backend",
                    "name": "bad-bk",
                    "video_backend": "garbage",  # No "/", and not in PROVIDER_REGISTRY / 无 "/"，且不在 PROVIDER_REGISTRY
                },
            )
            assert resp.status_code == 400

    def test_create_requires_binary_generation_mode(self, tmp_path, monkeypatch):
        client = build_projects_client(monkeypatch, _FakePM(tmp_path))
        with client:
            # Missing generation_mode: required with no default, not quietly locked into some generation mode
            # 缺失 generation_mode：必填无默认值，不被悄悄锁进某种生成模式
            missing = client.post(
                "/api/v1/projects",
                json={"name": "no-mode", "title": "X", "content_mode": "narration"},
            )
            assert missing.status_code == 422

            # The old three-value grid is no longer a valid creation value
            # 旧三值 grid 不再是合法创建值
            legacy_grid = client.post(
                "/api/v1/projects",
                json={"name": "old-grid", "title": "X", "content_mode": "narration", "generation_mode": "grid"},
            )
            assert legacy_grid.status_code == 422

            # Both generation modes can be created
            # 两种生成模式均可创建
            for mode in ("storyboard", "reference_video"):
                created = client.post(
                    "/api/v1/projects",
                    json={"name": f"m-{mode.replace('_', '-')}", "title": "X", "generation_mode": mode},
                )
                assert created.status_code == 200, created.text
                assert created.json()["project"]["generation_mode"] == mode

    def test_create_persists_grid_storyboard(self, tmp_path, monkeypatch):
        client = build_projects_client(monkeypatch, _FakePM(tmp_path))
        with client:
            # The default false is also persisted as an explicit value
            # 缺省 false 也落盘为显式值
            default_off = client.post(
                "/api/v1/projects",
                json={"name": "grid-off", "title": "X", "generation_mode": "storyboard"},
            )
            assert default_off.status_code == 200
            assert default_off.json()["project"]["grid_storyboard"] is False

            enabled = client.post(
                "/api/v1/projects",
                json={"name": "grid-on", "title": "X", "generation_mode": "storyboard", "grid_storyboard": True},
            )
            assert enabled.status_code == 200
            assert enabled.json()["project"]["grid_storyboard"] is True


class TestProjectCreationNarrationDelivery:
    """Narration delivery is required project config: defaults to post-production voiceover; TTS voiceover is prefilled
    with a snapshot of the global defaults.

    旁白交付方式是必填的项目配置：缺省后期配音，TTS 配音以全局默认预填快照。"""

    def _create(self, client, **fields):
        return client.post(
            "/api/v1/projects",
            json={"generation_mode": "storyboard", "title": "旁白", "name": "n-1", **fields},
        )

    def test_defaults_to_post_production(self, tmp_path, monkeypatch):
        fake_pm = _FakePM(tmp_path)
        with build_projects_client(monkeypatch, fake_pm) as client:
            assert self._create(client).status_code == 200
        data = fake_pm.project_data["n-1"]
        assert data["narration_delivery"] == "post_production"
        assert "audio_backend" not in data

    def test_tts_prefills_snapshot_from_global_defaults(self, tmp_path, monkeypatch, db_factory):
        async def _seed():
            async with db_factory() as session:
                svc = ConfigService(session)
                await svc.set_setting("default_audio_backend", "dashscope/qwen3-tts-flash")
                await svc.set_setting("narration_voice", "Ethan")
                await svc.set_setting("narration_speed", "1.1")
                await session.commit()

        asyncio.run(_seed())
        fake_pm = _FakePM(tmp_path)
        with build_projects_client(monkeypatch, fake_pm, session_factory=db_factory) as client:
            resp = self._create(client, narration_delivery="use_tts", narration_voice="Cherry")
            assert resp.status_code == 200
        data = fake_pm.project_data["n-1"]
        assert data["narration_delivery"] == "use_tts"
        assert data["audio_backend"] == "dashscope/qwen3-tts-flash"
        assert data["narration_voice"] == "Cherry"
        assert data["narration_speed"] == 1.1

    def test_tts_without_model_is_rejected(self, tmp_path, monkeypatch):
        fake_pm = _FakePM(tmp_path)
        with build_projects_client(monkeypatch, fake_pm) as client:
            resp = self._create(
                client,
                narration_delivery="use_tts",
                audio_backend=None,
                narration_voice="Cherry",
                narration_speed=None,
            )
            assert resp.status_code == 422
        assert "n-1" not in fake_pm.project_data

    def test_aspect_ratio_supported_list_create_and_patch(self, tmp_path, monkeypatch):
        """YouReel (owner 2026-11-24): every ratio of lib/project/aspect_ratios.py is accepted on create and PATCH;
        anything else (a decimal, an unlisted ratio, junk) is refused with 422 and changes nothing.

        YouReel：支持清单内的比例在创建与 PATCH 时都接受；其他值（小数、未列出的比例、乱码）给 422 且不改动。"""
        from lib.project.aspect_ratios import SUPPORTED_ASPECT_RATIOS

        fake_pm = _FakePM(tmp_path)
        client = build_projects_client(monkeypatch, fake_pm)

        with client:
            for i, ratio in enumerate(SUPPORTED_ASPECT_RATIOS):
                created = client.post(
                    "/api/v1/projects",
                    json={"generation_mode": "storyboard", "title": f"r{i}", "name": f"ar-{i}", "aspect_ratio": ratio},
                )
                assert created.status_code == 200, (ratio, created.text)
                assert fake_pm.project_data[f"ar-{i}"]["aspect_ratio"] == ratio
            for bad in ("2.39:1", "5:7", "16:9:1", "wide"):
                refused = client.post(
                    "/api/v1/projects",
                    json={"generation_mode": "storyboard", "title": "bad", "name": "ar-bad", "aspect_ratio": bad},
                )
                assert refused.status_code == 422, bad
                assert "ar-bad" not in fake_pm.project_data

            for ratio in ("4:5", "21:9"):
                assert client.patch("/api/v1/projects/ready", json={"aspect_ratio": ratio}).status_code == 200
                assert fake_pm.project_data["ready"]["aspect_ratio"] == ratio
            refused = client.patch("/api/v1/projects/ready", json={"aspect_ratio": "1.91:1"})
            assert refused.status_code == 422
            assert "Supported: 9:16" in refused.json()["detail"] or "9:16" in str(refused.json())
            assert fake_pm.project_data["ready"]["aspect_ratio"] == "21:9"
