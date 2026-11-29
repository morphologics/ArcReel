"""Director mode (lib/director_hook): a director_call is checked, and the image backend built from the call's endpoint
definition and limits, with the call ticket in the key's place and the relay as the base URL."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.director_hook import DirectorCallError, build_image_backend, parse_call

DEFINITION = json.loads((Path(__file__).parent / "image_definition.json").read_text(encoding="utf-8"))


def _call(**over):
    raw = {"version": 1, "media": "image", "model_id": "bfl:3@1",
           "base_url": "https://studio.example/director-hook/v1/relay/runware", "endpoint": DEFINITION, "key_ticket": "t" * 40,
           "capabilities": {"text_to_image": True, "image_to_image": True, "max_reference_images": 4},
           "params": {"resolution": "2K", "sizes": ["1408x768", "1024x1024"]}}
    raw.update(over)
    return raw


def test_a_good_call_is_accepted():
    call = parse_call(_call(), media="image")
    assert call.model_id == "bfl:3@1" and call.max_reference_images == 4 and call.params["resolution"] == "2K"


@pytest.mark.parametrize("over, words", [
    ({"version": 2}, "version"),
    ({"media": "video"}, "media"),
    ({"model_id": ""}, "model_id"),
    ({"base_url": "http://studio.example/relay"}, "base_url"),
    ({"key_ticket": ""}, "key_ticket"),
    ({"endpoint": {"kind": "declarative"}}, "endpoint"),
])
def test_bad_calls_are_refused(over, words):
    with pytest.raises(DirectorCallError, match=words):
        parse_call(_call(**over), media="image")


def test_turned_off(monkeypatch):
    monkeypatch.setenv("DIRECTOR_CALLS", "0")
    with pytest.raises(DirectorCallError, match="turned off"):
        parse_call(_call(), media="image")


def test_the_backend_carries_the_calls_model_and_limits():
    from lib.backends.image_backends.base import ImageCapability

    backend = build_image_backend(parse_call(_call(), media="image"))
    assert backend.model == "bfl:3@1"
    assert backend.effective_capabilities == frozenset({ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE})
    text_only = build_image_backend(parse_call(_call(capabilities={"image_to_image": False}), media="image"))
    assert text_only.effective_capabilities == frozenset({ImageCapability.TEXT_TO_IMAGE})


def test_director_results_are_billed_at_the_providers_cost():
    from lib.backends.image_backends.base import ImageGenerationResult
    from lib.billing.ledger import _settlement_from_result

    plain = ImageGenerationResult(image_path="x.png", provider="director", model="bfl:3@1", provider_cost_usd=0.04)
    assert _settlement_from_result("image", plain).cost_amount is None             # the studio's price list, as upstream
    billed = ImageGenerationResult(image_path="x.png", provider="director", model="bfl:3@1", provider_cost_usd=0.04,
                                   billed_by_provider=True)
    s = _settlement_from_result("image", billed)
    assert (s.cost_amount, s.currency) == (0.04, "USD")
    backend = build_image_backend(parse_call(_call(), media="image"))
    assert type(backend).__name__ == "DirectorImageBackend"
