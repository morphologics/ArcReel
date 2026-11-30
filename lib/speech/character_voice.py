"""Character voice binding: a project-level setting that decides what constrains a character's voice.

``prompt`` (the default) only writes the character's ``voice_style`` into the prompt as a soft constraint;
only ``reference_audio`` attaches the character's set reference audio to the request to the video model, gaining
native voice consistency across clips. The difference between the two paths is funnelled by
:func:`lib.config.resolver.derive_voice_consistency` into the ``voice_consistency`` level; the render layer,
script preview and execution-time wiring only read that level, so this module only provides the value and its
normalization and does not repeat the decision.

This is a leaf module (depends on no other module in lib), referenced by lib.config and the layers above it as
well as the server side.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, cast, get_args

#: Character voice binding. Maps one-to-one to the frontend ``CharacterVoiceBinding``; adding or removing values must be synced on both sides.
CharacterVoiceBinding = Literal["prompt", "reference_audio"]

#: Value when undeclared: prompt soft constraint. Reference audio is an optional enhancement that only takes effect when the user explicitly chooses it.
DEFAULT_CHARACTER_VOICE_BINDING: CharacterVoiceBinding = "prompt"

VALID_CHARACTER_VOICE_BINDINGS: frozenset[str] = frozenset(get_args(CharacterVoiceBinding))

PROJECT_FIELD = "character_voice_binding"


def character_voice_binding(project: Mapping[str, object] | None) -> CharacterVoiceBinding | None:
    """The project's declared character voice binding; None without a project context.

    Returns None rather than the default level, consistent with :func:`lib.config.resolver.caps_generation_mode`:
    queries without a project context such as the model catalog should not be rendered as if the user had
    explicitly chosen a binding.

    project.json is a plain-text file; if the field is hand-edited to an invalid value it is read as the default
    level (prompt soft constraint) -- degrading on this side only attaches less reference audio, which is safer than
    reading an unknown value as the reference-audio level.
    """
    if project is None:
        return None
    raw = project.get(PROJECT_FIELD)
    if isinstance(raw, str) and raw in VALID_CHARACTER_VOICE_BINDINGS:
        return cast(CharacterVoiceBinding, raw)
    return DEFAULT_CHARACTER_VOICE_BINDING


__all__ = [
    "DEFAULT_CHARACTER_VOICE_BINDING",
    "PROJECT_FIELD",
    "VALID_CHARACTER_VOICE_BINDINGS",
    "CharacterVoiceBinding",
    "character_voice_binding",
]
