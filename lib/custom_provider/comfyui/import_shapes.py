"""Import routing: is a pasted JSON an endpoint definition, an API-format workflow, or a UI-format workflow?

The most common file users have is not an endpoint definition but a workflow exported by ComfyUI itself, and the export menu
has two items: "Export" gives the UI format (a canvas save with ``nodes`` / ``links``, no ``class_type``, can't be
submitted), "Export (API)" gives the node table used for submission. Neither carries ``kind``, so they are told apart by
shape: otherwise the user could only guess from a pile of field-level errors that they used the wrong menu item.

The API format is wrapped here into a ``kind: comfyui`` definition with empty node bindings: wrapping only brings it onto
the endpoint definition path; binding inference is a separate step, and at this point no semantic is resolved yet.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from arcreel_market_core.comfyui.validator import CURRENT_SCHEMA_VERSION
from arcreel_market_core.comfyui.workflow import has_any_node
from arcreel_market_core.definition_diagnostics import (
    ROOT_PATH,
    DefinitionDiagnostics,
    DefinitionErrorCode,
    DefinitionIssue,
)
from arcreel_market_core.endpoint_definition.kinds import COMFYUI_KIND

#: Placeholder values written into ``meta`` when auto-wrapping: the raw workflow has no author or name to take; the user rewrites them before saving.
PLACEHOLDER_META_NAME = "ComfyUI workflow"
PLACEHOLDER_META_AUTHOR = "unknown"
PLACEHOLDER_META_VERSION = "1.0.0"


class ImportShape(StrEnum):
    """一份导入载荷的形状。"""

    ENDPOINT_DEFINITION = "endpoint_definition"
    #: ComfyUI "Export (API)" node table, automatically wrapped into a ComfyUI endpoint definition.
    COMFYUI_API_WORKFLOW = "comfyui_api_workflow"
    #: ComfyUI "Export" canvas save; can't be submitted, rejected with a prompt to use Export (API) instead.
    COMFYUI_UI_WORKFLOW = "comfyui_ui_workflow"


def route_import_payload(document: object, *, media_type: str) -> tuple[ImportShape, Any]:
    """Determine the shape of an import payload, and when it is an API workflow also wrap it into an endpoint definition.

    Non-objects always go as endpoint definitions: the definition's container layer already reports "definition must be an
    object", and switching to "this is not a workflow" would describe the same root type error as two things. The UI format is
    recognized by ``nodes`` being an array plus a ``links``: API format keys are node ids whose values are node objects, not arrays, so the two can't collide.

    An object with no nodes at all also goes as an endpoint definition: an endpoint definition that forgot ``kind`` should hear
    "missing kind" here, not have each of its sections treated as a node and get back a series of secondary errors located at ``workflow.<section name>``.
    """
    if not isinstance(document, Mapping) or "kind" in document:
        return ImportShape.ENDPOINT_DEFINITION, document
    if isinstance(document.get("nodes"), list) and "links" in document:
        return ImportShape.COMFYUI_UI_WORKFLOW, document
    if not has_any_node(document):
        return ImportShape.ENDPOINT_DEFINITION, document
    return ImportShape.COMFYUI_API_WORKFLOW, wrap_api_workflow(document, media_type=media_type)


def ui_workflow_refusal() -> DefinitionDiagnostics:
    """Refusal reason for the UI format: it doesn't go into the definition validator; one structured diagnostic says which export menu to use instead."""
    return DefinitionDiagnostics(errors=(DefinitionIssue(ROOT_PATH, DefinitionErrorCode.COMFYUI_UI_FORMAT_WORKFLOW),))


def wrap_api_workflow(workflow: Mapping[str, Any], *, media_type: str) -> dict[str, Any]:
    """Wrap a raw API workflow into a ComfyUI endpoint definition.

    ``bindings`` is an empty object rather than per-key empty lists: an empty list means "explicitly unsupported", while at this
    point every item simply hasn't been inferred yet. The produced definition therefore fails "prompt and artifact must be bound", which is its true state.
    """
    return {
        "kind": COMFYUI_KIND,
        "schema_version": CURRENT_SCHEMA_VERSION,
        "meta": {
            "name": PLACEHOLDER_META_NAME,
            "author": PLACEHOLDER_META_AUTHOR,
            "version": PLACEHOLDER_META_VERSION,
        },
        "media_type": media_type,
        "workflow": dict(workflow),
        "bindings": {},
    }
