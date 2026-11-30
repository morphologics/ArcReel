"""OpenRouterImageBackend unit tests (respx intercepts the transport, no real HTTP).

The size-parameter contract adapts to supported_parameters; the tests cover three groups:
- model not listed / catalog failure -> fall back to the OpenAI-style size;
- declares resolution (gemini family) -> aspect_ratio + resolution, never size (mutually exclusive, 400);
- declares only aspect_ratio (gpt-image family) -> size + aspect_ratio (+ quality).
"""

from __future__ import annotations

import asyncio
import base64
import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from PIL import Image

from lib.backends.image_backends.base import (
    ImageCapability,
    ImageCapabilityError,
    ImageGenerationRequest,
    ImageOutputFormatError,
    ImageOutputMissingError,
    ReferenceImage,
)
from lib.backends.image_backends.openrouter import OpenRouterImageBackend
from lib.backends.providers import PROVIDER_OPENROUTER
from tests.factories import image_bytes
from tests.http_capture import capture_http, only_request, request_json

# A few header bytes of a 1x1 PNG, enough for the disk-write assertions of save_image_from_response_item.
_PNG_1PX = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
).decode("ascii")

_BASE_URL = "https://openrouter.ai/api/v1"
_IMAGES_URL = f"{_BASE_URL}/images"
_MODELS_URL = f"{_BASE_URL}/images/models"


def _ok_response() -> httpx.Response:
    return httpx.Response(200, json={"created": 1, "data": [{"b64_json": _PNG_1PX, "media_type": "image/png"}]})


def _models_response(*models: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": list(models)})


def _enum(name: str, *values: str) -> dict:
    return {name: {"type": "enum", "values": list(values)}}


_GEMINI_LIKE = {
    "id": "google/gemini-3.1-flash-image",
    "supported_parameters": {
        **_enum("resolution", "512", "1K", "2K", "4K"),
        **_enum("aspect_ratio", "1:1", "9:16", "16:9", "21:9"),
        "input_references": {"type": "range", "min": 0, "max": 14},
    },
}
_GPT_IMAGE_LIKE = {
    "id": "openai/gpt-image-2",
    "supported_parameters": {
        **_enum("aspect_ratio", "1:1", "3:2", "2:3", "4:3", "3:4", "16:9", "9:16", "21:9"),
        **_enum("quality", "auto", "low", "medium", "high"),
        "input_references": {"type": "range", "min": 0, "max": 16},
    },
}
_GROK_LIKE = {
    "id": "x-ai/grok-imagine-image-2.0",
    "supported_parameters": {
        **_enum("resolution", "1K", "2K"),
        **_enum("aspect_ratio", "1:1", "9:16", "16:9"),
        **_enum("quality", "low", "medium"),
        "input_references": {"type": "range", "min": 0, "max": 3},
    },
}


def _make_ref(tmp_path: Path, name: str = "ref.png") -> ReferenceImage:
    p = tmp_path / name
    p.write_bytes(image_bytes())
    return ReferenceImage(path=str(p))


def _request(
    tmp_path: Path,
    *,
    refs: list[ReferenceImage] | None = None,
    aspect_ratio: str = "9:16",
    image_size: str | None = "1K",
) -> ImageGenerationRequest:
    return ImageGenerationRequest(
        prompt="a red panda astronaut",
        output_path=tmp_path / "out.png",
        reference_images=refs or [],
        aspect_ratio=aspect_ratio,
        image_size=image_size,
    )


def _run(req: ImageGenerationRequest, *, model: str = "openai/gpt-image-2", api_key: str = "sk-or-test"):
    backend = OpenRouterImageBackend(api_key=api_key, model=model, base_url=_BASE_URL)
    return asyncio.run(backend.generate(req))


def test_caps_and_defaults():
    backend = OpenRouterImageBackend(base_url=_BASE_URL)
    assert backend.capabilities == {ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE}
    assert backend.name == PROVIDER_OPENROUTER
    assert backend.model == "openai/gpt-image-2.6-flare"


def _limit(model: str, *catalog: dict, status: int = 200) -> int:
    backend = OpenRouterImageBackend(api_key="sk-or-test", model=model, base_url=_BASE_URL)
    with capture_http() as router:
        response = _models_response(*catalog) if status == 200 else httpx.Response(status)
        router.get(_MODELS_URL).mock(return_value=response)
        return asyncio.run(backend.reference_image_limit())


def _ref_range(model_id: str, low: int, high: int) -> dict:
    return {"id": model_id, "supported_parameters": {"input_references": {"type": "range", "min": low, "max": high}}}


@pytest.mark.parametrize(
    ("catalog", "status", "expected"),
    [
        pytest.param((_ref_range("m", 0, 3),), 200, 3, id="declared-below-endpoint-cap"),
        pytest.param((_ref_range("m", 0, 20),), 200, 16, id="declared-above-endpoint-cap"),
        pytest.param((), 200, 16, id="model-not-in-catalog"),
        pytest.param((), 500, 16, id="catalog-unavailable"),
        pytest.param(({"id": "m", "supported_parameters": {}},), 200, 0, id="no-input-references"),
    ],
)
def test_reference_image_limit_follows_the_model_declaration(catalog, status, expected):
    """The limit is given by the model's declared input_references in the catalog, capped at the endpoint's 16."""
    assert _limit("m", *catalog, status=status) == expected


def test_unknown_model_falls_back_to_size(tmp_path: Path):
    """Catalog does not contain the model -> fall back to the OpenAI-style size (WxH), no declarative params."""
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response())
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path))
    req_json = request_json(only_request(route))
    assert req_json["model"] == "openai/gpt-image-2"
    # 1K tier short edge 1024, 9:16; take the nearest aligned solution with zero ratio deviation.
    assert req_json["size"] == "1008x1792"
    assert "resolution" not in req_json
    assert "aspect_ratio" not in req_json
    # Params without a declared basis are not sent: no quality either (under OpenAI rules the 1K tier would map to a quality).
    assert "quality" not in req_json
    assert "input_references" not in req_json


def test_discovery_failure_falls_back_to_size(tmp_path: Path):
    """A catalog query failure only affects parameter refinement: generation proceeds with the size fallback, not interrupted."""
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=httpx.Response(500))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path))
    req_json = request_json(only_request(route))
    assert set(req_json) == {"model", "prompt", "n", "size"}


def test_resolution_model_sends_ar_and_resolution_never_size(tmp_path: Path):
    """gemini family declares resolution: aspect_ratio + resolution are sent, size never appears (mutually exclusive, 400)."""
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(_GEMINI_LIKE))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path, image_size="2K"), model="google/gemini-3.1-flash-image")
    req_json = request_json(only_request(route))
    assert req_json["aspect_ratio"] == "9:16"
    assert req_json["resolution"] == "2K"
    assert "size" not in req_json


def test_seed_sent_only_when_declared_or_model_unlisted(tmp_path: Path):
    """seed is only sent to models that declare it; sent as usual when the catalog does not list the model."""
    seeded = {"id": "vendor/seeded", "supported_parameters": {"seed": {"type": "boolean"}}}
    unseeded = {"id": "vendor/unseeded", "supported_parameters": {}}
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(seeded, unseeded))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        for model in ("vendor/seeded", "vendor/unseeded", "vendor/unlisted"):
            req = _request(tmp_path)
            req.seed = 42
            _run(req, model=model)
    sent = [request_json(call.request).get("seed") for call in route.calls]
    assert sent == [42, None, 42]


def test_model_declaring_both_size_and_resolution_takes_resolution(tmp_path: Path):
    """When both size and resolution are declared, use the resolution channel: sending both is rejected with 400, so size is not sent."""
    model = {
        "id": "vendor/both-sizing",
        "supported_parameters": {
            **_enum("size", "1024x1024", "1024x1792"),
            **_enum("resolution", "1K", "2K"),
            **_enum("aspect_ratio", "1:1", "9:16"),
        },
    }
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(model))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path, image_size="1K"), model="vendor/both-sizing")
    req_json = request_json(only_request(route))
    assert req_json["resolution"] == "1K"
    assert req_json["aspect_ratio"] == "9:16"
    assert "size" not in req_json


def test_resolution_model_nearest_ratio_and_omit_low_quality(tmp_path: Path):
    """A ratio not in the declared enum takes the numerically nearest; the grok family's quality enum has no high, so an unmappable tier is omitted."""
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(_GROK_LIKE))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path, aspect_ratio="2:3", image_size="4K"), model="x-ai/grok-imagine-image-2.0")
    req_json = request_json(only_request(route))
    # 2:3 ~ 0.667: 1:1=1.0 differs by 0.333, 9:16 ~ 0.563 differs by 0.104 -> take 9:16.
    assert req_json["aspect_ratio"] == "9:16"
    # 4K tier short edge 2160 exceeds the enum (max 2K) -> after the no-downgrade rule fails, take the largest tier 2K.
    assert req_json["resolution"] == "2K"
    assert "quality" not in req_json
    assert "size" not in req_json


def test_ratio_model_sends_size_ar_and_quality(tmp_path: Path):
    """gpt-image family declares only aspect_ratio: size carries clarity + aspect_ratio locks the ratio + quality on top."""
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(_GPT_IMAGE_LIKE))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path, image_size="2K"))
    req_json = request_json(only_request(route))
    assert req_json["aspect_ratio"] == "9:16"
    assert req_json["quality"] == "high"
    assert "size" in req_json
    assert "resolution" not in req_json


def test_size_computed_from_selected_ratio_not_request_ratio(tmp_path: Path):
    """When the requested ratio is not in the enum: size must be computed from the "chosen tier", from the same source as aspect_ratio, not contradicting it.

    Request 2:3, enum has only 1:1 / 9:16 / 21:9 -> 9:16 is chosen, and size must also be computed for 9:16 (1008x1792),
    not 688x1024 from 2:3 paired with aspect_ratio=9:16 -- the two params would contradict each other.
    """
    model = {
        "id": "openai/gpt-image-2",
        "supported_parameters": {
            **_enum("aspect_ratio", "1:1", "9:16", "21:9"),
            **_enum("quality", "auto", "low", "medium", "high"),
        },
    }
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(model))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path, aspect_ratio="2:3", image_size="1K"))
    req_json = request_json(only_request(route))
    assert req_json["aspect_ratio"] == "9:16"
    assert req_json["size"] == "1008x1792"


def test_known_model_without_sizing_declarations_omits_all(tmp_path: Path):
    """Listed but declares none of size / aspect_ratio / resolution: omit all size params and trust the model default."""
    model = {"id": "meta/muse-image", "supported_parameters": {}}
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(model))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path), model="meta/muse-image")
    req_json = request_json(only_request(route))
    assert "size" not in req_json
    assert "aspect_ratio" not in req_json
    assert "resolution" not in req_json
    assert "quality" not in req_json


def test_models_query_cached_on_the_backend_instance(tmp_path: Path):
    """Catalog results are cached on the backend instance: two generations on one instance query once; an instance built from new config queries again."""
    backend = OpenRouterImageBackend(api_key="sk-or-test", model="openai/gpt-image-2", base_url=_BASE_URL)
    with capture_http() as router:
        models_route = router.get(_MODELS_URL).mock(return_value=_models_response(_GPT_IMAGE_LIKE))
        router.post(_IMAGES_URL).mock(return_value=_ok_response())
        asyncio.run(backend.generate(_request(tmp_path)))
        asyncio.run(backend.generate(_request(tmp_path)))
        assert models_route.call_count == 1
        _run(_request(tmp_path))
    assert models_route.call_count == 2


def test_i2i_sends_data_uri_references(tmp_path: Path):
    ref = _make_ref(tmp_path)
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response())
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path, refs=[ref]))
    req_json = request_json(only_request(route))
    refs_payload = req_json["input_references"]
    assert len(refs_payload) == 1
    assert refs_payload[0]["type"] == "image_url"
    url = refs_payload[0]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == image_bytes()


def test_missing_ref_files_raise_rather_than_silent_t2i(tmp_path: Path):
    ghost = ReferenceImage(path=str(tmp_path / "nope.png"))
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response())
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        with pytest.raises(ImageCapabilityError) as ei:
            _run(_request(tmp_path, refs=[ghost]))
    assert ei.value.code == "image_reference_images_unreadable"
    assert not route.called


def test_partial_missing_refs_fail_loud_without_submitting(tmp_path: Path):
    """One of several reference images is missing: skipping it would shift later images forward so "image N" points wrong; must error and send no /images request."""
    refs = [
        _make_ref(tmp_path, "a.png"),
        ReferenceImage(path=str(tmp_path / "ghost.png")),
        _make_ref(tmp_path, "c.png"),
    ]
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response())
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        with pytest.raises(ImageCapabilityError) as ei:
            _run(_request(tmp_path, refs=refs))
    assert ei.value.code == "image_reference_images_unreadable"
    assert "ghost.png" in str(ei.value.params.get("names", ""))
    assert not route.called


def test_refs_over_declared_max_rejected_without_submitting(tmp_path: Path):
    """More reference images than the model limit (the orchestration layer numbered them from another catalog reading): error and no /images,
    rather than truncating and billing as usual.
    """
    refs = [_make_ref(tmp_path, f"ref-{i}.png") for i in range(5)]
    model = _ref_range("x-ai/grok-imagine-image-2.0", 0, 3)
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(model))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        with pytest.raises(ImageCapabilityError) as ei:
            _run(_request(tmp_path, refs=refs), model="x-ai/grok-imagine-image-2.0")
    assert ei.value.code == "image_reference_images_exceeded"
    assert ei.value.params == {
        "model": "x-ai/grok-imagine-image-2.0",
        "limit": 3,
        "count": 5,
        "names": "ref-3.png, ref-4.png",
    }
    assert not route.called


def test_edit_only_model_rejects_text_to_image(tmp_path: Path):
    """The model declares an input_references minimum of 1 (edit only) but no reference image is given: report text-to-image unsupported, no /images request."""
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(_ref_range("krea/k3-edit", 1, 8)))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        with pytest.raises(ImageCapabilityError) as ei:
            _run(_request(tmp_path), model="krea/k3-edit")
    assert ei.value.code == "image_endpoint_mismatch_no_t2i"
    assert not route.called


def test_fractional_resolution_tier_is_the_smallest_non_downgrading(tmp_path: Path):
    """Fractional tiers like 1.5K are recognized too: a 2K request (short edge 1440) picks 1.5K instead of jumping to 2K."""
    model = {
        "id": "tencent/hy-image",
        "supported_parameters": {**_enum("resolution", "1K", "1.5K", "2K", "4K"), **_enum("aspect_ratio", "9:16")},
    }
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(model))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path, image_size="2K"), model="tencent/hy-image")
    assert request_json(only_request(route))["resolution"] == "1.5K"


def test_catalog_failure_is_not_requeried_within_the_failure_window(tmp_path: Path):
    """Catalog query failures are cached briefly: the next generation within the window does not query the catalog; after the window it queries again."""
    now = [1000.0]
    backend = OpenRouterImageBackend(
        api_key="sk-or-test", model="openai/gpt-image-2", base_url=_BASE_URL, clock=lambda: now[0]
    )
    with capture_http() as router:
        models_route = router.get(_MODELS_URL).mock(return_value=httpx.Response(503))
        router.post(_IMAGES_URL).mock(return_value=_ok_response())
        asyncio.run(backend.generate(_request(tmp_path)))
        now[0] += 59
        asyncio.run(backend.generate(_request(tmp_path)))
        assert models_route.call_count == 1
        now[0] += 2
        asyncio.run(backend.generate(_request(tmp_path)))
    assert models_route.call_count == 2


def test_concurrent_first_lookups_query_the_catalog_once():
    """Concurrent first queries on the same instance are serialized: the catalog is queried once and everyone gets the same result."""
    backend = OpenRouterImageBackend(api_key="sk-or-test", model="m", base_url=_BASE_URL)

    async def both() -> list[int]:
        return list(await asyncio.gather(backend.reference_image_limit(), backend.reference_image_limit()))

    with capture_http() as router:
        models_route = router.get(_MODELS_URL).mock(return_value=_models_response(_ref_range("m", 0, 3)))
        limits = asyncio.run(both())
    assert limits == [3, 3]
    assert models_route.call_count == 1


def _image_bytes(fmt: str) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buffer, format=fmt)
    return buffer.getvalue()


def test_non_png_raster_output_is_stored_as_png(tmp_path: Path):
    """The model returns JPEG: it is written as PNG, so the artifact format matches the fixed .png path."""
    jpeg = base64.b64encode(_image_bytes("JPEG")).decode("ascii")
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response())
        router.post(_IMAGES_URL).mock(
            return_value=httpx.Response(200, json={"data": [{"b64_json": jpeg, "media_type": "image/jpeg"}]})
        )
        _run(_request(tmp_path))
    with Image.open(tmp_path / "out.png") as stored:
        assert stored.format == "PNG"


def test_url_output_is_downloaded_and_stored_as_png(tmp_path: Path):
    """The response carries only the artifact URL: after download it is likewise converted to PNG and written."""
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response())
        router.post(_IMAGES_URL).mock(
            return_value=httpx.Response(200, json={"data": [{"url": "https://cdn.example.com/out.jpg"}]})
        )
        router.get("https://cdn.example.com/out.jpg").mock(
            return_value=httpx.Response(200, content=_image_bytes("JPEG"))
        )
        _run(_request(tmp_path))
    with Image.open(tmp_path / "out.png") as stored:
        assert stored.format == "PNG"


def test_vector_output_raises_structured_failure(tmp_path: Path):
    """The model returns SVG: it cannot be rasterized, so an error with a stable code is raised and no mislabeled artifact is left."""
    svg = base64.b64encode(b'<svg xmlns="http://www.w3.org/2000/svg"/>').decode("ascii")
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response())
        router.post(_IMAGES_URL).mock(
            return_value=httpx.Response(200, json={"data": [{"b64_json": svg, "media_type": "image/svg+xml"}]})
        )
        with pytest.raises(ImageOutputFormatError) as ei:
            _run(_request(tmp_path))
    assert ei.value.code == "image_output_format_unsupported"
    assert ei.value.params == {"model": "openai/gpt-image-2", "media_type": "image/svg+xml"}
    assert not (tmp_path / "out.png").exists()


def test_vector_only_model_rejected_before_the_billed_request(tmp_path: Path):
    """The catalog declares SVG-only output: the artifact can never become PNG, so no billed generation request is sent."""
    model = {"id": "recraft/recraft-v4-vector", "supported_parameters": {**_enum("output_format", "svg")}}
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(model))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        with pytest.raises(ImageOutputFormatError) as ei:
            _run(_request(tmp_path), model="recraft/recraft-v4-vector")
    assert ei.value.params == {"model": "recraft/recraft-v4-vector", "media_type": "svg"}
    assert not route.called


def test_png_output_format_requested_when_declared(tmp_path: Path):
    model = {"id": "vendor/fmt", "supported_parameters": {**_enum("output_format", "png", "jpeg", "webp")}}
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(model))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path), model="vendor/fmt")
    assert request_json(only_request(route))["output_format"] == "png"


def test_path_overrides_change_the_urls_actually_sent(tmp_path: Path):
    """Path override (docs/adr/0101): both generation and catalog queries are sent with the override path appended to the provider's base_url."""
    from lib.custom_provider.endpoints import ENDPOINT_REGISTRY

    provider = SimpleNamespace(provider_id="custom-or", base_url="https://relay.example/api/v1", api_key="sk")
    backend = ENDPOINT_REGISTRY["openrouter-images"].build_backend(
        cast("Any", provider),
        "openai/gpt-image-2",
        {"generate": "/v2/generate", "model_catalog": "/v2/catalog"},
    )
    with capture_http() as router:
        catalog = router.get("https://relay.example/api/v1/v2/catalog").mock(return_value=_models_response())
        generate = router.post("https://relay.example/api/v1/v2/generate").mock(return_value=_ok_response())
        asyncio.run(backend.generate(_request(tmp_path)))
    assert catalog.call_count == 1
    assert generate.call_count == 1


def test_refs_within_declared_max_all_sent(tmp_path: Path):
    refs = [_make_ref(tmp_path, f"ref-{i}.png") for i in range(3)]
    model = {
        "id": "x-ai/grok-imagine-image-2.0",
        "supported_parameters": {"input_references": {"type": "range", "min": 0, "max": 3}},
    }
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(model))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path, refs=refs), model="x-ai/grok-imagine-image-2.0")
    assert len(request_json(only_request(route))["input_references"]) == 3


def test_n_sent_only_when_declared_or_model_unlisted(tmp_path: Path):
    """n follows the same rule as seed: listed but undeclared is not sent; declared or unlisted carries n=1 as usual."""
    with_n = {"id": "vendor/with-n", "supported_parameters": {"n": {"type": "range", "min": 1, "max": 4}}}
    without_n = {"id": "vendor/without-n", "supported_parameters": {}}
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(with_n, without_n))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        for model in ("vendor/with-n", "vendor/without-n", "vendor/unlisted"):
            _run(_request(tmp_path), model=model)
    assert [request_json(call.request).get("n") for call in route.calls] == [1, None, 1]


def test_declared_size_enum_picks_closest_declared_value(tmp_path: Path):
    """Declared WxH enum: pick the tier with the closest ratio whose short edge is not below the requested tier; never synthesize a value outside the enum."""
    model = {
        "id": "vendor/size-enum",
        "supported_parameters": {**_enum("size", "1024x1024", "1024x1792", "1792x1024", "auto")},
    }
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(model))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path, aspect_ratio="9:16", image_size="1K"), model="vendor/size-enum")
    assert request_json(only_request(route))["size"] == "1024x1792"


def test_size_enum_with_only_auto_sends_auto(tmp_path: Path):
    """The size enum has only auto: send the declared auto, never synthesize a WxH outside the enum."""
    model = {"id": "vendor/size-auto", "supported_parameters": {**_enum("size", "auto")}}
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(model))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path, aspect_ratio="9:16", image_size="1K"), model="vendor/size-auto")
    assert request_json(only_request(route))["size"] == "auto"


def test_listed_model_without_input_references_rejects_i2i(tmp_path: Path):
    """The catalog lists the model but declares no input_references: any reference image reports image-to-image unsupported, no /images request."""
    model = {"id": "vendor/t2i-only", "supported_parameters": {**_enum("aspect_ratio", "1:1", "9:16")}}
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(model))
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        with pytest.raises(ImageCapabilityError) as ei:
            _run(_request(tmp_path, refs=[_make_ref(tmp_path)]), model="vendor/t2i-only")
    assert ei.value.code == "image_endpoint_mismatch_no_i2i"
    assert not route.called


def test_zero_ref_model_rejects_i2i_fail_loud(tmp_path: Path):
    """input_references declared with a limit of 0 but reference images given: fail loudly instead of silently dropping images and billing as usual."""
    model = {
        "id": "inclusionai/ming-image-0.1-design",
        "supported_parameters": {"input_references": {"type": "range", "min": 0, "max": 0}},
    }
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response(model))
        router.post(_IMAGES_URL).mock(return_value=_ok_response())
        with pytest.raises(ImageCapabilityError):
            _run(_request(tmp_path, refs=[_make_ref(tmp_path)]), model="inclusionai/ming-image-0.1-design")


def test_saves_b64_png(tmp_path: Path):
    out = tmp_path / "out.png"
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response())
        router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path))
    assert out.read_bytes().startswith(b"\x89PNG")


def test_auth_header_carries_api_key(tmp_path: Path):
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response())
        route = router.post(_IMAGES_URL).mock(return_value=_ok_response())
        _run(_request(tmp_path))
    assert route.calls
    assert route.calls[0].request.headers["Authorization"] == "Bearer sk-or-test"


@pytest.mark.parametrize(
    "body", [b'{"data": []}', b"null", b'{"data": [{}]}'], ids=["empty-data", "null-body", "no-image"]
)
def test_response_without_image_raises_structured_failure(tmp_path: Path, body):
    """The success response carries no image: raise an error with a stable code; the read side renders the text by language."""
    with capture_http() as router:
        router.get(_MODELS_URL).mock(return_value=_models_response())
        router.post(_IMAGES_URL).mock(
            return_value=httpx.Response(200, content=body, headers={"Content-Type": "application/json"})
        )
        with pytest.raises(ImageOutputMissingError) as ei:
            _run(_request(tmp_path))
    assert ei.value.code == "image_output_missing"
    assert ei.value.params == {"model": "openai/gpt-image-2"}
