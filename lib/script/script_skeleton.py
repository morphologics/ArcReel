"""Single source of truth for script skeleton knowledge (zero-dependency leaf module).

Gathers the structural fact "how a script is organized by skeleton kind" in one place: a narrow table keyed by skeleton kind,
plus two resolvers that close off the interaction of the two axes content_mode / generation_mode.

- Narrow table ``SKELETONS``: the key is the entry array key in the script (``segments`` / ``scenes`` / ``shots`` /
  ``video_units``), the row ``Skeleton(id_field, chars_field)``. ``chars_field`` may be ``None``
  -- ``video_units`` has no per-entry character list (characters exist as ``@[name]`` mentions in the body ``text``,
  derived on read), and the table honestly declares the gap; consumers receiving ``None`` must decide explicitly (derive it
  themselves or declare it not applicable); no fake field name is provided that would make ``get()`` return empty.
- Canonical resolution ``resolve_declared_kind(content_mode, generation_mode)``: serves consumers that only have the project
  config at hand; inputs are the validated project-level content_mode and the project's declared generation_mode. **fail-loud** -- unknown/missing content_mode raises ``ValueError``, no silent fallback.
- Evidence-based resolution ``resolve_script_kind(script)``: serves consumers holding script data (edit / view / export),
  data shape first -- it answers "what does this script look like now", independent of the project declaration.
- Generation mode gate ``ensure_route_skeleton(script, content_mode, generation_mode)``: used by generation entry points;
  rejects when the script's actual skeleton and the skeleton required by the project's generation mode are not in the same family, with re-split guidance.

Behaviour is not in the table: validate hooks, Pydantic model mapping and edit whitelists are not in the registry; they stay local to each consumer.

Design rationale (including the explicitly rejected composite key / wide table / silent fallback) is in ``docs/adr/0045``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from arcreel_market_core.validation_messages import MessageRef, ValidationMessage
from lib.infra.validation_messages import default_translate

logger = logging.getLogger(__name__)

STORYBOARD_ITEM_ID_PATTERN = re.compile(r"^E\d+S\d+(?:_\d+)?$")

# Episode number prefix: only matches `E{digits}` immediately followed by S/U (S for segment/scene, U for video_unit),
# keeping the suffix (e.g. `E1S03_2` -> `E2S03_2`). The design contract is in lib/script/script_models.py.
_EPISODE_PREFIX_RE = re.compile(r"^E\d+(?=[SU])")


def rewrite_episode_prefix(item_id: object, episode: int) -> object:
    """Force the ``E{digits}`` prefix in an entry id to ``E{episode}``; non-strings or ids without the prefix are returned as is.

    A fallback for the LLM writing the wrong prefix even though the prompt injected the episode number. Rewriting before writing to
    disk and "which id the script plan entry fingerprint is filed under" are the same thing, so it lives with the skeleton's id
    knowledge and is shared by generation and staleness checks.
    """
    if not isinstance(item_id, str):
        return item_id
    rewritten, count = _EPISODE_PREFIX_RE.subn(f"E{episode}", item_id)
    if count and rewritten != item_id:
        logger.warning("episode prefix rewritten: %s → %s", item_id, rewritten)
    return rewritten


@dataclass(frozen=True)
class Skeleton:
    """Structural facts of a skeleton kind: per-item id field name / per-item character list field name (may be absent).

    The key (skeleton kind) is itself the entry array key in the script, so there is no separate items_key. ``chars_field`` of
    ``None`` means the skeleton has no per-entry character list field -- consumers receiving ``None`` must decide explicitly and must
    not ``get()`` it as an empty field name.
    """

    id_field: str
    chars_field: str | None


SKELETONS: dict[str, Skeleton] = {
    "segments": Skeleton("segment_id", "characters_in_segment"),
    "scenes": Skeleton("scene_id", "characters_in_scene"),
    "shots": Skeleton("shot_id", "characters_in_shot"),
    "video_units": Skeleton("unit_id", None),
}

# The i18n key of an entry label is derived from the skeleton kind -- driving the notification copy shared by shot-level events and
# stable identifiers are registered here. Both event paths must read the same table instead of each maintaining one.
SKELETON_ITEM_LABEL_KEYS: dict[str, str] = {
    "segments": "skeleton_segments",
    "scenes": "skeleton_scenes",
    "shots": "skeleton_shots",
    "video_units": "skeleton_video_units",
}

# An event's entity type is derived from the skeleton kind, from the same source as ``SKELETON_ITEM_LABEL_KEYS``. Drives the frontend
# grouping label mapping (``ENTITY_LABELS``): the three shot skeletons all show "shot", the reference-to-video skeleton shows "video
# unit". Values don't conflict with the existing ``entity_type`` enum (drama uses ``drama_scene`` to avoid grouping with the named entity ``scene``).
SKELETON_ENTITY_TYPES: dict[str, str] = {
    "segments": "segment",
    "scenes": "drama_scene",
    "shots": "shot",
    "video_units": "reference_unit",
}

# An event's anchor type is derived from the skeleton kind, with values aligned to the scroll target type guards of each frontend
# canvas: video_units map to ``reference_unit`` (the reference-to-video canvas selects and highlights the video unit by it), the rest
# to ``segment`` (narration/drama/ad share the timeline shot view, selecting entries by id).
SKELETON_ANCHOR_TYPES: dict[str, str] = {
    "segments": "segment",
    "scenes": "segment",
    "shots": "segment",
    "video_units": "reference_unit",
}


def _validate_registry() -> None:
    """Import-time table self-consistency check: all four skeletons present, fields valid. Fails at startup on error (same technique as ``docs/adr/0039``)."""
    expected = {"segments", "scenes", "shots", "video_units"}
    if set(SKELETONS) != expected:
        raise RuntimeError(f"SKELETONS kinds incomplete: expected {expected}, got {set(SKELETONS)}")
    for kind, skeleton in SKELETONS.items():
        if not skeleton.id_field:
            raise RuntimeError(f"SKELETONS[{kind!r}].id_field is invalid: {skeleton.id_field!r}")
        # chars_field of None is valid (video_units explicitly absent); an empty string is invalid.
        if skeleton.chars_field is not None and not skeleton.chars_field:
            raise RuntimeError(f"SKELETONS[{kind!r}].chars_field is invalid: {skeleton.chars_field!r}")
    for name, table in (
        ("SKELETON_ITEM_LABEL_KEYS", SKELETON_ITEM_LABEL_KEYS),
        ("SKELETON_ENTITY_TYPES", SKELETON_ENTITY_TYPES),
        ("SKELETON_ANCHOR_TYPES", SKELETON_ANCHOR_TYPES),
    ):
        if set(table) != expected:
            raise RuntimeError(f"{name} skeleton kinds incomplete: expected {expected}, got {set(table)}")


_validate_registry()


def resolve_declared_kind(content_mode: str | None, generation_mode: str | None) -> str:
    """Canonical resolution: determine the skeleton kind from the project's declared ``(content_mode, generation_mode)``.

    Inputs are the validated project-level content_mode and the project's declared generation_mode (``project.json`` field).

    - any content mode + ``generation_mode == "reference_video"`` -> ``video_units``
    - ``ad`` + ``storyboard`` -> ``shots``
    - ``narration`` -> ``segments``, ``drama`` -> ``scenes``
    - unknown/missing content_mode -> raises ``ValueError`` (fail-loud, no silent default to drama/narration)

    Serves consumers that only have the project config at hand; consumers holding a script dict that may lack fields use ``resolve_script_kind``.



    - ``ad`` + ``storyboard`` → ``shots``
    """
    if content_mode == "ad":
        return "video_units" if generation_mode == "reference_video" else "shots"
    if content_mode == "narration":
        return "video_units" if generation_mode == "reference_video" else "segments"
    if content_mode == "drama":
        return "video_units" if generation_mode == "reference_video" else "scenes"
    raise ValueError(f"Unknown or missing content_mode: {content_mode!r}")


def resolve_script_kind(script: dict[str, Any]) -> str:
    """Evidence-based resolution: determine the current shot array kind from a script dict.

    Returns ``"video_units"`` / ``"scenes"`` / ``"segments"`` / ``"shots"``.

    **Data shape only**: this resolution answers the evidence question "what does this script look like now", serving edit / view /
    export -- these capabilities must work for any script on disk, including mismatched scripts whose skeleton doesn't fit the project
    generation mode. If the project generation mode decided one-way instead, mismatched episodes would be completely unreachable via
    all MCP editing tools (``resolve_items`` returns an empty list, id-based edits all report "not found"), and the Agent seeing the
    error couldn't locate the cause either. Generation paths don't use this resolution: generation entry points dispatch by project
    generation mode, and mismatches are explicitly rejected by ``ensure_route_skeleton``.

    Decision order:
    1. ``video_units`` present and none of ``segments`` / ``scenes`` / ``shots`` present -> reference (prevents a stray
       ``video_units`` mistakenly stuffed into a storyboard script from hijacking the decision)
    2. ``content_mode`` is authoritative (``drama`` -> scenes, ``narration`` -> segments, ``ad`` -> shots)
    3. legacy compatibility for ``content_mode=narration`` with data under the ``scenes`` key (no ``segments``)
    4. when ``content_mode`` is missing, infer from which top-level keys exist

    ``script_structure_validator._select_model`` (structure validation) / ``script_editor.resolve_items``
    (editing core) / the unified write entry's metadata recomputation share this decision: one truth in one place, no drift.
    """
    if "video_units" in script and not any(k in script for k in ("segments", "scenes", "shots")):
        return "video_units"
    content_mode = script.get("content_mode")
    if content_mode == "ad":
        return "shots"
    if content_mode == "drama":
        return "scenes"
    if content_mode == "narration":
        # Malformed script compatibility: the legacy state where content_mode=narration but the data actually lives under the scenes key (no segments key)
        # -- fall back to reading scenes, rather than literally mapping content_mode to the non-existent segments.
        if "segments" not in script and "scenes" in script:
            return "scenes"
        return "segments"
    if "scenes" in script and "segments" not in script:
        return "scenes"
    if "shots" in script and "segments" not in script:
        return "shots"
    return "segments"


def resolve_kind_items(script: dict[str, Any], *, kind: str | None = None) -> tuple[Any, str, str]:
    """The single entry point for getting the entry array and its id field by skeleton kind: returns ``(items, id_field, kind)``.

    When ``kind`` is omitted it is decided from the script's data shape via ``resolve_script_kind`` (evidence-based resolution); a
    caller already holding a kind computed from the project declaration or the generation mode gate (return value of
    ``resolve_declared_kind`` / ``ensure_route_skeleton``) can pass it explicitly to skip repeated resolution.

    The returned entry value is ``script.get(kind)`` as is -- **no type check, no fallback of non-lists to an empty array**:
    ``None`` when the key is missing, and the illegal value as is when the key exists but isn't a list (including ``null``). This
    function only unifies the structural fact "which key, which id field"; whether a dirty value should fail loud or degrade, and
    whether an empty array is valid, is each consumer path's own policy, belonging to the caller, not closed off here. The character
    reference field inside entries (``chars_field``) is not entry access and is still looked up directly in ``SKELETONS``.
    """
    resolved_kind = kind if kind is not None else resolve_script_kind(script)
    return script.get(resolved_kind), SKELETONS[resolved_kind].id_field, resolved_kind


# Skeleton family required by the generation mode: reference-to-video needs ``video_units``, other modes need a shot-family skeleton
# (``segments`` / ``scenes`` / ``shots``). Differences within a family (e.g. the historical form of narration data under the ``scenes``
# key) are not a mismatch; only crossing families is -- crossing families means the array the generation side needs to read isn't in the script at all.
_REFERENCE_ROUTE_SKELETON = "video_units"
_STORYBOARD_ROUTE_SKELETONS = ("segments", "scenes", "shots")


class SkeletonRouteMismatchError(ValueError):
    """The script skeleton and the project generation mode are not in the same family -- generation refused.

    The only way out for a mismatched script is re-split and regenerate: the generation mode is locked at creation, and a script cannot
    switch family in place. View / edit / export don't pass through this gate, so mismatched scripts remain readable, editable and exportable.

    ``actual`` of ``None`` means the script has no skeleton array at all (malformed or half-finished script), worded separately from
    "has an array but of another family" -- the latter needs a re-split to switch family, the former needs content split out first.
    """

    def __init__(self, *, expected: str, actual: str | None, generation_mode: str | None) -> None:
        self.expected = expected
        self.actual = actual
        guidance = "reference" if expected == _REFERENCE_ROUTE_SKELETON else "storyboard"
        params: dict[str, Any] = {
            "route": MessageRef(
                "val_route_reference_video" if generation_mode == "reference_video" else "val_route_storyboard"
            ),
            "expected": expected,
            "expected_noun": MessageRef(f"val_skeleton_noun_{expected}"),
        }
        if actual is not None:
            params["actual"] = actual
            params["actual_noun"] = MessageRef(f"val_skeleton_noun_{actual}")
        self._message = ValidationMessage(
            f"val_skeleton_mismatch_{guidance}_{'known' if actual is not None else 'none'}",
            params,
        )
        super().__init__()

    def __str__(self) -> str:
        return self._message.render(default_translate)

    def to_validation_message(self) -> ValidationMessage:
        """Structured form, for the validator to report the mismatch to the user in the request language."""
        return self._message


def ensure_route_skeleton(script: dict[str, Any], content_mode: str | None, generation_mode: str | None) -> str:
    """Generation mode gate at generation entry points: confirm the script skeleton belongs to the family required by the project generation mode, and return the script's actual skeleton kind.

    Generation dispatch always follows the project generation mode (``resolve_declared_kind``); the script itself carries no generation
    mode information. For a script whose skeleton mismatches the generation mode, the array that generation needs doesn't exist, and
    neither silently downgrading nor quietly switching paths is acceptable -- it is explicitly rejected here with re-split guidance.

    The criterion is "is the array the generation mode needs to read present", not "does the evidence-based answer equal the declared
    value"; both directions are judged symmetrically by key presence:

    - Reference-to-video only asks whether the ``video_units`` key is present. When a script also has leftover shot-family arrays,
      evidence-based resolution answers ``segments`` by shape first, but the reference-to-video generation side reads exactly
      ``video_units``, and leftover arrays get no vote (cost estimation uses the same rule: ``is_reference_video_project`` decides
      the path, shape doesn't vote).
    - Storyboard mode only asks whether one of ``segments`` / ``scenes`` / ``shots`` is present. Historical form differences within
      the family (narration data under the ``scenes`` key) are let through as is and the evidence-based answer is returned unchanged;
      the gate only handles cross-family cases. But when all three keys are missing it cannot pass -- ``resolve_script_kind`` would
      synthesize an in-family answer from ``content_mode``, and following it, storyboard enqueueing would land in the fake success

    Both branches only ask whether the key is present, not the value's type: dirty data like ``"video_units": {}`` is a type error,
    not a generation mode mismatch; reporting it belongs to the downstream "must be an array" validation, and the gate doesn't overstep
    (otherwise it would report self-contradictory copy like "requires video_units, currently video_units").

    Raises:
        SkeletonRouteMismatchError: the script skeleton isn't in the family required by the generation mode, or the script has no skeleton array.
        ValueError: content_mode unknown or missing (fail-loud from ``resolve_declared_kind``).






    Raises:
    """
    expected = resolve_declared_kind(content_mode, generation_mode)
    has_reference = _REFERENCE_ROUTE_SKELETON in script
    has_storyboard = any(key in script for key in _STORYBOARD_ROUTE_SKELETONS)
    if expected == _REFERENCE_ROUTE_SKELETON:
        if has_reference:
            return _REFERENCE_ROUTE_SKELETON
        actual = resolve_script_kind(script) if has_storyboard else None
    else:
        if has_storyboard:
            return resolve_script_kind(script)
        actual = _REFERENCE_ROUTE_SKELETON if has_reference else None
    raise SkeletonRouteMismatchError(expected=expected, actual=actual, generation_mode=generation_mode)
