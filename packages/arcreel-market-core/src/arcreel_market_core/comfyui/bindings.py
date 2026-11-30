"""Catalog of semantic keys for node bindings, read by inference, validation, and runtime value filling alike.

Semantic keys share naming with declarative endpoints (``prompt`` / ``start_image`` / ``reference_images`` ...), so the
same dimension has the same name under both ``kind`` values. Which keys belong to which media type is a fact held in
the catalog, rather than an ``if media_type == "image"`` written in each place; allowlist drift would make a binding
that passed at save time fail at fill time.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from .workflow import node_inputs

logger = logging.getLogger(__name__)

# All semantic keys available to video endpoints, and also the closed key set of ``bindings`` in the schema.
VIDEO_BINDING_KEYS = (
    "prompt",
    "negative_prompt",
    "start_image",
    "end_image",
    "reference_audio",
    "reference_images",
    "aspect_ratio",
    "width",
    "height",
    "frames",
    "fps",
    "seed",
    "output",
)

# Semantic keys available to image endpoints: no first/last frames, and no frame count or frame rate, the two time-axis dimensions.
IMAGE_BINDING_KEYS = (
    "prompt",
    "negative_prompt",
    "reference_images",
    "aspect_ratio",
    "width",
    "height",
    "seed",
    "output",
)

BINDING_KEYS_BY_MEDIA_TYPE: dict[str, frozenset[str]] = {
    "image": frozenset(IMAGE_BINDING_KEYS),
    "video": frozenset(VIDEO_BINDING_KEYS),
}

# Semantic keys that both media types must bind: without a prompt there is nothing to write from, and without an artifact there is no final output to fetch.
REQUIRED_BINDING_KEYS = ("prompt", "output")


def targets_of(raw: object) -> tuple[Mapping[str, Any], ...]:
    """Target list of one semantic key.

    Of the three states, "empty list" and "key missing" have the same shape here: both mean "no targets", differing only
    in whether inference should be rerun on import, and unrelated to filling, validation, or capability derivation.
    Non-list values and non-object items in the list are dropped together; the schema already blocks the shape before
    save time, so this only guarantees that every item the read side gets is usable as an entry.
    """
    if not isinstance(raw, list):
        return ()
    return tuple(target for target in raw if isinstance(target, Mapping))


def literal_of(workflow: Mapping[str, Any], target: Mapping[str, Any]) -> object:
    """Current literal value of a target; ``None`` if the node or field is no longer in the graph.

    Filling, validation, and capability derivation read the same literal value, so the criterion lives in only one place.
    If the three consumers each wrote their own, boundaries such as "the node is not in the graph" would sooner or later
    be judged differently, when they should reach the same conclusion for the same workflow.
    """
    node = workflow.get(str(target["node"]))
    name = target.get("input")
    if not isinstance(node, Mapping) or not isinstance(name, str):
        return None
    return node_inputs(node).get(name)


def int_literal_of(workflow: Mapping[str, Any], target: Mapping[str, Any]) -> int | None:
    """Takes the literal value as an integer; booleans do not count, because ``True`` is a subclass of ``int`` and would silently become 1 if used as a size or frame count."""
    raw = literal_of(workflow, target)
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else None


def positive_number(raw: object) -> float | None:
    """A positive number, otherwise ``None``. Frame rates and sizes only make sense when positive."""
    return float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) and raw > 0 else None


def bound_fps(workflow: Mapping[str, Any], bindings: Mapping[str, Any]) -> float | None:
    """Frame rate this workflow actually uses, as read from the read-only ``fps`` bindings.

    When multiple read-only bindings read different literal values, the first is taken: that is a self-contradictory
    definition, already blocked at save time by ``comfyui_fps_conflict`` (``arcreel_market_core/comfyui/validator.py``),
    so only stored data reaches here. Any pick is a guess, and taking the first at least keeps filling and derivation
    consistent.
    """
    for target in targets_of(bindings.get("fps")):
        fps = positive_number(literal_of(workflow, target))
        if fps is not None:
            return fps
    return None


def fps_literals(workflow: Mapping[str, Any], bindings: Mapping[str, Any]) -> list[float]:
    """Positive literal values read by all read-only ``fps`` bindings, in binding order."""
    return [
        value for target in targets_of(bindings.get("fps")) if (value := positive_number(literal_of(workflow, target)))
    ]


def step_of(target: Mapping[str, Any]) -> int:
    """Step declared by the entry; treated as 1 if undeclared, since no step is assumed on the workflow author's behalf when there is no step information."""
    raw = target.get("step")
    return raw if isinstance(raw, int) and raw >= 1 else 1


def align_frames(frames: int, step: int) -> int:
    """Aligns downward to ``frames ≡ 1 (mod step)``, with a lower bound of ``1 + step``.

    The lower bound is only logged, not raised as an error: when the duration is too short to make up even one step,
    submitting the minimum valid frame count still produces a video, and rejecting the generation would be worse than
    letting the user see a final cut shorter than expected.

    Filling and capability derivation share this: the former writes the frame count from it, and the latter uses it to
    decide "after this tier is selected, is it still the same graph as before".
    """
    aligned = frames - (frames - 1) % step
    if aligned < 1 + step:
        logger.info("Frame count %d is below the minimum valid value for step %d; submitting %d", frames, step, 1 + step)
        return 1 + step
    return aligned
