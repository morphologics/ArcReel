"""Import routing: payloads with kind are endpoint definitions; the rest are told apart by ComfyUI's two
export formats.
"""

from __future__ import annotations

from typing import Any

import pytest

from arcreel_market_core.endpoint_definition import validate_definition
from lib.custom_provider.comfyui.import_shapes import ImportShape, route_import_payload, ui_workflow_refusal
from tests.factories import comfyui_api_workflow, comfyui_endpoint_definition, custom_endpoint_definition

#: Canvas save from ComfyUI "Export": nodes are in the ``nodes`` array, links are listed separately in
#: ``links``, and there is no ``class_type``.
UI_WORKFLOW: dict[str, Any] = {
    "last_node_id": 9,
    "last_link_id": 12,
    "nodes": [{"id": 6, "type": "CLIPTextEncode", "widgets_values": ["一只猫"]}],
    "links": [[1, 4, 1, 6, 0, "CLIP"]],
    "version": 0.4,
}


@pytest.mark.parametrize(
    "document",
    [
        custom_endpoint_definition(),
        comfyui_endpoint_definition(),
        {"kind": "谁也不认得的 kind"},
    ],
)
def test_anything_carrying_a_kind_is_an_endpoint_definition(document: object):
    shape, routed = route_import_payload(document, media_type="video")

    assert shape is ImportShape.ENDPOINT_DEFINITION
    assert routed is document


@pytest.mark.parametrize("document", [[], "裸串", 7, None])
def test_a_non_object_payload_stays_on_the_definition_path(document: object):
    """A type error at the root is reported by the definition's container layer and should not be
    re-labelled as "this is not a workflow".
    """
    shape, routed = route_import_payload(document, media_type="video")

    assert shape is ImportShape.ENDPOINT_DEFINITION
    assert routed is document


def test_a_definition_that_forgot_its_kind_stays_on_the_definition_path():
    """An object without a single node is not a workflow: a definition that forgot kind should hear "missing
    kind", not have every section treated as a node and get back a string of secondary errors located at
    workflow.<section name>.
    """
    definition = custom_endpoint_definition()
    del definition["kind"]

    shape, routed = route_import_payload(definition, media_type="video")

    assert shape is ImportShape.ENDPOINT_DEFINITION
    assert [(issue.path, issue.code.value) for issue in validate_definition(routed).errors] == [("$", "missing_field")]


def test_a_workflow_with_one_malformed_node_is_still_a_workflow():
    """A broken node is pointed out one by one by the workflow schema; the whole payload does not switch to
    another path.
    """
    workflow = {**comfyui_api_workflow(), "10": {"inputs": {"text": "缺 class_type"}}}

    shape, _ = route_import_payload(workflow, media_type="video")

    assert shape is ImportShape.COMFYUI_API_WORKFLOW


def test_a_ui_format_workflow_is_singled_out():
    shape, routed = route_import_payload(UI_WORKFLOW, media_type="video")

    assert shape is ImportShape.COMFYUI_UI_WORKFLOW
    assert routed is UI_WORKFLOW


def test_a_node_named_nodes_does_not_look_like_the_ui_format():
    """In the API format keys are node ids and values are node objects; the UI format's ``nodes`` is an
    array, so the two cannot collide.
    """
    workflow = {**comfyui_api_workflow(), "nodes": {"class_type": "SaveVideo"}, "links": {}}

    shape, _ = route_import_payload(workflow, media_type="video")

    assert shape is ImportShape.COMFYUI_API_WORKFLOW


@pytest.mark.parametrize("media_type", ["image", "video"])
def test_an_api_workflow_is_wrapped_into_a_definition(media_type: str):
    workflow = comfyui_api_workflow()

    shape, routed = route_import_payload(workflow, media_type=media_type)

    assert shape is ImportShape.COMFYUI_API_WORKFLOW
    assert routed["kind"] == "comfyui"
    assert routed["media_type"] == media_type
    assert routed["workflow"] == workflow


def test_the_wrapped_definition_carries_no_bindings_yet():
    """An empty object means "nothing has been inferred yet", while a per-key empty list would read as
    "explicitly unsupported".
    """
    _, routed = route_import_payload(comfyui_api_workflow(), media_type="video")

    assert routed["bindings"] == {}


def test_the_wrapped_definition_only_fails_on_the_two_required_bindings():
    """The wrapped result holds everywhere except that the bindings are empty: its only problem is that it
    is not bound yet.
    """
    _, routed = route_import_payload(comfyui_api_workflow(), media_type="video")

    codes = [(issue.path, issue.code.value) for issue in validate_definition(routed).errors]

    assert codes == [
        ("bindings.prompt", "comfyui_binding_required"),
        ("bindings.output", "comfyui_binding_required"),
    ]


def test_the_ui_format_refusal_names_its_own_code():
    diagnostics = ui_workflow_refusal()

    assert [(issue.path, issue.code.value) for issue in diagnostics.errors] == [("$", "comfyui_ui_format_workflow")]
