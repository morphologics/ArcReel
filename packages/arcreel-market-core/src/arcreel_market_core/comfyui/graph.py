"""Graph primitives for API-format workflows: link parsing, upstream/downstream traversal, dependency depth, and constant tracing.

Node binding inference reads the shape of the graph, not the literal value of some field: whether `LoadImage.image` in a graph is the first frame or a
reference image depends on which input of which node its output connects to; which of two `SaveVideo` nodes is the final artifact depends on whose upstream is
deeper. These judgments all walk edges. :mod:`.workflow` only understands the shape of a single field, so the edge part is split out here.

In API format the node id is the key of an object, and edges are written on the consuming side: `"positive": ["6", 0]` means "this node's positive
input connects to output 0 of node 6". Reverse edges (who connects to me) do not exist in the export, so this module builds them with one scan of the whole graph.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from .workflow import VALUE_WRAPPER_KEY, is_link, node_inputs

type LinkRef = tuple[str, int]


@dataclass(frozen=True)
class Consumer:
    """A downstream input connected to a node's output."""

    node: str
    input: str
    class_type: str
    title: str
    # Which output of the upstream node is connected. For model conditioning nodes, output 0 is positive and output 1 is negative.
    slot: int


def node_title(node: Mapping[str, Any]) -> str:
    """The node's `_meta.title`. Defaults to an empty string, because the whole section may be missing in an export."""
    meta = node.get("_meta")
    if not isinstance(meta, Mapping):
        return ""
    title = meta.get("title")
    return title if isinstance(title, str) else ""


def class_type_of(node: Mapping[str, Any]) -> str:
    raw = node.get("class_type")
    return raw if isinstance(raw, str) else ""


def unwrap_value(raw: object) -> object:
    """Strip the `{"__value__": [...]}` wrapper from array literals; return other values unchanged."""
    if isinstance(raw, Mapping) and set(raw) == {VALUE_WRAPPER_KEY}:
        return raw[VALUE_WRAPPER_KEY]
    return raw


def link_of(raw: object) -> LinkRef | None:
    """The upstream link this field is connected to; `None` if it is a literal."""
    if not is_link(raw):
        return None
    pair: Any = raw
    return str(pair[0]), int(pair[1]) if isinstance(pair[1], int) else 0


def consumers_by_node(workflow: Mapping[str, Any]) -> Mapping[str, tuple[Consumer, ...]]:
    """Reverse edges: upstream node id → all downstream inputs connected to its output."""
    found: dict[str, list[Consumer]] = {}
    for node_id, node in workflow.items():
        if not isinstance(node, Mapping):
            continue
        for name, raw in node_inputs(node).items():
            link = link_of(raw)
            if link is None:
                continue
            found.setdefault(link[0], []).append(
                Consumer(node_id, name, class_type_of(node), node_title(node), link[1])
            )
    return {node_id: tuple(items) for node_id, items in found.items()}


def upstream_of(workflow: Mapping[str, Any], node_id: str) -> Iterator[tuple[str, LinkRef]]:
    """All upstream edges of a node: `(this node's input name, upstream link)`."""
    node = workflow.get(node_id)
    if not isinstance(node, Mapping):
        return
    for name, raw in node_inputs(node).items():
        link = link_of(raw)
        if link is not None:
            yield name, link


def ancestors(workflow: Mapping[str, Any], node_id: str) -> frozenset[str]:
    """All upstream nodes of this node (excluding itself). Used to delineate the chain of the final artifact."""
    seen: set[str] = set()
    stack = [node_id]
    while stack:
        current = stack.pop()
        for _, (parent, _slot) in upstream_of(workflow, current):
            if parent not in seen and parent != node_id:
                seen.add(parent)
                stack.append(parent)
    return frozenset(seen)


def dependency_depth(workflow: Mapping[str, Any], node_id: str) -> int:
    """Length of the longest upstream chain of this node. In a two-stage workflow the second stage's artifact depth is strictly greater than the first's.

        Cycles do not exist in a valid workflow (ComfyUI's executor requires a DAG), but the input is a user-imported file, so on a cycle we converge by
        "not walking back": a node on a back edge counts as 0 and is not walked a second time.

        An explicit stack rather than recursion: the inference API receives a whole user-imported workflow, with no limit on node count or chain length, and a long
        enough valid chain would blow recursion into a `RecursionError`, giving a workflow with nothing wrong a 500.
    """
    memo: dict[str, int] = {}
    on_path: set[str] = set()
    stack: list[tuple[str, bool]] = [(node_id, False)]
    while stack:
        current, expanded = stack.pop()
        if expanded:
            on_path.discard(current)
            parents = [parent for _, (parent, _slot) in upstream_of(workflow, current)]
            # A parent node not in memo at this point can only be a back edge: it is still on the current path, so count it as 0.
            memo[current] = 1 + max(memo.get(parent, 0) for parent in parents) if parents else 0
            continue
        if current in memo:
            continue
        on_path.add(current)
        stack.append((current, True))
        for _, (parent, _slot) in upstream_of(workflow, current):
            if parent not in memo and parent not in on_path:
                stack.append((parent, False))
    return memo[node_id]


@dataclass(frozen=True)
class Resolution:
    """The result of one "follow the links to find a literal".

        `node` / `input` are where the literal really sits: the original field itself if it is a literal, or the constant node reached by tracing
        upstream if it is a link. When tracing stops at a compute node, all three are empty: such a literal does not exist, and binding to it could not be written.
    """

    node: str | None
    input: str | None
    value: object | None

    @property
    def found(self) -> bool:
        return self.node is not None


UNRESOLVED = Resolution(None, None, None)


def resolve_literal(
    workflow: Mapping[str, Any], node_id: str, input_name: str, *, constants: Mapping[str, str]
) -> Resolution:
    """Get the literal of an input; if it is a link, follow upstream to find a constant node.

        `constants` maps "constant node class_type → the input name holding its value". Official templates put duration and frame rate on
        `PrimitiveInt` / `PrimitiveFloat` and then wire them into the conditioning node; binding to the constant node is equivalent to binding to a literal field.
        Tracing up to a compute node such as `ComfyMathExpression` has no landing point, so that semantic is left for the user to specify manually.
    """
    node = workflow.get(node_id)
    if not isinstance(node, Mapping):
        return UNRESOLVED
    inputs = node_inputs(node)
    # Decide presence by key, not by whether the value is None: `"text": null` is an existing literal
    # field that can be filled in, which is not the same as "this node has no such input at all".
    if input_name not in inputs:
        return UNRESOLVED
    raw = inputs[input_name]
    link = link_of(raw)
    if link is None:
        return Resolution(node_id, input_name, unwrap_value(raw))
    seen: set[str] = {node_id}
    current = link[0]
    while current not in seen:
        seen.add(current)
        upstream = workflow.get(current)
        if not isinstance(upstream, Mapping):
            return UNRESOLVED
        constant_input = constants.get(class_type_of(upstream))
        if constant_input is None:
            return UNRESOLVED
        upstream_inputs = node_inputs(upstream)
        if constant_input not in upstream_inputs:
            return UNRESOLVED
        value = upstream_inputs[constant_input]
        next_link = link_of(value)
        if next_link is None:
            return Resolution(current, constant_input, unwrap_value(value))
        current = next_link[0]
    return UNRESOLVED
