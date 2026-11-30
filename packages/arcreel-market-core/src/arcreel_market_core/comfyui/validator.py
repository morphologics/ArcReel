"""Validation implementation for ComfyUI endpoint definitions: the dispatch target of the ``kind: comfyui`` cell.

Two layers of gates: ``schema.json`` handles structure (the field set, the shape of the target 4-tuple, and which
semantic key an entry's optional keys land on), while this module handles semantics: the prompt and artifact must be
bound, semantic keys follow an allowlist per media type, the node and field each target points to must really exist in
the workflow and not be a link, and credentials are written only from the ``auth`` section. Both layers produce
:class:`DefinitionIssue`, sharing the same diagnostic codes as declarative definitions.

Pure logic: no database, no requests, no environment reads.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from arcreel_market_core.auth_section import API_KEY_VARIABLE, PLACEHOLDER, check_auth_section
from arcreel_market_core.definition_diagnostics import (
    DefinitionDiagnostics,
    DefinitionErrorCode,
    DefinitionIssue,
    join_path,
)
from arcreel_market_core.definition_schema_errors import most_specific, translate_schema_error

from .bindings import BINDING_KEYS_BY_MEDIA_TYPE, REQUIRED_BINDING_KEYS, fps_literals, positive_number, targets_of
from .graph import ancestors, link_of
from .workflow import is_link, node_inputs

SCHEMA_PATH = Path(__file__).parent / "schema.json"

# Version of the ComfyUI definition format itself, unrelated to the version line of declarative definitions.
CURRENT_SCHEMA_VERSION = "1.0.0"

# Fields that declarative definitions have and ComfyUI definitions do not, mapped to where they went. This one is the easiest to write when
# writing a ComfyUI definition in the declarative style, and a generic "unknown field" does not explain why it is absent.
REMOVED_FIELD_REASONS: Mapping[str, str] = {
    "capabilities": "val_ce_removed_reason_comfyui_capabilities",
}


@cache
def load_schema() -> dict[str, Any]:
    """Reads and caches the ``schema.json`` of ComfyUI definitions. It is public so the docs site and the frontend can use the same contract."""
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


@cache
def _schema_validator() -> Draft202012Validator:
    schema = load_schema()
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def validate_comfyui_definition(document: Mapping[str, Any]) -> DefinitionDiagnostics:
    """The two-layer gate for ComfyUI definitions.

    When the structure layer has errors the semantic layer is not run: the cross-check between bindings and workflow
    presupposes that both sides are well-shaped, and continuing on a broken structure would only produce misleading
    secondary errors.
    """
    structural = structural_diagnostics(document)
    if structural.errors:
        return structural
    auth = check_auth_section(document.get("auth") or {}, variable_issues=_auth_variable_issues)
    return DefinitionDiagnostics(
        errors=(*_semantic_issues(document), *auth.errors, *_reserved_auth_query_issues(document)),
        warnings=auth.warnings,
    )


# Query parameters the artifact-fetch hop (``GET /view``) itself must carry. When a credential query has the same name as one of them, the request-building step
# lets the artifact parameter override the credential, so submit and poll pass but the download lacks the credential, and a proxy most likely replies 401.
_VIEW_RESERVED_QUERY = frozenset({"filename", "subfolder", "type"})


def _reserved_auth_query_issues(document: Mapping[str, Any]) -> Iterator[DefinitionIssue]:
    """Entries in ``auth.query`` that occupy parameter names the artifact download route itself carries.

    The two cannot occupy the same key: ComfyUI only returns the file when it sees these three parameters, so replacing
    them amounts to replacing what is being downloaded. Rejecting it at save time is better than letting the user hit a
    401 on an execution that has already finished producing the video.
    """
    query: Mapping[str, Any] = (document.get("auth") or {}).get("query") or {}
    for name in query:
        if str(name) in _VIEW_RESERVED_QUERY:
            yield DefinitionIssue(
                join_path(join_path("auth", "query"), str(name)),
                DefinitionErrorCode.AUTH_QUERY_RESERVED,
                {"param": str(name)},
            )


def structural_diagnostics(document: object) -> DefinitionDiagnostics:
    """Runs only the structure layer: the field set, the shape of the target 4-tuple, and which semantic key an entry's optional keys land on.

    Node binding inference has to run on definitions where "the structure stands but the bindings do not line up yet":
    when re-importing a modified workflow, most nodes that existing entries point to no longer exist, which is exactly
    the input the rematch is meant to handle, not a reason to reject it. The semantic layer on such a definition would
    only report a string of errors that are bound to be true.
    """
    return DefinitionDiagnostics(errors=tuple(_structural_issues(document)))


def _structural_issues(document: Any) -> Iterator[DefinitionIssue]:
    for error in _schema_validator().iter_errors(document):
        yield from translate_schema_error(most_specific(error), removed_fields=REMOVED_FIELD_REASONS)


def _semantic_issues(document: Mapping[str, Any]) -> Iterator[DefinitionIssue]:
    bindings: Mapping[str, Any] = document["bindings"]
    workflow: Mapping[str, Any] = document["workflow"]
    media_type = str(document["media_type"])
    yield from _required_binding_issues(bindings)
    yield from _media_type_issues(bindings, media_type)
    yield from _target_issues(bindings, workflow, media_type)
    yield from _collision_issues(bindings, media_type)
    yield from _fps_issues(bindings, workflow, media_type)
    yield from _api_key_outside_auth_issues(document)


def _required_binding_issues(bindings: Mapping[str, Any]) -> Iterator[DefinitionIssue]:
    """The prompt and artifact must already be bound: both an empty list and a missing key fall short."""
    for key in REQUIRED_BINDING_KEYS:
        if not bindings.get(key):
            yield DefinitionIssue(
                join_path("bindings", key), DefinitionErrorCode.COMFYUI_BINDING_REQUIRED, {"binding_key": key}
            )


def _media_type_issues(bindings: Mapping[str, Any], media_type: str) -> Iterator[DefinitionIssue]:
    """Semantic keys follow an allowlist per media type: image endpoints have no first/last frames, and no frame count or frame rate."""
    allowed = BINDING_KEYS_BY_MEDIA_TYPE[media_type]
    for key in bindings:
        if key not in allowed:
            yield DefinitionIssue(
                join_path("bindings", key),
                DefinitionErrorCode.COMFYUI_BINDING_KEY_NOT_ALLOWED,
                {"binding_key": key, "media_type": media_type, "allowed": " / ".join(sorted(allowed))},
            )


def _target_issues(
    bindings: Mapping[str, Any], workflow: Mapping[str, Any], media_type: str
) -> Iterator[DefinitionIssue]:
    """Every target must land on a field that really exists in the workflow and is not a link.

    For an out-of-bounds semantic key, targets are no longer checked one by one: its entries will not be filled anyway,
    and reporting another string of node-located errors would only drown out the real diagnostic "this key does not exist
    on image endpoints".
    """
    allowed = BINDING_KEYS_BY_MEDIA_TYPE[media_type]
    for key, targets in bindings.items():
        if key not in allowed:
            continue
        for index, target in enumerate(targets):
            yield from _one_target_issues(join_path(join_path("bindings", key), index), target, workflow)


def _one_target_issues(path: str, target: Mapping[str, Any], workflow: Mapping[str, Any]) -> Iterator[DefinitionIssue]:
    node_id = str(target["node"])
    node = workflow.get(node_id)
    if node is None:
        yield DefinitionIssue(join_path(path, "node"), DefinitionErrorCode.COMFYUI_NODE_NOT_FOUND, {"node": node_id})
        return
    yield from _class_type_issues(path, target, node)
    name = target.get("input")
    if name is None:
        yield from _consumer_issues(path, target, workflow)
        return
    inputs = node_inputs(node)
    input_path = join_path(path, "input")
    if name not in inputs:
        yield DefinitionIssue(
            input_path, DefinitionErrorCode.COMFYUI_INPUT_NOT_FOUND, {"node": node_id, "input": str(name)}
        )
        return
    if is_link(inputs[name]):
        yield DefinitionIssue(
            input_path, DefinitionErrorCode.COMFYUI_INPUT_IS_LINK, {"node": node_id, "input": str(name)}
        )
        return
    yield from _consumer_issues(path, target, workflow)


def _consumer_issues(path: str, target: Mapping[str, Any], workflow: Mapping[str, Any]) -> Iterator[DefinitionIssue]:
    """The ``consumer`` nested in a reference image entry must also match the workflow.

    It records "which entry of which node this slot's image is connected to", and actual-send construction uses it to
    decide whether to change the image or repeat-fill the last one when the count decreases. All three things must match
    the live graph: the node is present, the entry is present, and the type has not changed; in addition, this entry must
    really be fed by this slot.

    Checking only the first three is not enough. Definitions can be shared and hand-edited, and someone could casually
    write an entry that exists and is indeed selectable but is unrelated to this slot. It would pass the first three
    checks, and actual-send construction would conclude "the image can be changed" and then delete nodes along the
    required branch, which could directly hit ``comfyui_image_drop_unsupported`` when the correct handling would have
    been to repeat-fill the last image.
    """
    consumer = target.get("consumer")
    if not isinstance(consumer, Mapping):
        return
    consumer_path = join_path(path, "consumer")
    node_id = str(consumer["node"])
    node = workflow.get(node_id)
    if node is None:
        yield DefinitionIssue(
            join_path(consumer_path, "node"), DefinitionErrorCode.COMFYUI_NODE_NOT_FOUND, {"node": node_id}
        )
        return
    name = str(consumer["input"])
    inputs = node_inputs(node)
    if name not in inputs:
        yield DefinitionIssue(
            join_path(consumer_path, "input"),
            DefinitionErrorCode.COMFYUI_INPUT_NOT_FOUND,
            {"node": node_id, "input": name},
        )
    elif not _feeds(workflow, str(target["node"]), inputs[name]):
        yield DefinitionIssue(
            join_path(consumer_path, "input"),
            DefinitionErrorCode.COMFYUI_CONSUMER_NOT_FED,
            {"node": str(target["node"]), "consumer": node_id, "input": name},
        )
    yield from _class_type_issues(consumer_path, consumer, node)


def _class_type_issues(path: str, record: Mapping[str, Any], node: Mapping[str, Any]) -> Iterator[DefinitionIssue]:
    """The ``class_type`` recorded in an entry must match the current type of the node it points to.

    This check is not decoration: rematching identifies by it. If the node is still there but the type does not match,
    rematching does not recognize this landing spot and instead looks across the whole graph for another node unique by
    "type plus title" to migrate to, or judges the entry lost. If a type is recorded wrong, the binding quietly moves to a
    node the user never pointed at. The same holds for the reference image ``consumer``: actual-send construction looks
    up the selectable entry table with it to decide whether to change the image.
    """
    recorded = record.get("class_type")
    actual = node.get("class_type")
    if isinstance(recorded, str) and isinstance(actual, str) and actual != recorded:
        yield DefinitionIssue(
            join_path(path, "class_type"),
            DefinitionErrorCode.COMFYUI_CLASS_TYPE_MISMATCH,
            {"node": str(record["node"]), "class_type": recorded, "actual": actual},
        )


def _feeds(workflow: Mapping[str, Any], node_id: str, raw: object) -> bool:
    """Whether the link on an entry, followed upstream, leads back to this node.

    The consumer recorded by inference is not necessarily the direct consumer: the image first passes through a chain
    of relay nodes before reaching the entry that takes the image, so this is judged by reachability rather than by
    comparing the two ends of one edge.
    """
    link = link_of(raw)
    if link is None:
        return False
    return link[0] == node_id or node_id in ancestors(workflow, link[0])


def _collision_issues(bindings: Mapping[str, Any], media_type: str) -> Iterator[DefinitionIssue]:
    """A field can be the write landing spot of only one semantic key.

    Actual-send construction fills values per semantic key, and when two keys land on the same field the one filled later
    overwrites the earlier: when ``prompt`` and ``negative_prompt`` share one ``text`` entry, the negative prompt the user
    gets is actually the positive one, the output is wrong, and it is not visible where the error is. Two entries on the
    same key landing in one place is the same: the second reference image overwrites the first.

    Read-only targets do not occupy a landing spot (they only read values and do not write back), and node-level artifact
    targets have no field to occupy.

    Ownership is decided by the writing order in the definition: the key written first keeps the landing spot, and the
    one written later is reported as a duplicate, reported at a position the user can match up.
    """
    allowed = BINDING_KEYS_BY_MEDIA_TYPE[media_type]
    owners: dict[tuple[str, str], str] = {}
    for key in bindings:
        if key not in allowed:
            continue
        for index, target in enumerate(bindings[key]):
            landing = _write_landing(target)
            if landing is None:
                continue
            if landing in owners:
                path = join_path(join_path(join_path("bindings", key), index), "input")
                yield DefinitionIssue(
                    path,
                    DefinitionErrorCode.COMFYUI_TARGET_COLLISION,
                    {"node": landing[0], "input": landing[1], "binding_key": key, "owner": owners[landing]},
                )
                continue
            owners[landing] = key


def _fps_issues(bindings: Mapping[str, Any], workflow: Mapping[str, Any], media_type: str) -> Iterator[DefinitionIssue]:
    """There can be only one source of truth for the frame rate: the literal values read by multiple ``fps`` read-only bindings must agree.

    The ``frames`` conversion (``round(duration x frame rate) + 1``) applies one frame rate to all frame-count targets.
    When two read-only bindings read different literal values, the definition itself cannot say which frame rate this
    workflow runs at: the construction layer takes the first, the frame count of the other branch is computed at the
    wrong frame rate, and the final cut ends up longer or shorter than the user chose with nobody reporting an error. The
    same applies when the same value is stated both by an ``fps`` binding and by a hand-written constant on a ``frames``
    entry. A binding whose literal value cannot be read does not take part in the check: that means the node or field is
    no longer in the graph, which the target validation reports separately.

    Image endpoints do not have these two semantic keys (``BINDING_KEYS_BY_MEDIA_TYPE``) and do not take part in this check.
    """
    if "fps" not in BINDING_KEYS_BY_MEDIA_TYPE[media_type]:
        return
    literals = fps_literals(workflow, bindings)
    manual = [value for target in targets_of(bindings.get("frames")) if (value := positive_number(target.get("fps")))]
    distinct = sorted({*literals, *manual})
    if len(distinct) > 1:
        yield DefinitionIssue(
            join_path("bindings", "fps"),
            DefinitionErrorCode.COMFYUI_FPS_CONFLICT,
            {"values": " / ".join(_format_fps(value) for value in distinct)},
        )


def _format_fps(value: float) -> str:
    return str(int(value)) if value.is_integer() else str(value)


def _write_landing(target: Mapping[str, Any]) -> tuple[str, str] | None:
    """Which field this target writes a value to. Read-only targets and node-level artifact targets have no landing spot."""
    if target.get("direction") == "read":
        return None
    name = target.get("input")
    return (str(target["node"]), name) if isinstance(name, str) else None


def _auth_variable_issues(path: str, name: str) -> list[DefinitionIssue]:
    """The ``auth`` section of ComfyUI only recognizes ``api_key``: no other variable has anywhere to get a value from.

    The auth section of a declarative definition can reference base variables such as ``base_url``, but the ComfyUI
    client has no such template context, so template evaluation beyond the credential does not exist on this side.
    """
    return [DefinitionIssue(path, DefinitionErrorCode.UNDECLARED_VARIABLE, {"name": name})]


def _api_key_outside_auth_issues(document: Mapping[str, Any]) -> Iterator[DefinitionIssue]:
    """Credentials are written only from the ``auth`` section.

    The workflow is an embedded base copy taken as is and is not template-rendered at submit time, so writing
    ``{{api_key}}`` in it neither takes effect nor distributes the real credential with the exported file.
    """
    for path in _api_key_outside_auth(document):
        yield DefinitionIssue(path, DefinitionErrorCode.API_KEY_OUTSIDE_AUTH)


def _api_key_outside_auth(document: Mapping[str, Any]) -> Iterator[str]:
    for field, value in document.items():
        if field == "auth":
            continue
        yield from _api_key_references(field, value)


def _api_key_references(path: str, value: object) -> Iterator[str]:
    if isinstance(value, str):
        if API_KEY_VARIABLE in PLACEHOLDER.findall(value):
            yield path
    elif isinstance(value, Mapping):
        for key, child in value.items():
            yield from _api_key_references(join_path(path, str(key)), child)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _api_key_references(join_path(path, index), child)
