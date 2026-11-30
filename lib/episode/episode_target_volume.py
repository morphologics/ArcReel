"""Effective per-episode target size for episode planning: an explicit ``episode_target_units`` takes precedence, otherwise converted from the per-episode target duration.

Episode planning decides "how much source goes into each episode", the script plan decides "how many units an
already-cut episode is split into". This module unifies the project settings used by the two stages into one
"effective target size":

- When ``episode_target_units`` is set explicitly it takes precedence: it is a size given directly by the user and
  need not and should not be converted again;
- Otherwise, when ``episode_target_duration`` is not ``None``, it is converted into reading units at the spoken
  speech rate, taken from :mod:`lib.speech.speech_rate`, the same source of truth (including project-level
  overrides) as the script plan's spoken duration estimate, so the two stages do not each use their own rate;
- When neither is set it returns ``None``, and callers keep the status quo of "judge it yourself at short-video pace".

The converted value always carries ``source`` stating where it came from, so the check material returned by prompts
and tools can say "this was converted from duration": converted and explicit values have different reliability (the
former adds a layer of speech-rate estimation), and the main Agent must be able to tell them apart when checking
size deviations, otherwise it would treat the converted value as a hard target given by the user. Drama source is
not read aloud word for word (the source contains narrative, the final cut only plays dialogue lines), so the same
formula is only a rough conversion for it; the wording is therefore always a soft target that allows variation,
never an exact correspondence.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from lib.episode.episode_target_duration import project_episode_target_duration
from lib.infra.text_metrics import reading_unit_noun
from lib.speech.speech_rate import project_speech_rate_override, speech_rate_units_per_second

#: Top-level ``project.json`` field name of the per-episode target size (reading units, interpreted per ``source_language``).
#: The field name is also hard-coded in the ``patch_project`` allowlist description of the ``manage-project`` skill (a machine contract),
#: kept from drifting by a mirror test.
EPISODE_TARGET_UNITS_FIELD: str = "episode_target_units"


def project_episode_target_units(project: Mapping[str, Any] | None) -> int | None:
    """Parse the explicit per-episode target size from project.json; unset / dirty / less than 1 all return ``None``.

    Only ``int`` is accepted: reading units are a countable quantity. ``bool`` is a subclass of ``int`` and is explicitly
    excluded, so a JSON ``true`` is not taken as "1 character per episode". The write side (the positive-integer
    settings allowlist of ``patch_project``) already rejects invalid values by the same yardstick; this guard is a
    read-time fallback against hand-edited project.json and historical dirty data.
    """
    if not isinstance(project, Mapping):
        return None
    raw = project.get(EPISODE_TARGET_UNITS_FIELD)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if raw >= 1 else None


@dataclass(frozen=True)
class EpisodeTargetVolume:
    """Effective per-episode target size for episode planning and where it came from.

    When ``source`` is ``"units"`` it comes from the user's explicit ``episode_target_units``, and ``seconds`` and
    ``units_per_second`` are both ``None``; when it is ``"duration"``, ``units`` is the converted result and the two
    fields record the target duration and speech rate used for the conversion, so the wording can spell out the
    conversion.
    """

    units: int
    unit_noun: str
    source: Literal["units", "duration"]
    seconds: int | None = None
    units_per_second: float | None = None


def resolve_episode_target_volume(
    project: Mapping[str, Any] | None,
    *,
    language: str | None,
) -> EpisodeTargetVolume | None:
    """Resolve the effective per-episode target size for episode planning: explicit > converted from duration > ``None``.

    ``language`` is the project's ``source_language``, which determines the reading unit's measure word and the
    conversion speech rate (unregistered / missing languages use the default fallback of
    :mod:`lib.speech.speech_rate`). The conversion is "target seconds × speech rate", rounded; the lower bound of the
    valid range (10 seconds × 0.001 units / second) would round to 0, so 1 is used as the floor: a target size of 0 has
    no usable meaning for planning.
    """
    unit_noun = reading_unit_noun(language)
    explicit = project_episode_target_units(project)
    if explicit is not None:
        return EpisodeTargetVolume(units=explicit, unit_noun=unit_noun, source="units")

    seconds = project_episode_target_duration(project)
    if seconds is None:
        return None
    rate = speech_rate_units_per_second(language, project_speech_rate_override(project))
    return EpisodeTargetVolume(
        units=max(1, round(seconds * rate)),
        unit_noun=unit_noun,
        source="duration",
        seconds=seconds,
        units_per_second=rate,
    )
