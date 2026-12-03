"""YouReel calls (lib/youreel_call): a youreel_call is checked, and the image backend built from the call's endpoint
definition and limits, with the call ticket in the key's place and the relay as the base URL."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.youreel_call import YoureelCallError, allowed_durations, build_image_backend, build_video_backend, parse_call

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
    with pytest.raises(YoureelCallError, match=words):
        parse_call(_call(**over), media="image")


def test_turned_off(monkeypatch):
    monkeypatch.setenv("YOUREEL_CALLS", "0")
    with pytest.raises(YoureelCallError, match="turned off"):
        parse_call(_call(), media="image")


def test_the_backend_carries_the_calls_model_and_limits():
    from lib.backends.image_backends.base import ImageCapability

    backend = build_image_backend(parse_call(_call(), media="image"))
    assert backend.model == "bfl:3@1"
    assert backend.effective_capabilities == frozenset({ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE})
    text_only = build_image_backend(parse_call(_call(capabilities={"image_to_image": False}), media="image"))
    assert text_only.effective_capabilities == frozenset({ImageCapability.TEXT_TO_IMAGE})


# ---- video (YouReel Director audition videos) ----
# The fixtures are copies of Director's backend/director/studio_endpoints/video.json and video-preset.json.
VIDEO_DEFINITION = json.loads((Path(__file__).parent / "video_definition.json").read_text(encoding="utf-8"))
VIDEO_PRESET_DEFINITION = json.loads(
    (Path(__file__).parent / "video_preset_definition.json").read_text(encoding="utf-8")
)


def _video_call(**over):
    raw = {"version": 1, "media": "video", "provider": "runware", "model_id": "minimax:4@1",
           "base_url": "https://studio.example/director-hook/v1/relay/runware", "endpoint": VIDEO_DEFINITION,
           "key_ticket": "t" * 40,
           "capabilities": {"first_frame": True, "last_frame": False, "text_to_video": True, "max_reference_images": 0},
           "params": {"durations": [6, 10]}, "director_ref": {"node": "n1"}}
    raw.update(over)
    return raw


@pytest.mark.parametrize("definition", [VIDEO_DEFINITION, VIDEO_PRESET_DEFINITION])
def test_directors_video_definitions_build_a_video_backend(definition):
    from lib.custom_provider.backends import CustomVideoBackend

    backend = build_video_backend(parse_call(_video_call(endpoint=definition), media="video"))
    assert isinstance(backend, CustomVideoBackend)
    assert backend.model == "minimax:4@1" and backend.name == "youreel:runware"
    assert backend.endpoint_guard is None   # never resumed


def test_the_calls_capabilities_override_the_definitions():
    backend = build_video_backend(parse_call(_video_call(), media="video"))
    caps = backend.video_capabilities
    # the definition declares last_frame true; the call turns it off
    assert caps.first_frame is True and caps.last_frame is False and caps.text_to_video is True
    no_text = build_video_backend(parse_call(_video_call(capabilities={"text_to_video": False}), media="video"))
    assert no_text.video_capabilities.text_to_video is False and no_text.video_capabilities.last_frame is True


def test_a_video_call_is_refused_where_an_image_is_expected_and_vice_versa():
    with pytest.raises(YoureelCallError, match="media"):
        parse_call(_video_call(), media="image")
    with pytest.raises(YoureelCallError, match="media"):
        parse_call(_call(), media="video")
    # an image endpoint inside a call that says video
    with pytest.raises(YoureelCallError, match="not an video endpoint"):
        parse_call(_video_call(endpoint=DEFINITION), media="video")


def test_allowed_durations():
    assert allowed_durations(parse_call(_video_call(params={"durations": [10, "5", 0, "x", 5.0]}), media="video")) == (5, 10)
    assert allowed_durations(parse_call(_video_call(params={}), media="video")) == ()


# ---- the call is the authority (owner 2026-11-30): the definition only shapes the request ----


def test_the_calls_reference_count_is_not_trimmed_to_the_definitions():
    # the definition says 4; Director's tables say 10
    backend = build_image_backend(parse_call(_call(capabilities={"text_to_image": True, "image_to_image": True,
                                                                 "max_reference_images": 10}), media="image"))
    assert backend.snapshot.reference_images.clamp_bound() == 10


def test_an_input_the_call_claims_is_open_even_when_the_definition_lacks_it(caplog):
    # video.json takes no reference pictures; the call says 3: the studio takes the call's word and logs the gap
    with caplog.at_level("WARNING", logger="lib.youreel_call"):
        backend = build_video_backend(parse_call(_video_call(capabilities={"first_frame": True, "last_frame": True,
                                                                           "max_reference_images": 3}), media="video"))
    assert backend.snapshot.reference_images.clamp_bound() == 3
    assert "reference pictures claimed" in caplog.text


def test_the_calls_durations_are_the_models():
    backend = build_video_backend(parse_call(_video_call(params={"durations": [10, 6]}), media="video"))
    assert tuple(backend.snapshot.effective["durations"]) == (6, 10)


def test_a_video_call_with_fixed_sizes_sends_one_of_them():
    # Wan 3.0 takes only its own sizes: the call's params.sizes reach the declarative engine
    backend = build_video_backend(parse_call(_video_call(params={"sizes": ["832x480", "480x832"]}), media="video"))
    assert backend._delegate.fixed_sizes == ((832, 480), (480, 832))
    assert build_video_backend(parse_call(_video_call(), media="video"))._delegate.fixed_sizes is None


def test_an_engine_call_failure_names_the_calls_provider():
    # an engine call's backend is not one of this engine's providers: its failures say "Runware/<model>", not
    # "Deleted provider/<model>"; usage records keep the plain "youreel" (the task's provider id)
    from lib.i18n.display_names import DisplayNames

    names = DisplayNames({}, {}, "Deleted provider")
    assert names.provider("youreel:runware") == "Runware"
    assert names.provider("youreel") == "Deleted provider"
    assert build_image_backend(parse_call(_call(provider="runware"), media="image")).name == "youreel:runware"
    assert build_image_backend(parse_call(_call(provider="bad name!"), media="image")).name == "youreel"
    assert build_image_backend(parse_call(_call(), media="image")).name == "youreel"
