"""Behaviour of the video generation entry precheck ``require_audio_switch_supported``:

Always-audible models (no audio-track switch to send in the request) facing an 'audio off' config are rejected
at the submit entry; allowing it would make orchestration take the silent path and strip all voice
constraints, and the user would get an audible final cut without voice constraints. Models with a controllable
switch, and cases where the model cannot be resolved, are all allowed.
"""

from __future__ import annotations

import pytest
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lib.config.service import ConfigService
from lib.infra.api_errors import BadRequestError
from server.routers._validators import require_audio_switch_supported
from tests.fakes import bind_session_factory
from tests.http_capture import capture_http

_ALWAYS_AUDIBLE = "dashscope/wan2.7-i2v"
_CONTROLLABLE = "ark/doubao-seedance-2-0-260128"


async def _seed_settings(factory: async_sessionmaker[AsyncSession], **settings: str) -> None:
    async with factory() as session:
        svc = ConfigService(session)
        for key, value in settings.items():
            await svc.set_setting(key, value)
        await session.commit()


class TestRequireAudioSwitchSupported:
    async def test_always_audible_model_rejects_stored_off_setting(self, db_factory, monkeypatch):
        await _seed_settings(db_factory, default_video_backend=_ALWAYS_AUDIBLE, video_generate_audio="false")
        bind_session_factory(monkeypatch, db_factory)

        with pytest.raises(BadRequestError) as exc_info:
            await require_audio_switch_supported({}, "i2v")

        assert exc_info.value.key == "video_audio_switch_not_supported"
        assert exc_info.value.params == {"provider": "dashscope", "model": "wan2.7-i2v"}

    async def test_always_audible_model_rejects_project_level_off_override(self, db_factory, monkeypatch):
        """Project override beats global: global on, project off, also rejected at the entry."""
        await _seed_settings(db_factory, default_video_backend=_ALWAYS_AUDIBLE, video_generate_audio="true")
        bind_session_factory(monkeypatch, db_factory)

        with pytest.raises(BadRequestError):
            await require_audio_switch_supported({"video_generate_audio": False}, "i2v")

    async def test_always_audible_model_passes_when_audio_is_on(self, db_factory, monkeypatch):
        await _seed_settings(db_factory, default_video_backend=_ALWAYS_AUDIBLE)
        bind_session_factory(monkeypatch, db_factory)

        # # Precheck pass returns None silently
        assert await require_audio_switch_supported({}, "i2v") is None

    async def test_controllable_model_keeps_the_off_setting(self, db_factory, monkeypatch):
        """Providers with a controllable switch behave as before: the off intent reaches the request and the silent path holds."""
        await _seed_settings(db_factory, default_video_backend=_CONTROLLABLE, video_generate_audio="false")
        bind_session_factory(monkeypatch, db_factory)

        assert await require_audio_switch_supported({}, "i2v") is None

    @pytest.mark.parametrize(
        ("endpoint", "audio_track", "rejected"),
        [
            ("ark-seedance-2", "always_on", False),
            ("ark-seedance-2", "controllable", False),
            ("dashscope-video", None, True),
            ("openai-video", None, True),
            ("openai-video", "always_off", False),
            ("dashscope-video", "controllable", True),
            ("gemini-interactions-video", None, True),
            ("kling-video-model-path", None, True),
            ("minimax-h3", None, True),
            ("minimax-hailuo-v1", None, False),
            ("dashscope-video", "always_off", False),
            ("ark-seedance-2", None, False),
        ],
    )
    async def test_custom_model_keeps_endpoint_audio_facts_at_admission(
        self, db_factory, monkeypatch, endpoint, audio_track, rejected
    ):
        """端点声明与模型覆盖一起决定准入；无开关端点的关闭请求在任何 HTTP 前被拒。"""
        from lib.db.models.custom_provider import CustomProvider, CustomProviderModel

        async with db_factory() as session:
            provider = CustomProvider(
                display_name="Relay", discovery_format="openai", base_url="https://relay.test", api_key="k"
            )
            session.add(provider)
            await session.flush()
            session.add(
                CustomProviderModel(
                    provider_id=provider.id,
                    model_id="relay-video-x1",
                    display_name="relay-video-x1",
                    endpoint=endpoint,
                    capability_overrides={"durations": [5], **({"audio_track": audio_track} if audio_track else {})},
                )
            )
            await session.commit()
            backend = f"custom-{provider.id}/relay-video-x1"
        await _seed_settings(db_factory, default_video_backend=backend, video_generate_audio="false")
        bind_session_factory(monkeypatch, db_factory)

        with capture_http() as http:
            if rejected:
                with pytest.raises(BadRequestError) as exc_info:
                    await require_audio_switch_supported({}, "i2v")
                assert exc_info.value.key == "video_audio_switch_not_supported"
            else:
                assert await require_audio_switch_supported({}, "i2v") is None
            assert not http.calls

    async def test_no_provider_configured_passes_through(self, db_factory, monkeypatch):
        await _seed_settings(db_factory, video_generate_audio="false")
        bind_session_factory(monkeypatch, db_factory)

        assert await require_audio_switch_supported({}, "i2v") is None


class TestResolutionFailurePassesThrough:
    """A database fault while evaluating facts is not escalated to an audio-switch refusal."""

    async def test_facts_evaluation_db_failure(self, monkeypatch):
        async def _fail(*_args, **_kwargs):
            raise SQLAlchemyError("db down")

        monkeypatch.setattr("server.services.tasks.video_caps.read_video_request_facts", _fail)

        assert await require_audio_switch_supported({}, "i2v") is None
