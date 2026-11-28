"""Director mode (lib/director_hook): a director_call is checked, its key fetched for the call, and the image backend
built from the call's endpoint definition and limits."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from lib.director_hook import DirectorCallError, build_image_backend, fetch_key, parse_call

DEFINITION = json.loads((Path(__file__).parent / "image_definition.json").read_text(encoding="utf-8"))


def _call(**over):
    raw = {"version": 1, "media": "image", "model_id": "bfl:3@1", "base_url": "https://api.runware.ai",
           "endpoint": DEFINITION, "key_url": "https://studio.example/director-hook/v1/key", "key_ticket": "t" * 40,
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
    ({"base_url": "http://api.runware.ai"}, "base_url"),
    ({"key_url": "ftp://x"}, "key_url"),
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


async def test_the_key_is_fetched_with_the_ticket():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"provider": "runware", "values": {"api_key": "rw-key"}})

    call = parse_call(_call(), media="image")
    assert await fetch_key(call, transport=httpx.MockTransport(handler)) == "rw-key"
    assert seen == [{"ticket": "t" * 40}]


async def test_a_refused_ticket_says_why():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": "The key ticket is expired"})

    with pytest.raises(DirectorCallError, match="expired"):
        await fetch_key(parse_call(_call(), media="image"), transport=httpx.MockTransport(handler))


def test_the_backend_carries_the_calls_model_and_limits():
    from lib.backends.image_backends.base import ImageCapability

    backend = build_image_backend(parse_call(_call(), media="image"), "rw-key")
    assert backend.model == "bfl:3@1"
    assert backend.effective_capabilities == frozenset({ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE})
    text_only = build_image_backend(parse_call(_call(capabilities={"image_to_image": False}), media="image"), "rw-key")
    assert text_only.effective_capabilities == frozenset({ImageCapability.TEXT_TO_IMAGE})
