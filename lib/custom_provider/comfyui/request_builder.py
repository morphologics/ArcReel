"""Building the workflow actually sent: fill values into a deep copy of the base by node bindings, convert size and
frame count, set the seed, adjust the graph by image count.

Turning a generation request into a workflow ComfyUI can accept takes four conversions: the project only gives an
aspect ratio and resolution tier, the workflow wants pixels; the project only gives a duration, the workflow wants a
frame count; the seed is random or kept per the binding entry's policy; when there are fewer reference images than
slots reserved in the workflow, the extra image-loading nodes must be deleted together with their downstream rather
than repeating the last image. All four depend only on the inputs -- no config reads, no database, no requests;
material upload is done by the caller beforehand, and what is passed in are reference names the server already knows.

The base is never modified: ``definition["workflow"]`` is the single source of truth for this endpoint, and every
submission deep-copies it before filling. The output is returned together with ``workflow_sha256``; the same inputs
built twice give the same digest, so preview requests and real submissions can be compared by it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from random import Random
from typing import Any

from arcreel_market_core.aspect_size import (
    DEFAULT_SHORT_EDGE,
    IMAGE_TIER_SHORT_EDGE,
    VIDEO_TIER_SHORT_EDGE,
    aspect_size,
)
from arcreel_market_core.aspect_size import resolution_to_short_edge as short_edge_of_resolution
from arcreel_market_core.comfyui.bindings import align_frames, step_of
from arcreel_market_core.comfyui.bindings import bound_fps as _bound_fps
from arcreel_market_core.comfyui.bindings import int_literal_of as _int_literal
from arcreel_market_core.comfyui.bindings import literal_of as _literal
from arcreel_market_core.comfyui.bindings import positive_number as _positive_number
from arcreel_market_core.comfyui.bindings import targets_of as _targets
from arcreel_market_core.comfyui.workflow import is_link, node_inputs
from lib.prompts.prompt_utils import append_avoid_text, split_avoid_lines

from .audio_inputs import apply_reference_audio
from .capabilities import native_duration, size_is_fixed
from .failures import IMAGE_DROP_UNSUPPORTED, ComfyuiError
from .inference_rules import InferenceRules, MergeNode, load_inference_rules

logger = logging.getLogger(__name__)

#: Upper bound (exclusive) of the random seed range: the seed input of ComfyUI samplers takes a 32-bit unsigned integer.
SEED_UPPER_BOUND = 2**32

_DEFAULT_SEED_POLICY = "random"


@dataclass(frozen=True)
class MediaInputs:
    """Material reference names actually included in this generation: the ``subfolder/name`` from the server's upload
    response (just ``name`` without a subfolder), assembled by the caller after upload.

    ``None`` versus an empty sequence means "not given this time", unrelated to "this endpoint does not support it" --
    the latter is decided by the binding's three states.
    """

    start_image: str | None = None
    end_image: str | None = None
    reference_images: Sequence[str] = ()
    reference_audio_files: Sequence[str] = ()


@dataclass(frozen=True)
class BuiltWorkflow:
    """Output of one build: the workflow to send, its digest, and the resolved values of the three conversions.

    ``width`` / ``height`` / ``frames`` / ``seed`` being ``None`` means that dimension has no binding and the
    workflow's literal value applies. The endpoint test preview request explains the conversions from these items, and
    ``dropped_nodes`` tells which nodes this graph adjustment deleted, so they are returned with the workflow rather than
    only kept in logs.

    ``negative_prompt`` is the exclusion text split out of the prompt body itself, not the final value of the negative
    node -- the latter also carries the literal value the workflow author wrote there, and when no negative input is
    bound not a single character is written into it.
    """

    workflow: dict[str, Any]
    workflow_sha256: str
    seed: int | None = None
    width: int | None = None
    height: int | None = None
    frames: int | None = None
    negative_prompt: str = ""
    dropped_nodes: tuple[str, ...] = ()


def build_workflow(
    definition: Mapping[str, Any],
    *,
    prompt: str,
    aspect_ratio: str,
    resolution: str | None = None,
    duration_seconds: float | None = None,
    media: MediaInputs | None = None,
    seed: int | None = None,
    rng: Random | None = None,
) -> BuiltWorkflow:
    """Build the workflow to send from a ComfyUI endpoint definition and one generation request.

    ``rng`` is the injection point for the random seed, defaulting in production to the module-level
    :class:`~random.Random`; ``seed`` is the request's own seed (image requests may specify one); it overrides random
    but not the ``keep`` policy -- when the author declares the literal value kept, a seed in the request should not
    silently change this workflow's intended behaviour.

    Adjust the graph first, then fill values: deleting nodes changes the shape of the graph, while filling only knows
    node ids and field names; filling on an incomplete graph would just write values into a node about to disappear.
    """
    workflow = deepcopy(dict(definition["workflow"]))
    bindings: Mapping[str, Any] = definition.get("bindings") or {}
    media_type = "image" if definition.get("media_type") == "image" else "video"

    media = media or MediaInputs()
    audio_dropped = apply_reference_audio(workflow, bindings, media.reference_audio_files)
    dropped = audio_dropped + _apply_media(workflow, bindings, media, load_inference_rules(media_type))
    for target in _targets(bindings.get("aspect_ratio")):
        value = target["values"].get(aspect_ratio)
        if value is None:
            raise ComfyuiError("comfyui_aspect_ratio_unmapped", aspect_ratio=aspect_ratio, node=target["node"])
        _write_one(workflow, target, value)

    body, avoid_text = split_avoid_lines(prompt)
    _write_all(workflow, _targets(bindings.get("prompt")), body)
    _write_negative_prompt(workflow, bindings.get("negative_prompt"), avoid_text)
    width, height = _write_size(workflow, bindings, aspect_ratio=aspect_ratio, resolution=resolution, media=media_type)
    driven = duration_seconds if duration_seconds is not None and native_duration(definition) is not None else None
    frames = _write_frames(workflow, bindings, duration_seconds=driven)
    actual_seed = _write_seed(workflow, bindings, requested=seed, rng=rng or Random())

    return BuiltWorkflow(
        workflow=workflow,
        workflow_sha256=workflow_sha256(workflow),
        seed=actual_seed,
        width=width,
        height=height,
        frames=frames,
        negative_prompt=avoid_text,
        dropped_nodes=dropped,
    )


def workflow_sha256(workflow: Mapping[str, Any]) -> str:
    """Content digest of a workflow.

    SHA-256 over canonical JSON (sorted keys, no extra whitespace, non-ASCII as is): the same content gives the same
    digest regardless of dict insertion order, so preview requests and real submissions, and two builds, are comparable.
    """
    canonical = json.dumps(workflow, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _mutable_inputs(node: Any) -> dict[str, Any]:
    """Get a node's writable ``inputs``. If ``inputs`` is missing or misshaped, add an empty table in place."""
    if not isinstance(node, dict):
        return {}
    inputs = node.get("inputs")
    if not isinstance(inputs, dict):
        inputs = {}
        node["inputs"] = inputs
    return inputs


def _write_one(workflow: dict[str, Any], target: Mapping[str, Any], value: object) -> None:
    """Write one value into one target. Skip if the target node has already disappeared in graph adjustment; never create nodes."""
    node_id = str(target["node"])
    name = target.get("input")
    if node_id not in workflow or not isinstance(name, str):
        logger.debug("Skipping fill: node %s input %r is no longer in the submitted workflow", node_id, name)
        return
    _mutable_inputs(workflow[node_id])[name] = value


def _write_all(workflow: dict[str, Any], targets: Sequence[Mapping[str, Any]], value: object) -> None:
    """Write the same value into all targets of a semantic key.

    Takes an already normalised sequence of entries and does not normalise again internally: the caller already holds
    the result of :func:`_targets`, and if the function took the raw value again there would be ambiguity about which
    kind was passed in -- passing in a normalised result would then be judged misshaped and the whole batch dropped.
    """
    for target in targets:
        _write_one(workflow, target, value)


def _write_negative_prompt(workflow: dict[str, Any], targets: object, avoid_text: str) -> None:
    """Append the exclusions split out of the prompt body after the negative node's literal value.

    When unbound (empty list or missing key) fill nothing: the exclusions were already removed from the body when
    splitting, this workflow has no negative input, and stuffing them back into the body would describe "what must not
    appear" to the model as "what should appear".
    """
    for target in _targets(targets):
        literal = _literal(workflow, target)
        _write_one(workflow, target, append_avoid_text(literal if isinstance(literal, str) else "", avoid_text))


def _write_size(
    workflow: dict[str, Any],
    bindings: Mapping[str, Any],
    *,
    aspect_ratio: str,
    resolution: str | None,
    media: str,
) -> tuple[int | None, int | None]:
    """Derive width and height from the project aspect ratio and resolution tier, align down per entry by its step, then write.

    ``round_to`` takes the least common multiple of all steps on both width and height:
    :func:`~arcreel_market_core.aspect_size.aspect_size` produces width and height that are integer multiples of it, so
    each entry's step divides them naturally, with zero aspect error. Before writing, still align down once more by the
    entry's step -- alignment is a constraint of that workflow input itself, and whether it holds should not depend on how
    ``round_to`` happens to be chosen.

    When no resolution is selected, the short side takes the smaller of the workflow's literal width and height: the
    workflow's native size is the tier the author tuned; the aspect ratio still follows the project. If the literal
    values cannot be read as integers, fall back to the cross-backend default short side.

    Whether the size dimension can be driven goes through the single criterion
    :func:`~lib.custom_provider.comfyui.capabilities.size_is_fixed` -- the UI uses it to disable the resolution
    selector, filling uses it to decide whether to write; the two don't each have their own copy. When only one side is
    bound it counts as fixed: the derived size could only be written to the bound side, the other side stays the
    workflow's literal value, and the resulting aspect ratio would be neither native nor what the user wanted.
    """
    if size_is_fixed(bindings):
        return None, None
    width_targets = _targets(bindings.get("width"))
    height_targets = _targets(bindings.get("height"))

    round_to = math.lcm(*[step_of(target) for target in (*width_targets, *height_targets)])
    tier_map = IMAGE_TIER_SHORT_EDGE if media == "image" else VIDEO_TIER_SHORT_EDGE
    if resolution and resolution.strip():
        short_edge = short_edge_of_resolution(resolution, tier_map=tier_map)
    else:
        short_edge = _literal_short_edge(workflow, width_targets, height_targets)

    width, height = aspect_size(aspect_ratio, short_edge, round_to=round_to)
    written_width = _write_stepped(workflow, width_targets, width)
    written_height = _write_stepped(workflow, height_targets, height)
    return written_width, written_height


def _literal_short_edge(
    workflow: Mapping[str, Any],
    width_targets: Sequence[Mapping[str, Any]],
    height_targets: Sequence[Mapping[str, Any]],
) -> int:
    literals = [
        value
        for target in (*width_targets, *height_targets)
        if (value := _int_literal(workflow, target)) is not None and value > 0
    ]
    if not literals:
        logger.info("No resolution chosen and the workflow's literal width/height are not integers, using fallback short edge %d", DEFAULT_SHORT_EDGE)
        return DEFAULT_SHORT_EDGE
    return min(literals)


def _write_stepped(workflow: dict[str, Any], targets: Sequence[Mapping[str, Any]], value: int) -> int | None:
    """Write a derived size after aligning it down to each entry's step; return the last value written."""
    written: int | None = None
    for target in targets:
        written = _align_down(value, step_of(target))
        _write_one(workflow, target, written)
    return written


def _align_down(value: int, step: int) -> int:
    """Align down to an integer multiple of ``step``, with a floor of one ``step`` -- submitting a zero size is sure to fail."""
    return max(step, value - value % step)


def _write_frames(
    workflow: dict[str, Any], bindings: Mapping[str, Any], *, duration_seconds: float | None
) -> int | None:
    """Convert duration and frame rate to a frame count and write it.

    ``frames = round(duration × fps) + 1``: ComfyUI video models count frames as "first frame + some intervals", so 1
    second at 24 fps is 25 frames, not 24. The frame rate preferably comes from the literal value read by the read-only
    ``fps`` binding -- that is the rate this workflow really uses; without that binding take the constant hand-filled on
    the ``frames`` entry. If neither exists don't write: changing the frame count based on a guessed frame rate is more
    likely to produce a wrong clip length than letting the workflow keep its own literal value.

    For frame counts, step means ``frames ≡ 1 (mod step)`` (4n+1 / 8n+1 and the like), aligned down with a floor of ``1 + step``.

    ``duration_seconds`` being ``None`` means "this dimension is not driven by this request"; the caller passes it when
    the endpoint cannot offer duration options: in that case the workflow's literal frame count is kept as is.
    """
    targets = _targets(bindings.get("frames"))
    if not targets or duration_seconds is None:
        return None

    bound_fps = _bound_fps(workflow, bindings)
    written: int | None = None
    for target in targets:
        fps = bound_fps if bound_fps is not None else _positive_number(target.get("fps"))
        if fps is None:
            logger.info("Frame count not written: no read-only fps binding and no frame rate entered for the entry")
            continue
        step = step_of(target)
        written = align_frames(round(duration_seconds * fps) + 1, step)
        _write_one(workflow, target, written)
    return written


def _write_seed(
    workflow: dict[str, Any], bindings: Mapping[str, Any], *, requested: int | None, rng: Random
) -> int | None:
    """Determine the seed by each entry's policy and write it; return the seed actually in effect this time.

    ``random`` entries get the same value: multiple samplers in one workflow (MoE's dual sampler is a common shape) share
    one seed; randomising each sampler separately would make one generation irreproducible. ``keep`` entries are not
    touched by a single byte, and even the request's own seed does not override them -- the author declaring the
    literal value kept is this workflow's intended behaviour.

    The return value is "the seed actually in effect" rather than "the generated seed": when all are ``keep`` the literal
    value is returned, so what the version metadata records is the number really needed to rerun this version.
    """
    targets = _targets(bindings.get("seed"))
    if not targets:
        return None
    rolling = [target for target in targets if target.get("policy", _DEFAULT_SEED_POLICY) == _DEFAULT_SEED_POLICY]
    if not rolling:
        return next((value for target in targets if (value := _int_literal(workflow, target)) is not None), None)

    value = requested if requested is not None else rng.randrange(SEED_UPPER_BOUND)
    for target in rolling:
        _write_one(workflow, target, value)
    return value


def _apply_media(
    workflow: dict[str, Any], bindings: Mapping[str, Any], media: MediaInputs, rules: InferenceRules
) -> tuple[str, ...]:
    """Fill in the materials provided this time, and delete image-loading nodes with no material to fill, together with their downstream.

    First/end frames and reference images all require graph adjustment when "bound but no value given this time": an
    image-loading node left in the graph would read an image from last time by the workflow's literal filename, the
    model would generate from it, and the user would see a first frame they never chose.
    """
    doomed: list[str] = []
    for key, value in (("start_image", media.start_image), ("end_image", media.end_image)):
        targets = _targets(bindings.get(key))
        if value is not None:
            _write_all(workflow, targets, value)
        else:
            doomed.extend(str(target["node"]) for target in targets)
    doomed.extend(
        _apply_reference_images(workflow, _targets(bindings.get("reference_images")), media.reference_images, rules)
    )
    if not doomed:
        return ()
    return _drop_nodes(workflow, doomed, output_nodes=_output_nodes(bindings), rules=rules)


def _apply_reference_images(
    workflow: dict[str, Any],
    targets: Sequence[Mapping[str, Any]],
    values: Sequence[str],
    rules: InferenceRules,
) -> list[str]:
    """Fill reference images by count; return the image-loading nodes to delete.

    When there are fewer images than slots, delete the extra slots rather than repeating the last image -- a repeated
    image makes the model treat it as a subject emphasised twice. The precondition is recognising the input the slot is
    wired to: ``consumer`` is the landing recorded when the binding was saved, and the graph can only be adjusted when
    it lands on an optional input or a pairwise merge node. No recorded ``consumer``, or one landing outside these two
    tables, counts as unrecognised -- then fall back to repeating the last image, preferring a skewed composition over
    removing a required input on a guess and having ComfyUI report ``node_errors`` on submission. Inference already gave
    a note by the same criterion when this binding was saved. When no image is given at all there is nothing to repeat,
    and the image-loading nodes keep the base's literal values.
    """
    filled = min(len(targets), len(values))
    for index in range(filled):
        _write_one(workflow, targets[index], values[index])
    spare = targets[filled:]
    if not spare:
        return []
    if any(not _adjustable(target, rules) for target in spare):
        logger.info("%d reference image slots and %d images this time, but a slot's consumer cannot take a changed image, skipping", len(targets), len(values))
        if values:
            _write_all(workflow, spare, values[-1])
        return []
    return [str(target["node"]) for target in spare]


def _adjustable(target: Mapping[str, Any], rules: InferenceRules) -> bool:
    """Can this reference image slot adjust the graph when there are fewer images."""
    consumer = target.get("consumer")
    if not isinstance(consumer, Mapping):
        return False
    class_type = consumer.get("class_type")
    input_name = consumer.get("input")
    if not isinstance(class_type, str) or not isinstance(input_name, str):
        return False
    return rules.adjustable_input(class_type, input_name)


def _output_nodes(bindings: Mapping[str, Any]) -> frozenset[str]:
    return frozenset(str(target["node"]) for target in _targets(bindings.get("output")))


def _drop_nodes(
    workflow: dict[str, Any], seeds: Sequence[str], *, output_nodes: frozenset[str], rules: InferenceRules
) -> tuple[str, ...]:
    """Delete the given nodes, cascading forward to downstream and cleaning up backward the upstream that only fed them.

    Forward handling has three cases by node type (criteria in the optional input and merge node sections of the
    inference rule table): drop the key for inputs allowed to be absent, bypass pairwise merge nodes, otherwise delete it
    too and keep cascading. Reaching the artifact node in the cascade is a failure: the final video chain itself depends
    on this image, and submitting a workflow missing it would only buy a remote error plus a wait.
    """
    deleted: list[str] = []
    orphan_candidates: set[str] = set()
    pending = list(seeds)
    while pending:
        node_id = pending.pop()
        if node_id not in workflow:
            continue
        if node_id in output_nodes:
            raise ComfyuiError(IMAGE_DROP_UNSUPPORTED, node=node_id)
        orphan_candidates.update(_link_sources(workflow[node_id]))
        del workflow[node_id]
        deleted.append(node_id)
        pending.extend(_detach_consumers(workflow, node_id, output_nodes, deleted, orphan_candidates, rules))
    _prune_orphans(workflow, orphan_candidates, pinned=output_nodes, deleted=deleted)
    return tuple(deleted)


def _detach_consumers(
    workflow: dict[str, Any],
    node_id: str,
    output_nodes: frozenset[str],
    deleted: list[str],
    orphan_candidates: set[str],
    rules: InferenceRules,
) -> list[str]:
    """Handle all downstream nodes referencing the node just deleted; return those that must be deleted as well."""
    doomed: list[str] = []
    for consumer_id in list(workflow):
        consumer = workflow.get(consumer_id)
        if consumer is None:
            continue
        inputs = _mutable_inputs(consumer)
        names = [name for name, raw in inputs.items() if _refers_to(raw, node_id)]
        if not names:
            continue
        class_type = str(consumer.get("class_type") or "")
        merge = rules.merge_node(class_type)
        for name in names:
            if rules.is_optional_input(class_type, name):
                del inputs[name]
            elif merge is not None and name in merge.inputs and consumer_id not in output_nodes:
                if _bypass_merge(workflow, consumer_id, merge, name, deleted, orphan_candidates):
                    break
                doomed.append(consumer_id)
            else:
                doomed.append(consumer_id)
    return doomed


def _bypass_merge(
    workflow: dict[str, Any],
    merge_id: str,
    merge: MergeNode,
    dropped: str,
    deleted: list[str],
    orphan_candidates: set[str],
) -> bool:
    """Remove a pairwise merge node from the graph and rewire its downstream to the remaining branch.

    It can only be removed if the remaining branch is a link still connected to a live node. Two cases cannot be
    removed, and the node must be deleted too and the cascade continued: with a literal value there is no "upstream" to
    rewire to; when both inputs are wired to the same image-loading node, "the remaining branch" points exactly at the
    node just deleted, and rewiring to it would leave the downstream with a dangling link while this workflow still gets
    submitted.

    No new nodes are added; only downstream references change.
    """
    inputs = _mutable_inputs(workflow[merge_id])
    first, second = merge.inputs
    survivor = _as_link(inputs.get(second if dropped == first else first))
    if survivor is None or str(survivor[0]) not in workflow:
        return False
    for other_id in list(workflow):
        if other_id == merge_id:
            continue
        other_inputs = _mutable_inputs(workflow[other_id])
        for name, raw in list(other_inputs.items()):
            if _refers_to(raw, merge_id):
                other_inputs[name] = list(survivor)
    orphan_candidates.update(_link_sources(workflow[merge_id]))
    del workflow[merge_id]
    deleted.append(merge_id)
    return True


def _prune_orphans(
    workflow: dict[str, Any], candidates: set[str], *, pinned: frozenset[str], deleted: list[str]
) -> None:
    """Backward cleanup: upstream nodes that only fed deleted nodes are deleted along with them.

    Candidates only come from the linked upstream of deleted nodes, not "every node in the graph without downstream" --
    preview nodes and the like have no downstream anyway, and sweeping them too would be rewriting this workflow for the
    user. Nodes carrying bindings are not specially kept: once all their downstream is gone they are dead nodes, and
    values filled into them would never be executed by ComfyUI.
    """
    pending = set(candidates)
    while pending:
        node_id = pending.pop()
        if node_id not in workflow or node_id in pinned or _has_consumer(workflow, node_id):
            continue
        pending.update(_link_sources(workflow[node_id]))
        del workflow[node_id]
        deleted.append(node_id)


def _has_consumer(workflow: Mapping[str, Any], node_id: str) -> bool:
    return any(
        _refers_to(raw, node_id)
        for other_id, other in workflow.items()
        if other_id != node_id
        for raw in node_inputs(other).values()
    )


def _as_link(raw: object) -> list[Any] | None:
    """Return the field itself when it is a link, otherwise ``None``. The wrapped form of a literal array does not count as a link."""
    return raw if isinstance(raw, list) and is_link(raw) else None


def _refers_to(raw: object, node_id: str) -> bool:
    """Whether the field is a link pointing to ``node_id``."""
    link = _as_link(raw)
    return link is not None and str(link[0]) == node_id


def _link_sources(node: Any) -> set[str]:
    """Upstream node ids of all linked inputs of a node."""
    return {str(link[0]) for raw in node_inputs(node).values() if (link := _as_link(raw)) is not None}
