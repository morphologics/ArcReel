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
        """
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
        """The project default image model (default_image_backend) can be written at creation without configuring buckets."""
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
        """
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
        """The retired image_backend field was removed from the write model and is silently ignored when passed."""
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
        """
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
        """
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
        """An illegal backend string should be rejected by the validator."""
        fake_pm = _FakePM(tmp_path)
        client = build_projects_client(monkeypatch, fake_pm)

        with client:
            resp = client.post(
                "/api/v1/projects",
                json={
                    "generation_mode": "storyboard",
                    "title": "Bad Backend",
                    "name": "bad-bk",
                    "video_backend": "garbage",
                },
            )
            assert resp.status_code == 400

    def test_create_requires_binary_generation_mode(self, tmp_path, monkeypatch):
        client = build_projects_client(monkeypatch, _FakePM(tmp_path))
        with client:
            # Missing generation_mode: required with no default, not quietly locked into some generation mode
            missing = client.post(
                "/api/v1/projects",
                json={"name": "no-mode", "title": "X", "content_mode": "narration"},
            )
            assert missing.status_code == 422

            # The old three-value grid is no longer a valid creation value
            legacy_grid = client.post(
                "/api/v1/projects",
                json={"name": "old-grid", "title": "X", "content_mode": "narration", "generation_mode": "grid"},
            )
            assert legacy_grid.status_code == 422

            # Both generation modes can be created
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
    """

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

    def test_tts_inherits_complete_global_group(self, tmp_path, monkeypatch, db_factory):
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
            resp = self._create(client, narration_delivery="use_tts")
            assert resp.status_code == 200
        data = fake_pm.project_data["n-1"]
        assert data["narration_delivery"] == "use_tts"
        assert {"audio_backend", "narration_voice", "narration_speed"}.isdisjoint(data)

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
