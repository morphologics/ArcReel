"""Single source of truth for the per-episode target duration (seconds): field name, hard range, parsing on read.

An optional project-level setting, stored at the top level of ``project.json``. It describes the **expected size of
the whole episode's final cut**, a different scale from ``default_duration`` (the default seconds preference for a
single shot / unit): the former constrains "how many to split into", the latter "how long each is"; both are soft
preferences that content needs may override, with no hard blocking (for why hard creative limits are rejected see
``.out-of-scope/product-enforced-creative-limits.md``).

Ad projects do not hold this field: the episode size of ads / shorts is governed by the ``target_duration`` budget +
the ratio table, and having both would give shot planning two competing total-size rules at once. The ban follows the
same rule as the ban of ``default_duration`` on ad: on the rewrite side (REST PATCH, ``patch_project``) the field is
rejected as soon as it appears, including an explicit null, since null there is a "clear" action; on the create side
null means "not provided", equivalent to omitting it, neither persisted nor an error.

The write side (create / PATCH request models, the ``patch_project`` allowlist) and the read side share
``is_valid_episode_target_duration`` as the one yardstick; consumers only take the value via
``project_episode_target_duration``, not each reading the project.json field themselves.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

EPISODE_TARGET_DURATION_FIELD: str = "episode_target_duration"

#: Hard range of the per-episode target duration (closed interval, seconds). The loose range only catches obvious mis-entries (milliseconds,
#: minutes, or the length of the whole series entered); within the range no leaning hint is given: the exact value is a creative decision.
#: Lower bound 10 seconds: an "episode" shorter than this cannot fit one complete shortest-tier video unit plus one dialogue line, so it can only be a mis-entry.
#: Upper bound 600 seconds: ten minutes is already far beyond a short-video episode; longer final cut needs should be split into episodes rather than stretching one.
MIN_EPISODE_TARGET_DURATION: int = 10
MAX_EPISODE_TARGET_DURATION: int = 600


def is_valid_episode_target_duration(value: Any) -> bool:
    """Whether the value is an integer number of seconds within the hard range (``10 <= value <= 600``).

    Frontend input validation, request model validation, ``patch_project`` coercion and the read guard after
    persistence share this one yardstick. Only ``int`` is accepted: seconds are an integer quantity, and float values
    are always judged unusable rather than silently rounded, since silent rounding would make the setting the user sees
    differ from the effective value. ``bool`` is a subclass of ``int`` and is explicitly excluded, so a JSON ``true`` is
    not taken as 1 second.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    return MIN_EPISODE_TARGET_DURATION <= value <= MAX_EPISODE_TARGET_DURATION


def project_episode_target_duration(project: Mapping[str, Any] | None) -> int | None:
    """Parse the per-episode target duration from project.json; unset / dirty / out-of-range values all return ``None``.

    Returning ``None`` means "no target set": the script plan prompt does not inject this soft constraint and the review
    panel shows no comparison. The write side already rejects out-of-range values by the same yardstick; this guard is a
    read-time fallback against hand-edited project.json and historical dirty data: one broken preference field is not
    worth crashing an already-paid generation.
    """
    if not isinstance(project, Mapping):
        return None
    raw = project.get(EPISODE_TARGET_DURATION_FIELD)
    return raw if is_valid_episode_target_duration(raw) else None
