"""Render-layer voice input settings value object: reading the capability dict and the silence criterion."""

from __future__ import annotations

import pytest

from lib.script.reference_video.voice_settings import VoiceRenderSettings


def test_from_caps_reads_every_field_from_capability_dict():
    """The mapping from capability dict key names to field names lives only in from_caps: missing one would
    make some call site (the parse preview route / the SDK split tool) reach a different voice conclusion
    than the execution layer.
    """
    settings = VoiceRenderSettings.from_caps(
        {
            "voice_consistency": "native",
            "requested_generate_audio": False,
            "max_reference_audio_count": 3,
            "provider_id": "ark",
            "model": "doubao-seedance-2-0",
            "reference_audio_per_image": True,
        },
        audio_ready={"张三"},
    )
    assert settings == VoiceRenderSettings(
        voice_consistency="native",
        requested_generate_audio=False,
        max_reference_audio=3,
        provider_id="ark",
        model_id="doubao-seedance-2-0",
        audio_ready={"张三"},
        requires_reference_image=True,
    )


def test_from_caps_degrades_to_soft_on_unresolvable_capabilities():
    """When capability resolution fails the caller passes an empty dict: it falls to soft / no reference
    audio, only a few hints fewer, without blocking rendering.
    """
    settings = VoiceRenderSettings.from_caps({})
    assert settings == VoiceRenderSettings()
    assert settings.voice_consistency == "soft"
    assert settings.requested_generate_audio is True
    assert settings.audio_ready is None


@pytest.mark.parametrize(
    ("voice_consistency", "requested_generate_audio", "expected"),
    [
        ("none", True, True),
        ("native", False, True),
        ("soft", False, True),
        ("none", False, True),
        ("native", True, False),
        ("soft", True, False),
    ],
)
def test_is_silent_covers_both_silent_paths(voice_consistency: str, requested_generate_audio: bool, expected: bool):
    settings = VoiceRenderSettings(
        voice_consistency=voice_consistency,
        requested_generate_audio=requested_generate_audio,
    )
    assert settings.is_silent is expected


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        (VoiceRenderSettings(voice_consistency="native", max_reference_audio=2), 2),
        (VoiceRenderSettings(voice_consistency="native", max_reference_audio=None), None),
        (VoiceRenderSettings(voice_consistency="native", max_reference_audio=0), None),
        (VoiceRenderSettings(voice_consistency="native", max_reference_audio=2, requested_generate_audio=False), None),
        (VoiceRenderSettings(voice_consistency="soft", max_reference_audio=2), None),
        (VoiceRenderSettings(voice_consistency="none", max_reference_audio=2), None),
    ],
)
def test_planning_speaker_limit_only_when_reference_audio_is_bound(settings, expected):
    """规划期说话人数上限只在参考音频确实随请求挂出时生效，与渲染层截断同用 native 档判定。"""
    assert settings.planning_speaker_limit == expected
