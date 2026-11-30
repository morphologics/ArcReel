"""Projection of script plan entries into final script entries.

At content review the whole script plan is converted into the final script (``ScriptGenerator.materialize_script_plan``); legacy
project migration reads the same projection when backfilling final scripts and fields. Both use this module to pick the
variant, normalize entries and project the content layer, instead of each writing its own.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ValidationError

from lib.script.script_models import NarrationScriptPlanDraft, ReferenceScriptPlanDraft
from lib.script.script_skeleton import SKELETONS

#: script_plan variants: drama / narration (by content_mode) + reference_video (by the project's generation mode,
#: across content_modes). Determines the script_plan file name and the structure validation model; all three share the same content review.
#: ``lib.script.script_review`` re-exports it from this module rather than keeping its own copy.
ScriptPlanKind = Literal["drama", "narration", "reference_video"]


@dataclass(frozen=True, slots=True)
class ScriptPlanVariant:
    """All variant-specific values of one script plan variant."""

    skeleton_kind: str
    #: Entry array key in this variant's intermediate file. Named differently from ``skeleton_kind`` (the script-side key): the
    #: reference-to-video plan file uses ``units``, while the script uses ``video_units``.
    plan_items_key: str
    #: Draft model of this variant's intermediate file, used to normalize entries when reading the plan. ``None`` for drama: it has
    #: no draft model and consumes the raw dict.
    draft_model: type[BaseModel] | None
    #: Fields **kept** when projecting a plan entry into the script entry's content layer; ``None`` means the whole entry passes through.
    script_fields: tuple[str, ...] | None = None


PLAN_VARIANTS: dict[str, ScriptPlanVariant] = {
    "drama": ScriptPlanVariant(skeleton_kind="scenes", plan_items_key="scenes", draft_model=None),
    "narration": ScriptPlanVariant(
        skeleton_kind="segments",
        plan_items_key="segments",
        draft_model=NarrationScriptPlanDraft,
    ),
    "reference_video": ScriptPlanVariant(
        skeleton_kind="video_units",
        plan_items_key="units",
        draft_model=ReferenceScriptPlanDraft,
        script_fields=("unit_id", "text", "duration_seconds", "source_text"),
    ),
}


def plan_variant(kind: ScriptPlanKind) -> ScriptPlanVariant:
    """Variant record; unknown variants fail loud."""

    variant = PLAN_VARIANTS.get(kind)
    if variant is None:
        raise ValueError(f"Unknown script plan variant: {kind!r}")
    return variant


def entry_id_field(kind: ScriptPlanKind) -> str:
    """Name of this variant's id field on script entries."""

    return SKELETONS[plan_variant(kind).skeleton_kind].id_field


def plan_entry_content(kind: ScriptPlanKind, entry: Mapping[str, object]) -> dict[str, object]:
    """Script plan entry -> content layer of the script entry (without the visual layer).

    drama / narration pass through whole (drama's ``scene_description`` thus goes into the final script as the visual base for
    prompt authoring); reference-to-video takes only ``unit_id`` / ``text`` / ``duration_seconds`` / ``source_text``. Returns a
    new dict without modifying the input in place.
    """

    variant = plan_variant(kind)
    if variant.script_fields is not None:
        return {field: entry[field] for field in variant.script_fields if field in entry}
    return dict(entry)


def plan_entries_from_document(kind: ScriptPlanKind, document: object) -> list[dict[str, object]]:
    """Script plan intermediate file content -> entry list; return an empty list when the shape doesn't match or normalization fails.

    narration / reference_video entries are first normalized by their draft models (``model_validate`` + ``model_dump``), which
    fills in legacy intermediate files that omitted default fields (reference units without ``source_text``, shots without
    ``segment_break``). drama has no draft model; object entries are returned as is.
    """

    variant = plan_variant(kind)
    items_key = variant.plan_items_key
    if not isinstance(document, Mapping):
        return []
    entries = document.get(items_key)
    if not isinstance(entries, list):
        return []
    raw_entries = [entry for entry in entries if isinstance(entry, dict)]
    draft_model = variant.draft_model
    if draft_model is None or not raw_entries:
        return raw_entries
    try:
        draft = draft_model.model_validate({items_key: raw_entries})
    except ValidationError:
        return []
    return [item.model_dump() for item in getattr(draft, items_key)]


__all__ = [
    "PLAN_VARIANTS",
    "ScriptPlanKind",
    "ScriptPlanVariant",
    "entry_id_field",
    "plan_entries_from_document",
    "plan_entry_content",
    "plan_variant",
]
