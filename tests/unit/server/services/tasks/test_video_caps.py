"""Unit tests for the shared exit of project-level video capability resolution."""

import pytest

from server.services.tasks import video_caps


@pytest.mark.parametrize(
    ("caps", "expected"),
    [
        ({"voice_consistency": "soft", "requested_generate_audio": True}, False),
        ({"voice_consistency": "native", "requested_generate_audio": True}, False),
        ({"voice_consistency": "none", "requested_generate_audio": True}, True),
        ({"voice_consistency": "soft", "requested_generate_audio": False}, True),
        # Capability resolution fails: a missing tier degrades to soft; the silent switch is resolved independently by project_video_caps and then written
        ({"requested_generate_audio": False}, True),
        ({"requested_generate_audio": True}, False),
    ],
)
async def test_resolve_project_is_silent_covers_both_paths(monkeypatch: pytest.MonkeyPatch, caps: dict, expected: bool):
    """The silence criterion merges the two paths of model tier and episode switch; the enqueue layer uses it to decide whether to inject Voice_Profiles."""

    async def fake_caps(_project, *, degraded_to, episode=None):
        return caps

    monkeypatch.setattr(video_caps, "project_video_caps", fake_caps)
    assert await video_caps.resolve_project_is_silent({}) is expected


async def test_project_video_caps_preserves_silent_intent_on_capability_failure(monkeypatch: pytest.MonkeyPatch):
    """When capability resolution fails, the independently resolved requested_generate_audio still follows the project override and does not fall back to True."""

    async def _fail(*_args, **_kwargs):
        raise ValueError("cannot resolve video capabilities")

    class _FakeResolver:
        def __init__(self, _session_factory):
            pass

        async def video_generate_audio_for_project(self, _project):
            return False

    monkeypatch.setattr(video_caps, "resolve_project_video_capabilities", _fail)
    monkeypatch.setattr(video_caps, "ConfigResolver", _FakeResolver)
    caps = await video_caps.project_video_caps({"video_generate_audio": False}, degraded_to="test")
    assert caps == {"requested_generate_audio": False}


async def test_project_video_caps_degrades_silent_on_double_failure(monkeypatch: pytest.MonkeyPatch):
    """When the independent resolution fails too (double failure), tighten to False, the same fallback rule as in text_generation.py."""

    async def _fail(*_args, **_kwargs):
        raise ValueError("cannot resolve video capabilities")

    class _FakeResolver:
        def __init__(self, _session_factory):
            pass

        async def video_generate_audio_for_project(self, _project):
            raise ValueError("db unavailable")

    monkeypatch.setattr(video_caps, "resolve_project_video_capabilities", _fail)
    monkeypatch.setattr(video_caps, "ConfigResolver", _FakeResolver)
    caps = await video_caps.project_video_caps({"video_generate_audio": False}, degraded_to="test")
    assert caps == {"requested_generate_audio": False}
