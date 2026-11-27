"""`take: first` on an input (YouReel): a list source used as one value, for provider fields that take one picture
(Runware upscale: `inputs.image`).

输入声明的 `take: first`（YouReel）：列表素材作单值使用，用于只收一张图的供应商字段（Runware 放大：`inputs.image`）。
"""

from __future__ import annotations

from typing import Any

from definition_factories import image_endpoint_definition

from arcreel_market_core.endpoint_definition import validate_definition
from arcreel_market_core.endpoint_definition.template_engine import AssetData, encode_inputs


def test_take_first_encodes_the_first_item_as_one_value():
    declarations = {"image": {"source": "reference_images", "encoding": "data_uri", "take": "first"}}
    one = encode_inputs(declarations, {"reference_images": [AssetData("image/png", b"a"), AssetData("image/png", b"b")]})
    assert one == {"image": "data:image/png;base64,YQ=="}
    assert encode_inputs(declarations, {"reference_images": []}) == {"image": None}
    assert encode_inputs(declarations, {}) == {"image": None}


def _upscale_definition(take: str | None) -> dict[str, Any]:
    definition = image_endpoint_definition()
    decl: dict[str, Any] = {"source": "reference_images", "encoding": "data_uri"}
    if take:
        decl["take"] = take
    definition["inputs"] = {"image": decl}
    definition["submit"]["body"] = {"model": "{{ model }}", "upscaleFactor": 2, "inputs": {"image": "{{ inputs.image }}"}}
    definition["capabilities"] = {"image_to_image": True, "max_reference_images": 1}
    return definition


def test_a_take_first_input_is_used_as_a_plain_placeholder():
    diagnostics = validate_definition(_upscale_definition("first"))
    assert diagnostics.errors == ()


def test_without_take_first_a_list_input_still_needs_each():
    diagnostics = validate_definition(_upscale_definition(None))
    assert any(issue.code.value == "list_input_requires_each" for issue in diagnostics.errors), diagnostics.errors


def test_take_accepts_only_first():
    diagnostics = validate_definition(_upscale_definition("last"))
    assert diagnostics.errors


#: the YouReel Runware upscale endpoint (SBI includes/studio_runware/upscale.json): one picture, the factor as the size
RUNWARE_UPSCALE: dict[str, Any] = {
    "kind": "declarative",
    "schema_version": "1.2.0",
    "media_type": "image",
    "meta": {"name": "Runware Upscale", "author": "SBI", "version": "1.0.0"},
    "auth": {"headers": {"Authorization": "Bearer {{ api_key }}"}},
    "inputs": {"image": {"source": "reference_images", "encoding": "data_uri", "take": "first", "required": True}},
    "enum_maps": {"resolution": {"2x": 2, "4x": 4}},
    "defaults": {"resolution": "2x"},
    "submit": {
        "method": "POST",
        "url": "{{ base_url }}/v1",
        "body": [{"taskType": "upscale", "taskUUID": "{{ task_uuid }}", "deliveryMethod": "async", "model": "{{ model }}",
                  "upscaleFactor": "{{ resolution }}", "outputType": "URL", "outputFormat": "PNG", "includeCost": True,
                  "inputs": {"image": "{{ inputs.image }}"}}],
        "extract": {"task_id": ["$.data[0].taskUUID"], "error": ["$.errors[0].message", "$.error"]},
    },
    "poll": {
        "method": "POST",
        "url": "{{ base_url }}/v1",
        "body": [{"taskType": "getResponse", "taskUUID": "{{ task_id }}"}],
        "extract": {"status": ["$.data[0].status"], "failure": ["$.errors[0].message"],
                    "image_url": ["$.data[0].imageURL"], "error": ["$.errors[0].message"]},
    },
    "status_map": {"processing": "running", "success": "succeeded", "error": "failed"},
    "capabilities": {"image_to_image": True, "max_reference_images": 1},
}


def test_the_runware_upscale_definition_is_valid():
    diagnostics = validate_definition(RUNWARE_UPSCALE)
    assert diagnostics.errors == (), diagnostics.errors
