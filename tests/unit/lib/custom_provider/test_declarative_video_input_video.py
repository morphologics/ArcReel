"""Video edits (YouReel Director): the ``input_video`` source with ``encoding: "raw"`` puts a provider-side media
reference (Runware media UUID or https URL) into a declarative video request as is."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from arcreel_market_core.endpoint_definition import validate_definition
from arcreel_market_core.endpoint_definition.template_engine import (
    AssetData,
    TemplateRenderError,
    encode_inputs,
)
from arcreel_market_core.video_backend_contract import VideoGenerationRequest
from lib.custom_provider.declarative_backend import DeclarativeRuntimeError, DeclarativeVideoBackend
from tests.fakes import bounded_poll_clock
from tests.http_capture import capture_http, request_json
from tests.factories import image_bytes

CLIP = "3f2a9c1e-5b7d-4e8f-9a01-23456789abcd"

#: shaped like Director's Runware videoInference definition (director/studio_endpoints/video.json), as a video EDIT
RUNWARE_EDIT: dict[str, Any] = {
    "kind": "declarative",
    "schema_version": "1.2.0",
    "media_type": "video",
    "meta": {"name": "Runware Video Edit", "author": "YouReel Director", "version": "1.0.0"},
    "auth": {"headers": {"Authorization": "Bearer {{ api_key }}"}},
    "inputs": {
        "video": {"source": "input_video", "encoding": "raw", "required": True},
        "refs": {"source": "reference_images", "encoding": "data_uri"},
    },
    "submit": {
        "method": "POST",
        "url": "{{ base_url }}/v1",
        "body": [
            {
                "taskType": "videoInference",
                "taskUUID": "{{ task_uuid }}",
                "deliveryMethod": "async",
                "model": "{{ model }}",
                "positivePrompt": "{{ prompt }}",
                "resolution": "{{ resolution }}",
                "seed": "{{ seed }}",
                "numberResults": 1,
                "outputType": "URL",
                "outputFormat": "MP4",
                "includeCost": True,
                "inputs": {
                    "video": "{{ inputs.video }}",
                    "referenceImages": [{"$when": "refs", "$each": {"in": "inputs.refs", "as": "r", "item": "{{ r }}"}}],
                },
            }
        ],
        "extract": {"task_id": ["$.data[0].taskUUID"], "error": ["$.errors[0].message", "$.error"]},
    },
    "poll": {
        "method": "POST",
        "url": "{{ base_url }}/v1",
        "body": [{"taskType": "getResponse", "taskUUID": "{{ task_id }}"}],
        "extract": {
            "status": ["$.data[0].status"],
            "failure": ["$.errors[0].message"],
            "video_url": ["$.data[0].videoURL"],
            "cost_usd": ["$.data[0].cost"],
            "error": ["$.errors[0].message"],
        },
    },
    "status_map": {"processing": "running", "success": "succeeded", "error": "failed"},
    "capabilities": {"max_reference_images": 4},
}


def _request(tmp_path: Path, **overrides) -> VideoGenerationRequest:
    values: dict[str, Any] = {
        "prompt": "make it snow",
        "output_path": tmp_path / "out.mp4",
        "aspect_ratio": "16:9",
        "duration_seconds": 8,
        "resolution": "720p",
    }
    values.update(overrides)
    return VideoGenerationRequest(**values)


def _backend(definition: dict[str, Any]) -> DeclarativeVideoBackend:
    return DeclarativeVideoBackend(
        api_key="secret", base_url="https://api.runware.test", model="pixverse:1@modify", definition=definition,
        provider="director",
    )


async def _generate(tmp_path: Path, definition: dict[str, Any], request: VideoGenerationRequest):
    with capture_http() as router, bounded_poll_clock():
        submit = router.post("https://api.runware.test/v1").mock(
            side_effect=[
                httpx.Response(200, json={"data": [{"taskUUID": "job-1"}]}),
                httpx.Response(200, json={"data": [{"status": "success", "videoURL": "https://cdn.test/v.mp4",
                                                    "cost": 0.3}]}),
            ]
        )
        router.get("https://cdn.test/v.mp4").mock(return_value=httpx.Response(200, content=b"video"))
        result = await _backend(definition).generate(request)
    return result, request_json(submit.calls[0].request)


def test_the_edit_definition_is_valid():
    diagnostics = validate_definition(RUNWARE_EDIT)
    assert diagnostics.errors == (), diagnostics.errors


def test_raw_is_only_for_input_video_and_input_video_only_raw():
    wrong_encoding = copy.deepcopy(RUNWARE_EDIT)
    wrong_encoding["inputs"]["video"]["encoding"] = "data_uri"
    raw_picture = copy.deepcopy(RUNWARE_EDIT)
    raw_picture["inputs"]["refs"]["encoding"] = "raw"
    for definition in (wrong_encoding, raw_picture):
        codes = [issue.code.value for issue in validate_definition(definition).errors]
        assert "unknown_asset_encoding" in codes, codes
    image = copy.deepcopy(RUNWARE_EDIT)
    image["media_type"] = "image"
    codes = [issue.code.value for issue in validate_definition(image).errors]
    assert "media_type_field_not_allowed" in codes, codes   # a picture definition takes no clip


def test_encode_inputs_passes_a_value_source_as_is():
    declarations = {"video": {"source": "input_video", "encoding": "raw"}}
    assert encode_inputs(declarations, {"input_video": CLIP}) == {"video": CLIP}
    assert encode_inputs(declarations, {"input_video": None}) == {"video": None}
    assert encode_inputs(declarations, {}) == {"video": None}
    with pytest.raises(TemplateRenderError):
        encode_inputs({"video": {"source": "input_video", "encoding": "base64"}}, {"input_video": CLIP})
    with pytest.raises(TemplateRenderError):
        encode_inputs({"pic": {"source": "start_image", "encoding": "raw"}}, {"start_image": AssetData("image/png", b"x")})


async def test_the_clip_and_reference_pictures_reach_the_body(tmp_path):
    ref = tmp_path / "ref.png"
    ref.write_bytes(image_bytes())
    result, body = await _generate(
        tmp_path, RUNWARE_EDIT, _request(tmp_path, input_video=CLIP, reference_images=[ref])
    )
    (task,) = body
    assert task["inputs"]["video"] == CLIP
    (picture,) = task["inputs"]["referenceImages"]
    assert picture.startswith("data:image/png;base64,")
    # no duration / width / height in this template; resolution goes as given, the absent seed is left out
    assert task["resolution"] == "720p" and "duration" not in task and "seed" not in task and "width" not in task
    assert result.provenance == {"provider_cost_usd": 0.3}


async def test_an_https_clip_and_no_reference_pictures(tmp_path):
    url = "https://media.example/clip.mp4"
    _result, body = await _generate(tmp_path, RUNWARE_EDIT, _request(tmp_path, input_video=url))
    assert body[0]["inputs"] == {"video": url}   # the empty reference list is dropped


async def test_a_required_clip_missing_fails_before_submitting(tmp_path):
    with capture_http() as router:
        submit = router.post("https://api.runware.test/v1")
        with pytest.raises(DeclarativeRuntimeError) as caught:
            await _backend(RUNWARE_EDIT).generate(_request(tmp_path))
    assert caught.value.code == "declarative_template_render_failed"
    assert "video" in caught.value.params["detail"]
    assert submit.call_count == 0


async def test_a_clip_sent_to_a_definition_without_one_fails_before_submitting(tmp_path):
    plain = copy.deepcopy(RUNWARE_EDIT)
    del plain["inputs"]["video"]
    plain["submit"]["body"][0]["inputs"] = {
        "referenceImages": [{"$when": "refs", "$each": {"in": "inputs.refs", "as": "r", "item": "{{ r }}"}}]
    }
    assert validate_definition(plain).errors == ()
    with capture_http() as router:
        submit = router.post("https://api.runware.test/v1")
        with pytest.raises(DeclarativeRuntimeError) as caught:
            await _backend(plain).generate(_request(tmp_path, input_video=CLIP))
    assert "input video" in caught.value.params["detail"]
    assert submit.call_count == 0


async def test_a_definition_without_the_clip_is_unchanged(tmp_path):
    plain = copy.deepcopy(RUNWARE_EDIT)
    del plain["inputs"]["video"]
    plain["submit"]["body"][0]["inputs"] = {
        "referenceImages": [{"$when": "refs", "$each": {"in": "inputs.refs", "as": "r", "item": "{{ r }}"}}]
    }
    _result, body = await _generate(tmp_path, plain, _request(tmp_path))
    assert body[0].get("inputs") in (None, {}) and CLIP not in json.dumps(body)
