"""Primitives for reading an API-format workflow: node fields and link detection.

The ComfyUI "Export (API)" output is an object of "node id -> node"; every ``inputs`` field of a node is
either a literal value or a link to an upstream node. The two carry no marker in JSON and can only be
told apart by shape: a link is an array of length 2, ``[upstream node id, output index]``. When a literal
value itself happens to be an array, the export wraps it as ``{"__value__": [...]}``; once unwrapped it
is a literal value and is no longer judged as a link.

Node bindings can land only on literal fields: the value of a link field is produced by the upstream
node at run time, and a value filled in there would be overwritten.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# Wrapper key used when a literal value happens to be an array: a field with this wrapper is always treated as a literal value.
VALUE_WRAPPER_KEY = "__value__"

_LINK_LENGTH = 2


def has_any_node(document: Mapping[str, Any]) -> bool:
    """Whether this object contains at least one ComfyUI node.

    The mark of a node is ``class_type``: in the API format every value is a node, while none of the
    top-level sections of an endpoint definition (``meta`` / ``submit`` / ``poll`` ...) is. One is enough:
    if a node itself is written wrongly, the workflow schema should point it out one by one, rather than
    letting the whole payload take a different path.
    """
    return any(isinstance(node, Mapping) and "class_type" in node for node in document.values())


def node_inputs(node: Mapping[str, Any]) -> Mapping[str, Any]:
    """Get a node's ``inputs``. A node may have no parameterizable fields, in which case it is an empty table."""
    inputs = node.get("inputs")
    return inputs if isinstance(inputs, Mapping) else {}


def is_link(raw: object) -> bool:
    """Whether the value of this field is a link.

    Check the wrapper first, then the shape: ``{"__value__": ["a", "b"]}`` is a literal array deliberately declared by the author, not a link.
    """
    if isinstance(raw, Mapping) and set(raw) == {VALUE_WRAPPER_KEY}:
        return False
    return isinstance(raw, list) and len(raw) == _LINK_LENGTH
