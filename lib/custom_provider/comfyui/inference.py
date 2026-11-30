"""Node binding inference: recognise candidates for each semantic key in a workflow, with scores and matched signals.

ComfyUI has no official parameterisation convention; an export only has ``inputs`` / ``class_type`` /
``_meta.title`` per node, and which node takes the prompt and which produces the final video is entirely up to
outside inference. Both reference implementations in the ecosystem infer on every submission, so tasks are not
reproducible and ambiguity has nowhere to go to the user. ArcReel keeps inference in one place and only produces
**candidates**: score and signal explanations go back to the frontend together, and only an explicit save after the
user confirms counts as a node binding (``docs/adr/0082``).

**Scoring** removes the primary-key dispute between "match by input name" and "match by class_type allowlist": both
clues are just signals, each adds its own score, and the highest score wins per semantic key. Signals come in seven
tiers from high to low, and each tier's weight is greater than the sum of all tiers below it, so once a high-tier
signal matches it outweighs any number of low-tier signals; three secondary signals (carrier node tier, whether it
lies on the artifact chain, positive/negative substrings in the title) weigh less, only break ties, and cannot beat
any tier.

One semantic key landing on several nodes is normal (prompts of base + refiner stages, the two samplers of MoE), so
candidates are selected by score rather than count: a unique top score is "auto-detected", ties are not auto-picked,
zero candidates are marked "not found". Reference images are the exception -- their candidates are ordered slots,
not competing answers; all equal-score ones are selected and list order is the reference image index.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from arcreel_market_core.comfyui.bindings import BINDING_KEYS_BY_MEDIA_TYPE, REQUIRED_BINDING_KEYS
from arcreel_market_core.comfyui.graph import (
    Consumer,
    ancestors,
    class_type_of,
    consumers_by_node,
    dependency_depth,
    link_of,
    node_title,
    resolve_literal,
    unwrap_value,
)
from arcreel_market_core.comfyui.workflow import is_link, node_inputs
from arcreel_market_core.validation_messages import ValidationMessage
from lib.infra.validation_messages import default_translate

from .inference_rules import ConsumerPort, InferenceRules, load_inference_rules

#: Key prefix of inference messages: signal explanations and notes each have one, sharing the ``val_ce_`` namespace with diagnostic codes.
MESSAGE_KEY_PREFIX = "val_ce_infer_"

TITLE_MARKER_PREFIX = "arcreel:"

#: Read-only semantic keys: ArcReel reads their literal value from the workflow and does not write it back.
READ_ONLY_BINDING_KEYS = frozenset({"fps"})

LIST_BINDING_KEYS = frozenset({"reference_images", "reference_audio"})

CONSUMER_BINDING_KEYS = frozenset({"reference_images", "reference_audio"})

CANDIDATE_ONLY_BINDING_KEYS = frozenset({"aspect_ratio"})

#: Semantic keys whose value is itself an image: they can only land on the filename field of an image-loading node. Not
#: the same thing as :data:`.bindings.IMAGE_BINDING_KEYS` (the semantic keys allowed for image endpoints).
IMAGE_VALUED_KEYS = frozenset({"start_image", "end_image", "reference_images"})

_NUMERIC_PREFIX = re.compile(r"^(\d+)")


class BindingSignal(StrEnum):
    """一条候选上命中的信号。前七项是分级信号，其后三项是只决同分先后的次级信号。"""

    MANUAL_BINDING = "manual_binding"
    TITLE_MARKER = "title_marker"
    EXTERNAL_NODE_FAMILY = "external_node_family"
    SAMPLER_PORT_TRACE = "sampler_port_trace"
    ALIAS_WITH_CLASS_TYPE = "alias_with_class_type"
    ALIAS_ONLY = "alias_only"
    LINK_TRACE = "link_trace"
    CLASS_TYPE_TIER = "class_type_tier"
    OUTPUT_CHAIN = "output_chain"
    TITLE_POLARITY = "title_polarity"


#: Weights of the tiered signals. Each tier is greater than the sum of all tiers below it (including the cap of the
#: secondary signals), so a high-tier signal can never be outweighed by a pile of low-tier ones.
SIGNAL_WEIGHTS: Mapping[BindingSignal, int] = {
    BindingSignal.MANUAL_BINDING: 2048,
    BindingSignal.TITLE_MARKER: 1024,
    BindingSignal.EXTERNAL_NODE_FAMILY: 256,
    BindingSignal.SAMPLER_PORT_TRACE: 128,
    BindingSignal.ALIAS_WITH_CLASS_TYPE: 64,
    BindingSignal.ALIAS_ONLY: 32,
    BindingSignal.LINK_TRACE: 16,
    BindingSignal.OUTPUT_CHAIN: 4,
    BindingSignal.TITLE_POLARITY: 1,
}

#: The weakest tiered signal: the sum of secondary signal weights must be less than it, otherwise secondary signals no longer "only break ties".
WEAKEST_GRADED_WEIGHT = SIGNAL_WEIGHTS[BindingSignal.LINK_TRACE]


class InferenceNote(StrEnum):
    """推断给出的提示：不拦保存，但有它用户才知道某个形态会怎么表现。"""

    REFERENCE_CONSUMER_UNKNOWN = "reference_consumer_unknown"
    BATCH_SIZE_ABOVE_ONE = "batch_size_above_one"
    MANUAL_ONLY_NODE = "manual_only_node"
    COMPUTED_SOURCE = "computed_source"
    REMATCHED = "rematched"
    BINDING_LOST = "binding_lost"
    TARGET_TAKEN = "target_taken"


class BindingState(StrEnum):
    """一个语义键的推断结果状态。"""

    AUTO_SELECTED = "auto_selected"
    AMBIGUOUS = "ambiguous"
    NOT_FOUND = "not_found"
    #: The key is an empty list in the definition: the user confirmed this workflow does not support this semantic, no more inference.
    UNSUPPORTED = "unsupported"
    NEEDS_CONFIRMATION = "needs_confirmation"


class MatchOrigin(StrEnum):
    """候选是怎么来的。"""

    INFERRED = "inferred"
    KEPT = "kept"
    REMATCHED = "rematched"


@dataclass(frozen=True)
class SignalHit:
    """One matched signal and its weight."""

    signal: BindingSignal
    weight: int
    params: Mapping[str, Any] = field(default_factory=dict)

    @property
    def message(self) -> ValidationMessage:
        return ValidationMessage(f"{MESSAGE_KEY_PREFIX}{self.signal.value}", self.params)

    def to_payload(self, translate: Callable[..., str] | None = None) -> dict[str, Any]:
        return {
            "signal": self.signal.value,
            "weight": self.weight,
            "message": self.message.render(translate or default_translate),
        }


@dataclass(frozen=True)
class Note:
    """One note."""

    code: InferenceNote
    params: Mapping[str, Any] = field(default_factory=dict)

    @property
    def message(self) -> ValidationMessage:
        return ValidationMessage(f"{MESSAGE_KEY_PREFIX}note_{self.code.value}", self.params)

    def to_payload(self, translate: Callable[..., str] | None = None) -> dict[str, Any]:
        return {"code": self.code.value, "message": self.message.render(translate or default_translate)}


@dataclass(frozen=True)
class Candidate:
    """One candidate: a target that can be saved, plus why it was selected."""

    target: Mapping[str, Any]
    signals: tuple[SignalHit, ...]
    selected: bool
    origin: MatchOrigin
    #: Upstream chain length of artifact candidates; ``None`` for other semantic keys. With multiple artifacts take the most downstream one by it.
    depth: int | None = None

    @property
    def score(self) -> int:
        return sum(hit.weight for hit in self.signals)

    @property
    def node(self) -> str:
        return str(self.target["node"])

    @property
    def input(self) -> str | None:
        raw = self.target.get("input")
        return str(raw) if isinstance(raw, str) else None

    def to_payload(self, translate: Callable[..., str] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "target": dict(self.target),
            "score": self.score,
            "signals": [hit.to_payload(translate) for hit in self.signals],
            "selected": self.selected,
            "origin": self.origin.value,
        }
        if self.depth is not None:
            payload["depth"] = self.depth
        return payload


@dataclass(frozen=True)
class KeyInference:
    """Inference result for one semantic key."""

    state: BindingState
    candidates: tuple[Candidate, ...]
    notes: tuple[Note, ...] = ()

    @property
    def selected_targets(self) -> tuple[Mapping[str, Any], ...]:
        """Entries that can be written straight into ``bindings``; empty when the status is not "auto-detected"."""
        if self.state is not BindingState.AUTO_SELECTED:
            return ()
        return tuple(candidate.target for candidate in self.candidates if candidate.selected)

    def to_payload(self, translate: Callable[..., str] | None = None) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "candidates": [candidate.to_payload(translate) for candidate in self.candidates],
            "notes": [note.to_payload(translate) for note in self.notes],
        }


@dataclass(frozen=True)
class BindingInference:
    """Complete inference result for one workflow."""

    media_type: str
    keys: Mapping[str, KeyInference]
    notes: tuple[Note, ...] = ()

    @property
    def savable(self) -> bool:
        """Whether saving this result directly would pass validation.

        Three conditions: no key may be ambiguous or pending confirmation -- the user either picks one or clears it to
        explicitly unsupported; prompt and artifact must be resolved; two semantic keys may not write the same field. All
        three are hard gates in the validator; this reports the same thing.
        """
        blocked = {BindingState.AMBIGUOUS, BindingState.NEEDS_CONFIRMATION}
        if any(result.state in blocked for result in self.keys.values()):
            return False
        landings = [
            landing
            for result in self.keys.values()
            for target in result.selected_targets
            if (landing := _target_landing(target)) is not None
        ]
        if len(landings) != len(set(landings)):
            return False
        return all(self.keys.get(key, _MISSING).selected_targets for key in REQUIRED_BINDING_KEYS)

    def to_payload(self, translate: Callable[..., str] | None = None) -> dict[str, Any]:
        return {
            "media_type": self.media_type,
            "savable": self.savable,
            "bindings": {key: result.to_payload(translate) for key, result in self.keys.items()},
            "notes": [note.to_payload(translate) for note in self.notes],
        }


#: Placeholder when a semantic key does not appear in the result at all: its ``selected_targets`` is empty, same as "not bound".
_MISSING = KeyInference(BindingState.NOT_FOUND, ())


def infer_bindings(definition: Mapping[str, Any]) -> BindingInference:
    """Run inference on a ComfyUI endpoint definition; node bindings already in the definition take part in three states.

    A missing key means never inferred, run full inference; an empty list is the user-confirmed "this workflow does not
    support it", no more inference; a non-empty list is a saved node binding, which goes through rematching, entry by
    entry reused or migrated, and only keys with lost entries rerun inference.
    """
    media_type = str(definition["media_type"])
    workflow: Mapping[str, Any] = definition["workflow"]
    existing: Mapping[str, Any] = definition.get("bindings") or {}
    engine = _Engine(workflow, load_inference_rules(media_type))
    results: dict[str, KeyInference] = {}
    for key in sorted(BINDING_KEYS_BY_MEDIA_TYPE[media_type]):
        saved = existing.get(key)
        if isinstance(saved, list) and not saved:
            results[key] = KeyInference(BindingState.UNSUPPORTED, ())
        elif isinstance(saved, list):
            results[key] = _rematch(key, saved, workflow, engine)
        else:
            results[key] = engine.infer_key(key)
    _resolve_target_collisions(results)
    return BindingInference(media_type, results, engine.workflow_notes())


def _target_landing(target: Mapping[str, Any]) -> tuple[str, str] | None:
    """Which field this target writes a value to. Read-only targets are not written back; node-level artifact targets have no field."""
    if target.get("direction") == "read":
        return None
    name = target.get("input")
    return (str(target["node"]), name) if isinstance(name, str) else None


def _resolve_target_collisions(results: dict[str, KeyInference]) -> None:
    """The same field cannot be the write landing of two semantic keys at once.

    Strong signals like title markers are given per node, so one field can satisfy the criteria of two keys at once:
    after node 7 is marked ``ARCREEL:prompt``, both ``prompt`` and ``negative_prompt`` land on its ``text``; the actual
    request builder writes the positive prompt first, then appends the Avoid text to the same field, so the negative
    prompt the user gets is really the positive one. The key with the higher score stays; the other gives up this
    candidate and its status is redetermined -- after yielding it most likely reports "not found", which is the truth.

    On a score tie neither stays: both keys have equal reason to want the field, and letting the user pick is better
    than picking for them. Saved node bindings have the highest weight and naturally beat inferred candidates; when both
    sides are saved entries they are left alone -- the definition itself is inconsistent, and the validator blocks it
    on save.

    Each yield is one round, after which claims are collected again: the yielding key switches to its next choice, and
    that one may land on a field another key already claimed -- collecting only once would leave this second collision
    unhandled, and both keys would go out on the same field. Each round removes at least one candidate from some key,
    the total number of candidates is finite, so the loop terminates.
    """
    while _yield_one_collision(results):
        pass


def _claimants_by_landing(results: Mapping[str, KeyInference]) -> dict[tuple[str, str], list[tuple[str, int]]]:
    """Landing -> the ``(semantic key, score)`` pairs claiming it. Only auto-selected keys are considered; pending keys have not claimed any field yet."""
    claims: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for key, result in results.items():
        if result.state is not BindingState.AUTO_SELECTED:
            continue
        for candidate in result.candidates:
            landing = _target_landing(candidate.target) if candidate.selected else None
            if landing is not None:
                claims.setdefault(landing, []).append((key, candidate.score))
    return claims


def _yield_one_collision(results: dict[str, KeyInference]) -> bool:
    """Find, in document order, the first contested landing where someone can yield, and make the lower-scoring side
    yield; return ``False`` when there is no such landing.

    Landings where nobody can yield (both sides saved entries) must be skipped to look for the next one, otherwise this
    round would report "conflict" without changing anything and the outer loop would never stop.
    """
    for landing, claimants in sorted(_claimants_by_landing(results).items()):
        if len({key for key, _score in claimants}) < 2:
            continue
        best = max(score for _key, score in claimants)
        leaders = [key for key, score in claimants if score == best]
        winner = leaders[0] if len(leaders) == 1 else None
        losers = [key for key, _score in claimants if key != winner and not _from_saved_bindings(results[key])]
        if not losers:
            continue
        for key in losers:
            results[key] = _yield_landing(key, results[key], landing, claimants)
        return True
    return False


def _from_saved_bindings(result: KeyInference) -> bool:
    """This key's candidates come from saved node bindings: a landing the user confirmed is not yielded by inference."""
    return any(hit.signal is BindingSignal.MANUAL_BINDING for c in result.candidates for hit in c.signals)


def _yield_landing(
    key: str, result: KeyInference, landing: tuple[str, str], claimants: Sequence[tuple[str, int]]
) -> KeyInference:
    """Remove the candidate on a given landing from this key, and redetermine the status from the remaining candidates."""
    others = sorted({other for other, _score in claimants if other != key})
    note = Note(
        InferenceNote.TARGET_TAKEN,
        {"binding_key": key, "node": landing[0], "input": landing[1], "others": " / ".join(others)},
    )
    remaining = [c for c in result.candidates if _target_landing(c.target) != landing]
    return _decide(key, remaining, (*result.notes, note))


def _rematch(key: str, saved: Sequence[Any], workflow: Mapping[str, Any], engine: _Engine) -> KeyInference:
    """Match saved node bindings against a new workflow: reuse, migrate or drop entry by entry.

    Three levels in decreasing reliability: node id, type and title all unchanged -> reused as is; type plus title
    unique across the graph -> migrated to the new id and marked "rematched"; otherwise the entry is lost. A semantic key
    with lost entries reruns inference for the whole key and is marked "needs confirmation" -- reimport does not save
    silently; the user should see which entries were reused and which were re-detected.
    """
    kept: list[Candidate] = []
    migrated: list[str] = []
    lost: list[str] = []
    for entry in saved:
        if not isinstance(entry, Mapping):
            continue
        landing = _relocate(entry, workflow)
        if landing is None:
            lost.append(str(entry.get("node")))
            continue
        node_id, origin = landing
        node = workflow[node_id]
        target = {**entry, "node": node_id, "class_type": class_type_of(node), "title": node_title(node)}
        _refresh_consumer(target, key, node_id, engine)
        kept.append(
            Candidate(
                target,
                (SignalHit(BindingSignal.MANUAL_BINDING, _weight(BindingSignal.MANUAL_BINDING)),),
                selected=True,
                origin=origin,
            )
        )
        if origin is MatchOrigin.REMATCHED:
            migrated.append(node_id)
    notes: list[Note] = []
    if migrated:
        notes.append(Note(InferenceNote.REMATCHED, {"binding_key": key, "nodes": " / ".join(migrated)}))
    if not lost:
        return KeyInference(BindingState.AUTO_SELECTED, tuple(kept), tuple(notes))
    notes.append(Note(InferenceNote.BINDING_LOST, {"binding_key": key, "nodes": " / ".join(lost)}))
    fresh = engine.infer_key(key)
    landed = {(candidate.node, candidate.input) for candidate in kept}
    merged = [*kept, *(c for c in fresh.candidates if (c.node, c.input) not in landed)]
    # When any entry is lost, auto-select none: the reused entries must also pass before the user's eyes.
    pending = tuple(
        Candidate(c.target, c.signals, selected=False, origin=c.origin, depth=c.depth)
        for c in sorted(merged, key=lambda c: (-c.score, _node_order(c.node)))
    )
    return KeyInference(BindingState.NEEDS_CONFIRMATION, pending, (*notes, *fresh.notes))


def _relocate(entry: Mapping[str, Any], workflow: Mapping[str, Any]) -> tuple[str, MatchOrigin] | None:
    """Where an existing entry lands in the new workflow."""
    class_type = str(entry.get("class_type", ""))
    input_name = entry.get("input")
    node = workflow.get(str(entry.get("node")))
    if (
        isinstance(node, Mapping)
        and class_type_of(node) == class_type
        and _same_title(entry, node)
        and _writable(node, input_name)
    ):
        return str(entry["node"]), MatchOrigin.KEPT
    title = str(entry.get("title", ""))
    matches = [
        node_id
        for node_id, candidate in _nodes(workflow)
        if class_type_of(candidate) == class_type
        and node_title(candidate) == title
        and _writable(candidate, input_name)
    ]
    return (matches[0], MatchOrigin.REMATCHED) if len(matches) == 1 else None


def _same_title(entry: Mapping[str, Any], node: Mapping[str, Any]) -> bool:
    """The title recorded in the entry matches the title of the node with the same id in the new graph.

    Two nodes of the same type and input (positive/negative ``CLIPTextEncode`` is the most common pair) swap numbers on
    re-export; if only type and field writability were compared the old id would still match, and one side's value
    would silently be written into the other. When neither side has a title (``_meta`` may be missing entirely in an
    export) this check can tell nothing and counts as matching; same when the entry did not record ``title`` -- it is
    an optional field in the definition schema, and not recorded does not mean there was no title at the time.
    """
    if "title" not in entry:
        return True
    return str(entry["title"]) == node_title(node)


def _refresh_consumer(target: dict[str, Any], key: str, node_id: str, engine: _Engine) -> None:
    """After an entry is placed, re-infer its nested ``consumer`` from the live graph.

    ``consumer`` is only derived by inference, and the user has no surface to edit it, so it need not be carried over
    as is like ``step`` / ``policy``. When a workflow is re-exported the image-loading node and its consumer are often
    renumbered together, and copying the old value would leave a landing pointing at a nonexistent node. If it cannot
    be re-inferred, drop this key: that is exactly "couldn't tell where this image is wired to", same as never having
    inferred a ``consumer``.
    """
    if key not in CONSUMER_BINDING_KEYS:
        return
    consumer = engine.consumer_of(key, node_id)
    if consumer is None:
        target.pop("consumer", None)
    else:
        target["consumer"] = _consumer_entry(consumer)


def _consumer_entry(consumer: Consumer) -> dict[str, Any]:
    """One ``consumer`` record: the four items written into ``bindings``."""
    return {
        "node": consumer.node,
        "input": consumer.input,
        "class_type": consumer.class_type,
        "title": consumer.title,
    }


def _writable(node: Mapping[str, Any], input_name: object) -> bool:
    """The field the entry points to still exists and is still a literal value. Artifact entries are node-level and have no field to check.

    Existence is decided by key: ``"text": null`` is an existing literal field, consistent with the validator -- that side also decides by key.
    """
    if not isinstance(input_name, str):
        return True
    inputs = node_inputs(node)
    return input_name in inputs and not is_link(inputs[input_name])


class _Engine:
    """Inference over one workflow: indexes are built once and reused by every semantic key."""

    def __init__(self, workflow: Mapping[str, Any], rules: InferenceRules) -> None:
        self.workflow = workflow
        self.rules = rules
        self.consumers = consumers_by_node(workflow)
        self.markers = _title_markers(workflow, rules)
        self.polarity = _polarity_by_node(workflow, rules)
        self.output_chain = self._output_chain()

    def infer_key(self, key: str) -> KeyInference:
        if key == "output":
            return self._select("output", self._output_candidates(), ())
        collected, notes = self._candidates_for(key)
        return self._select(key, collected, notes)

    def workflow_notes(self) -> tuple[Note, ...]:
        """Notes at the level of the whole workflow, not tied to any semantic key."""
        notes: list[Note] = []
        for node_id, node in _nodes(self.workflow):
            class_type = class_type_of(node)
            for item in self.rules.batch_size_inputs:
                raw = node_inputs(node).get(item.input)
                if item.class_type == class_type and isinstance(raw, int) and not isinstance(raw, bool) and raw > 1:
                    notes.append(
                        Note(
                            InferenceNote.BATCH_SIZE_ABOVE_ONE,
                            {"node": node_id, "class_type": class_type, "input": item.input, "value": raw},
                        )
                    )
            notes.extend(
                Note(
                    InferenceNote.MANUAL_ONLY_NODE,
                    {"node": node_id, "class_type": class_type, "binding_keys": " / ".join(manual.binding_keys)},
                )
                for manual in self.rules.manual_only_class_types
                if manual.class_type == class_type
            )
        return tuple(notes)

    def _candidates_for(self, key: str) -> tuple[list[Candidate], tuple[Note, ...]]:
        builder = _Collector()
        notes: list[Note] = []
        marked = self.markers.get(key, ())
        if marked:
            # Title markers suppress inference per semantic key: for this key only marked nodes count, and all other signals no longer take part.
            for node_id in marked:
                for target in self._marked_targets(key, node_id):
                    builder.add(target, SignalHit(BindingSignal.TITLE_MARKER, _weight(BindingSignal.TITLE_MARKER)))
            return builder.done(), ()
        self._external_candidates(key, builder)
        self._sampler_port_candidates(key, builder)
        self._alias_candidates(key, builder, notes)
        self._link_trace_candidates(key, builder, notes)
        return builder.done(), tuple(notes)

    def _marked_targets(self, key: str, node_id: str) -> Iterator[Mapping[str, Any]]:
        """Markers are node-level: when a node has several parameterisable fields, decide at the second level by input name."""
        node = self.workflow[node_id]
        if key == "output":
            yield self._target(key, node_id, None, node_id)
            return
        loader = self.rules.loader_input(class_type_of(node)) if key in IMAGE_VALUED_KEYS else None
        if loader is not None:
            # Image-loading nodes also carry UI fields like upload; image semantics can only land on the one that holds the filename.
            yield self._target(key, node_id, loader, node_id, consumer=self._marked_consumer(key, node_id))
            return
        rules = self.rules.semantic_keys.get(key)
        literal = [name for name, raw in node_inputs(node).items() if not is_link(raw)]
        named = [name for name in literal if rules is not None and rules.accepts(name, class_type_of(node))]
        for name in named or literal:
            yield self._target(key, node_id, name, node_id)

    def _marked_consumer(self, key: str, node_id: str) -> Consumer | None:
        """A marked reference image node must still record which input of which node it is wired to, so the graph can be adjusted when there are fewer images."""
        ports = self.rules.consumer_ports.get(key, ())
        return self._matching_consumer(node_id, ports) if ports else None

    def _external_candidates(self, key: str, builder: _Collector) -> None:
        """External convention node families: recognised only by class_type prefix, parameter names read from each family's carrier."""
        for node_id, node in _nodes(self.workflow):
            class_type = class_type_of(node)
            family = self.rules.family_of(class_type)
            if family is None:
                continue
            parameter = family.parameter_of(node_inputs(node), node_title(node))
            if parameter is None or _normalized(parameter) != key:
                continue
            for name, _value in _literal_inputs(node):
                if name in family.ignored_inputs:
                    continue
                builder.add(
                    self._target(key, node_id, name, node_id),
                    SignalHit(
                        BindingSignal.EXTERNAL_NODE_FAMILY,
                        _weight(BindingSignal.EXTERNAL_NODE_FAMILY),
                        {"family": family.name, "parameter": parameter},
                    ),
                )

    def _sampler_port_candidates(self, key: str, builder: _Collector) -> None:
        """Multi-hop backtracing of conditioning ports, only for positive/negative prompts.

        The starting point is any node with ``positive`` / ``negative`` ports, not just samplers: model conditioning nodes
        have these two ports too, backtracing from them reaches the same text node as from the sampler, and in some
        community graphs they are the only ones that name the polarity. Hence the signal explanation says "node" rather
        than "sampler".
        """
        port = self.rules.port_of(key)
        if port is None:
            return
        rules = self.rules.semantic_keys.get(key)
        if rules is None:
            return
        for node_id, _node in _nodes(self.workflow):
            for text_node in _trace_condition(self.workflow, self.rules, node_id, port):
                node = self.workflow[text_node]
                for name, _value in _literal_inputs(node):
                    if rules.accepts(name, class_type_of(node)):
                        builder.add(
                            self._target(key, text_node, name, text_node),
                            SignalHit(
                                BindingSignal.SAMPLER_PORT_TRACE,
                                _weight(BindingSignal.SAMPLER_PORT_TRACE),
                                {"node": node_id, "port": port},
                            ),
                        )

    def _alias_candidates(self, key: str, builder: _Collector, notes: list[Note]) -> None:
        """Input-name alias table matched; the clue is stronger when it lands on an allowlisted node."""
        rules = self.rules.semantic_keys.get(key)
        if rules is None:
            return
        for node_id, node in _nodes(self.workflow):
            class_type = class_type_of(node)
            if self._gated_out(node):
                continue
            if key == "reference_audio" and self.consumer_of(key, node_id) is None:
                continue
            for name in node_inputs(node):
                if not rules.accepts(name, class_type):
                    continue
                if self.polarity.get((node_id, name), key) != key:
                    # Text fields already assigned to the other polarity by conditioning ports are no longer candidates for this key.
                    continue
                landing = resolve_literal(self.workflow, node_id, name, constants=self.rules.constant_nodes)
                if landing.node is None or landing.input is None:
                    notes.append(
                        Note(InferenceNote.COMPUTED_SOURCE, {"node": node_id, "input": name, "binding_key": key})
                    )
                    continue
                hits = [SignalHit(BindingSignal.ALIAS_ONLY, _weight(BindingSignal.ALIAS_ONLY), {"input": name})]
                if class_type in rules.class_types:
                    hits.append(
                        SignalHit(
                            BindingSignal.ALIAS_WITH_CLASS_TYPE,
                            _weight(BindingSignal.ALIAS_WITH_CLASS_TYPE),
                            {"class_type": class_type},
                        )
                    )
                tier = self.rules.tier_of(key, class_type)
                if tier:
                    hits.append(SignalHit(BindingSignal.CLASS_TYPE_TIER, tier, {"class_type": class_type}))
                if rules.title_hit(node_title(node)):
                    hits.append(
                        SignalHit(
                            BindingSignal.TITLE_POLARITY,
                            _weight(BindingSignal.TITLE_POLARITY),
                            {"title": node_title(node)},
                        )
                    )
                builder.add(self._target(key, landing.node, landing.input, node_id), *hits)

    def _link_trace_candidates(self, key: str, builder: _Collector, notes: list[Note]) -> None:
        """Infer backwards from the input names of downstream consumers along the outputs. The only path that works for image semantics."""
        if key in IMAGE_VALUED_KEYS:
            self._image_candidates(key, builder, notes)
            return
        rules = self.rules.semantic_keys.get(key)
        if rules is None:
            return
        for node_id, node in _nodes(self.workflow):
            if key == "reference_audio" and self.consumer_of(key, node_id) is None:
                continue
            source = self.rules.constant_nodes.get(class_type_of(node))
            if source is None or is_link(node_inputs(node).get(source)):
                continue
            for consumer in self.consumers.get(node_id, ()):
                if rules.accepts(consumer.input, consumer.class_type):
                    builder.add(
                        self._target(key, node_id, source, consumer.node),
                        SignalHit(
                            BindingSignal.LINK_TRACE,
                            _weight(BindingSignal.LINK_TRACE),
                            {"consumer": consumer.node, "input": consumer.input},
                        ),
                    )

    def _image_candidates(self, key: str, builder: _Collector, notes: list[Note]) -> None:
        """The filename field of an image-loading node is the only landing image semantics can write to.

        Whether it is the first frame, end frame or a reference image depends on which input of which node the image flows
        into -- the name ``image`` is a filename on ``LoadImage``, the first frame on ``LTXVImgToVideo``, and just an
        intermediate wire on a resize node.
        """
        ports = self.rules.consumer_ports.get(key, ())
        if not ports:
            return
        for node_id, node in _nodes(self.workflow):
            source = self.rules.loader_input(class_type_of(node))
            if source is None or is_link(node_inputs(node).get(source)):
                continue
            consumer = self._matching_consumer(node_id, ports)
            if consumer is None or self._feeds_blocked_input(consumer.node):
                continue
            builder.add(
                self._target(key, node_id, source, node_id, consumer=consumer),
                SignalHit(
                    BindingSignal.LINK_TRACE,
                    _weight(BindingSignal.LINK_TRACE),
                    {"consumer": consumer.node, "input": consumer.input},
                ),
            )
            if key == "reference_images" and not self.rules.adjustable_input(consumer.class_type, consumer.input):
                notes.append(
                    Note(
                        InferenceNote.REFERENCE_CONSUMER_UNKNOWN,
                        {"node": consumer.node, "class_type": consumer.class_type, "input": consumer.input},
                    )
                )

    def _downstream(self, node_id: str) -> Iterator[Consumer]:
        """Walk downstream through the graph, yielding the inputs attached to this image flow one by one, nearest first.

        There are often nodes in between like resize or variable passing that just hand the image on unchanged, and looking
        only at direct consumers would misjudge; each node is visited at most once, so it stops even if the graph has cycles.
        """
        seen = {node_id}
        queue = [node_id]
        while queue:
            for consumer in self.consumers.get(queue.pop(0), ()):
                yield consumer
                if consumer.node not in seen:
                    seen.add(consumer.node)
                    queue.append(consumer.node)

    def consumer_of(self, key: str, node_id: str) -> Consumer | None:
        """When this image-loading node carries the semantic key in this graph, which input of which node its image flow lands on."""
        return self._matching_consumer(node_id, self.rules.consumer_ports.get(key, ()))

    def _matching_consumer(self, node_id: str, ports: Sequence[ConsumerPort]) -> Consumer | None:
        """The first consumer on this image flow that lands on one of these inputs."""
        return next(
            (
                consumer
                for consumer in self._downstream(node_id)
                if any(port.matches(consumer.input, consumer.class_type) for port in ports)
            ),
            None,
        )

    def _feeds_blocked_input(self, node_id: str) -> bool:
        """Does this image flow ultimately feed an input that takes images but not reference images?

        The form where first and end frames are concatenated into an image batch and sent into a control video (VACE) first
        hits the merge node's ``image1`` / ``image2`` -- those input names are exactly reference image slots elsewhere, and
        looking only at direct consumers would report the first/end frames as reference images.
        """
        return any(
            self.rules.blocks_image(consumer.class_type, consumer.input) for consumer in self._downstream(node_id)
        )

    def _output_candidates(self) -> list[Candidate]:
        builder = _Collector()
        marked = self.markers.get("output", ())
        for node_id, node in _nodes(self.workflow):
            class_type = class_type_of(node)
            if marked:
                if node_id in marked:
                    builder.add(
                        self._target("output", node_id, None, node_id),
                        SignalHit(BindingSignal.TITLE_MARKER, _weight(BindingSignal.TITLE_MARKER)),
                    )
                continue
            if class_type in self.rules.excluded_output_class_types:
                continue
            candidate = self.rules.output_candidate(class_type)
            if candidate is None:
                continue
            if (
                candidate.requires_true is not None
                and unwrap_value(node_inputs(node).get(candidate.requires_true)) is False
            ):
                continue
            builder.add(
                self._target("output", node_id, None, node_id),
                SignalHit(
                    BindingSignal.ALIAS_WITH_CLASS_TYPE,
                    _weight(BindingSignal.ALIAS_WITH_CLASS_TYPE),
                    {"class_type": class_type},
                ),
                SignalHit(
                    BindingSignal.CLASS_TYPE_TIER, self.rules.output_rank(class_type), {"class_type": class_type}
                ),
            )
        return [
            Candidate(c.target, c.signals, c.selected, c.origin, dependency_depth(self.workflow, c.node))
            for c in builder.done()
        ]

    def _output_chain(self) -> frozenset[str]:
        """All nodes on the final artifact's chain; empty set when the artifact itself is not yet unique."""
        candidates = self._output_candidates()
        if not candidates:
            return frozenset()
        best = _pick(candidates, "output")
        if len(best) != 1:
            return frozenset()
        node = candidates[best[0]].node
        return ancestors(self.workflow, node) | {node}

    def _target(
        self, key: str, node_id: str, input_name: str | None, carrier: str, *, consumer: Consumer | None = None
    ) -> Mapping[str, Any]:
        """Turn a landing into an entry that can be written straight into ``bindings``.

        ``carrier`` is the carrier node from which this item was inferred: when the field value is a link, the landing is
        traced up to a constant node, while constraints like step belong to the carrier node.
        """
        node = self.workflow[node_id]
        target: dict[str, Any] = {"node": node_id, "class_type": class_type_of(node), "title": node_title(node)}
        if input_name is not None:
            target["input"] = input_name
        carrier_class_type = class_type_of(self.workflow.get(carrier, node))
        step = self.rules.step_of(key, carrier_class_type)
        if step is not None:
            target["step"] = step
        if key in READ_ONLY_BINDING_KEYS:
            target["direction"] = "read"
        if key == "seed":
            target["policy"] = "random"
        if key == "reference_audio" and consumer is None:
            consumer = self.consumer_of(key, node_id)
        # Only reference image entries declare consumer (writeTarget in the schema is additionalProperties: false): if other
        # keys attached it, the inferred result could not be saved back. Same rule as _refresh_consumer.
        if consumer is not None and key in CONSUMER_BINDING_KEYS:
            target["consumer"] = _consumer_entry(consumer)
        return target

    def _gated_out(self, node: Mapping[str, Any]) -> bool:
        """Is this node shut by a gate? A shut node is excluded entirely from alias scanning.

        ``add_noise`` on the low-noise stage of MoE and on the refiner stage is disable, and the seed is always 0; the gate
        judges the node, not a semantic key; it's just that on such nodes the only field aliases currently recognise is the seed.
        """
        gate = self.rules.seed_gate(class_type_of(node))
        if gate is None:
            return False
        return unwrap_value(node_inputs(node).get(gate.input)) != gate.enabled_value

    def _select(self, key: str, candidates: list[Candidate], notes: tuple[Note, ...]) -> KeyInference:
        return _decide(key, [self._with_chain(candidate) for candidate in candidates], notes)

    def _with_chain(self, candidate: Candidate) -> Candidate:
        if candidate.node not in self.output_chain:
            return candidate
        hit = SignalHit(BindingSignal.OUTPUT_CHAIN, _weight(BindingSignal.OUTPUT_CHAIN))
        return Candidate(
            candidate.target, (*candidate.signals, hit), candidate.selected, candidate.origin, candidate.depth
        )


class _Collector:
    """Merge candidates by landing: multiple signals on the same ``(node, input)`` add up into one candidate."""

    def __init__(self) -> None:
        self._targets: dict[tuple[str, str | None], Mapping[str, Any]] = {}
        self._signals: dict[tuple[str, str | None], list[SignalHit]] = {}

    def add(self, target: Mapping[str, Any], *hits: SignalHit) -> None:
        raw_input = target.get("input")
        landing = (str(target["node"]), str(raw_input) if isinstance(raw_input, str) else None)
        self._targets.setdefault(landing, target)
        collected = self._signals.setdefault(landing, [])
        present = {hit.signal for hit in collected}
        collected.extend(hit for hit in hits if hit.signal not in present)

    def done(self) -> list[Candidate]:
        return [
            Candidate(
                self._targets[landing],
                tuple(sorted(hits, key=lambda hit: -hit.weight)),
                selected=False,
                origin=MatchOrigin.INFERRED,
            )
            for landing, hits in self._signals.items()
        ]


def _pick(candidates: Sequence[Candidate], key: str) -> tuple[int, ...]:
    """Select by score; if there is no unique winner select none (except reference images, whose ties are slot indices)."""
    if not candidates:
        return ()
    best = max(candidate.score for candidate in candidates)
    tied = [index for index, candidate in enumerate(candidates) if candidate.score == best]
    if key in LIST_BINDING_KEYS:
        return tuple(sorted(tied, key=lambda index: _node_order(candidates[index].node)))
    if len(tied) == 1:
        return (tied[0],)
    if key == "output":
        # In a two-stage workflow the second stage's artifact is deeper upstream; at similar depth they are parallel branches, left to the user.
        deepest = max(candidates[index].depth or 0 for index in tied)
        at_depth = [index for index in tied if (candidates[index].depth or 0) == deepest]
        return (at_depth[0],) if len(at_depth) == 1 else ()
    return ()


def _title_markers(workflow: Mapping[str, Any], rules: InferenceRules) -> Mapping[str, tuple[str, ...]]:
    """``ARCREEL:<key>`` markers on ``_meta.title``: semantic key -> marked nodes, ascending by node id."""
    found: dict[str, list[str]] = {}
    allowed = set(rules.semantic_keys) | {"output"} | set(rules.consumer_ports)
    for node_id, node in _nodes(workflow):
        title = node_title(node).strip()
        if not title.lower().startswith(TITLE_MARKER_PREFIX):
            continue
        words = title[len(TITLE_MARKER_PREFIX) :].split()
        key = words[0].lower() if words else ""
        if key in allowed:
            found.setdefault(key, []).append(node_id)
    return {key: tuple(sorted(nodes, key=_node_order)) for key, nodes in found.items()}


def _polarity_by_node(workflow: Mapping[str, Any], rules: InferenceRules) -> Mapping[tuple[str, str], str]:
    """Text fields assigned to one polarity by conditioning-port backtracing: the other polarity no longer treats them as candidates.

    The most common misjudgement in workflows without a negative path (positive conditioning zeroed out, or no CFG in
    the whole graph) is reporting the positive text node as a negative candidate too -- both keys' alias tables include
    ``text``, and they cannot be separated without this port layer.
    """
    assigned: dict[tuple[str, str], str] = {}
    for port, key in rules.sampler_ports.items():
        key_rules = rules.semantic_keys.get(key)
        if key_rules is None:
            continue
        for node_id, _node in _nodes(workflow):
            for text_node in _trace_condition(workflow, rules, node_id, port):
                node = workflow[text_node]
                for name, _value in _literal_inputs(node):
                    if key_rules.accepts(name, class_type_of(node)):
                        assigned[(text_node, name)] = key
    return assigned


def _trace_condition(workflow: Mapping[str, Any], rules: InferenceRules, node_id: str, port: str) -> Iterator[str]:
    """Walk up from a node's conditioning port, through pass-through nodes, stopping at the first node that doesn't pass through.

    Conditioning often passes through model conditioning nodes before reaching the sampler: their output index
    determines which polarity passes through (index 0 positive, 1 negative), and the port name switches accordingly when
    going further up. Zeroing-type nodes are not in the pass-through table, so backtracing stops there -- for "negative
    conditioning is derived by zeroing the positive", the correct answer is "this workflow has no negative text".
    """
    link = link_of(node_inputs(workflow.get(node_id, {})).get(port))
    if link is None:
        return
    current, slot = link
    seen = {node_id}
    while current not in seen:
        seen.add(current)
        node = workflow.get(current)
        if not isinstance(node, Mapping):
            return
        if class_type_of(node) not in rules.conditioning_pass_through:
            yield current
            return
        carried = rules.conditioning_slots.get(slot)
        port = port if carried is None else (rules.port_of(carried) or port)
        link = link_of(node_inputs(node).get(port) or node_inputs(node).get("conditioning"))
        if link is None:
            return
        current, slot = link


def _nodes(workflow: Mapping[str, Any]) -> Iterator[tuple[str, Mapping[str, Any]]]:
    for node_id, node in workflow.items():
        if isinstance(node, Mapping):
            yield node_id, node


def _literal_inputs(node: Mapping[str, Any]) -> Iterator[tuple[str, object]]:
    for name, raw in node_inputs(node).items():
        if not is_link(raw):
            yield name, unwrap_value(raw)


def _weight(signal: BindingSignal) -> int:
    return SIGNAL_WEIGHTS[signal]


def _normalized(parameter: str) -> str:
    """Normalise parameter names from external conventions before comparing with semantic keys: each family's parameter names are chosen by the user."""
    return re.sub(r"[^a-z0-9]+", "_", parameter.strip().lower()).strip("_")


def _decide(key: str, scored: Sequence[Candidate], notes: tuple[Note, ...]) -> KeyInference:
    """Sort by score to determine the selection and status. Scores are fully computed, so the same candidates always give the same result."""
    if not scored:
        return KeyInference(BindingState.NOT_FOUND, (), notes)
    ranked = sorted(scored, key=lambda candidate: (-candidate.score, _node_order(candidate.node)))
    if key in CANDIDATE_ONLY_BINDING_KEYS:
        unselected = tuple(Candidate(c.target, c.signals, False, c.origin, c.depth) for c in ranked)
        return KeyInference(BindingState.NOT_FOUND, unselected, notes)
    chosen = set(_pick(ranked, key))
    selected = tuple(
        Candidate(c.target, c.signals, index in chosen, c.origin, c.depth) for index, c in enumerate(ranked)
    )
    state = BindingState.AUTO_SELECTED if chosen else BindingState.AMBIGUOUS
    return KeyInference(state, selected, notes)


def _node_order(node_id: str) -> tuple[int, str]:
    """Node id ordering: numeric strings compare by value, the rest literally."""
    match = _NUMERIC_PREFIX.match(node_id)
    return (int(match.group(1)), node_id) if match else (2**31, node_id)
