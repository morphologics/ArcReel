"""Values and normalization of the character voice binding mode."""

import pytest

from lib.speech.character_voice import DEFAULT_CHARACTER_VOICE_BINDING, character_voice_binding


def test_no_project_context_returns_none():
    """No project context (model catalog queries etc.) returns None, rather than rendering as if the user had explicitly picked a binding mode."""
    assert character_voice_binding(None) is None


def test_declared_value_is_returned():
    assert character_voice_binding({"character_voice_binding": "reference_audio"}) == "reference_audio"
    assert character_voice_binding({"character_voice_binding": "prompt"}) == "prompt"


def test_missing_field_falls_back_to_default():
    assert character_voice_binding({}) == DEFAULT_CHARACTER_VOICE_BINDING


@pytest.mark.parametrize("dirty", [None, "", "REFERENCE_AUDIO", "audio", 1, True, ["prompt"], {"v": "prompt"}])
def test_unreadable_value_falls_back_to_default(dirty):
    """A hand-edited dirty value is read as the default tier: degrading this way only attaches less reference audio, which is safer than reading an unintelligible value as the reference audio tier."""
    assert character_voice_binding({"character_voice_binding": dirty}) == DEFAULT_CHARACTER_VOICE_BINDING
