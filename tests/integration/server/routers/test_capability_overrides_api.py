"""The capability override API surface has the same source as the presentation layer.

Covers three things: the config API reads and writes overrides (including stripping keys outside the allowlist,
4xx and whole-replacement semantics), the resolver returns effective capabilities, and the presentation layer and
execution layer come from the same synthesis function. The API side follows the in-memory SQLite + TestClient
pattern of test_custom_providers_api.py; the same-source side follows the real-repo loading pattern of
test_custom_provider_loader.py.
"""

from __future__ import annotations

from collections.abc import Generator
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lib.custom_provider import make_provider_id
from lib.custom_provider.capabilities import synthesize_video_capabilities, two_sided_video_capabilities
from lib.db.repositories.custom_provider_repo import CustomProviderRepository
from lib.video_runtime.assembly import assemble_video
from server.auth import CurrentUserInfo, get_current_user
from server.error_handlers import register_error_handlers
from tests.auth_deps import AUTH_DEPENDENCIES
from tests.fakes import use_project_manager, use_projects_session_factory

# The system judges last_frame=False, max_reference_images=1 -- the difference before and after override can be
# asserted
VIDEO_ENDPOINT = "openai-video"
VIDEO_MODEL = "relay-sora"

LAST_FRAME_ENDPOINT = "ark-seedance-2"
LAST_FRAME_MODEL = "doubao-seedance-1-0-pro-fast-251015"


@pytest.fixture
def capability_client(custom_providers_app) -> Generator[TestClient, None, None]:
    with TestClient(custom_providers_app) as c:
        yield c


def _post_provider(capability_client: TestClient, models: list[dict]):
    return capability_client.post(
        "/api/v1/custom-providers",
        json={
            "display_name": "Relay",
            "discovery_format": "openai",
            "base_url": "https://relay.test/v1",
            "api_key": "sk-relay",
            "models": models,
        },
    )


def _create_provider(capability_client: TestClient, models: list[dict]) -> int:
    resp = _post_provider(capability_client, models)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _seed_provider_with_raw_models(custom_providers_app_session_factory, models: list[dict]) -> int:
    """Write straight to the DB bypassing the API: simulates an override dict produced by hand-editing the DB that the UI
    cannot produce.
    """
    async with custom_providers_app_session_factory() as db_session:
        repo = CustomProviderRepository(db_session)
        provider = await repo.create_provider(
            display_name="Relay",
            discovery_format="openai",
            base_url="https://relay.test/v1",
            api_key="sk-relay",
            models=models,
        )
        await db_session.commit()
        return provider.id


def _video_model(**overrides) -> dict:
    model = {
        "model_id": VIDEO_MODEL,
        "display_name": "Sora 2",
        "endpoint": VIDEO_ENDPOINT,
        "is_default": True,
        "is_enabled": True,
    }
    model.update(overrides)
    return model


class TestModelListExposesCapabilities:
    """The models list gives both the system judgment and the user override; the settings page can show them with a
    trivial merge.
    """

    def test_video_model_reports_system_capabilities(self, capability_client: TestClient):
        pid = _create_provider(capability_client, [_video_model()])

        models = capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"]
        assert models[0]["system_capabilities"] == {
            "text_to_video": True,
            "first_frame": True,
            "last_frame": False,
            "max_reference_images": 1,
            "reference_audio_mode": "none",
            "max_reference_audio_count": 0,
            "max_reference_audio_total_seconds": None,
            "reference_audio_per_image": False,
            "max_prompt_chars": None,
            "first_frame_ratio_adaptive_only": False,
        }
        assert models[0]["capability_overrides"] is None

    def test_system_capabilities_matches_synthesis_source(self, capability_client: TestClient):
        """判定值不是 API 里另写一份，而是合成函数在覆盖之前的两侧求值结果（调用通道与模型条目）。"""
        pid = _create_provider(capability_client, [_video_model()])

        models = capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"]
        expected = two_sided_video_capabilities(endpoint=VIDEO_ENDPOINT, model_id=VIDEO_MODEL)
        assert models[0]["system_capabilities"] == {
            "text_to_video": expected.text_to_video,
            "first_frame": expected.first_frame,
            "last_frame": expected.last_frame,
            "max_reference_images": expected.max_reference_images,
            "reference_audio_mode": expected.reference_audio_mode.value,
            "max_reference_audio_count": expected.max_reference_audio_count,
            "max_reference_audio_total_seconds": expected.max_reference_audio_total_seconds,
            "reference_audio_per_image": expected.reference_audio_per_image,
            "max_prompt_chars": expected.max_prompt_chars,
            "first_frame_ratio_adaptive_only": expected.first_frame_ratio_adaptive_only,
        }

    def test_non_video_model_has_no_system_capabilities(self, capability_client: TestClient):
        pid = _create_provider(
            capability_client,
            [{"model_id": "dall-e-3", "display_name": "D3", "endpoint": "openai-images", "is_enabled": True}],
        )

        models = capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"]
        assert models[0]["system_capabilities"] is None

    def test_overrides_round_trip_through_create(self, capability_client: TestClient):
        pid = _create_provider(
            capability_client,
            [
                _video_model(
                    capability_overrides={"last_frame": True}, endpoint=LAST_FRAME_ENDPOINT, model_id=LAST_FRAME_MODEL
                )
            ],
        )

        models = capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"]
        assert models[0]["capability_overrides"] == {"last_frame": True}
        # The judged value is unaffected by overrides: the settings page must be able to show "judged False / effective
        # True" at once
        assert models[0]["system_capabilities"]["last_frame"] is False

    async def test_stale_incompatible_override_filtered_from_response(
        self, capability_client: TestClient, custom_providers_app_session_factory
    ):
        """Legacy rows / non-API writes may leave overrides that are no longer compatible (e.g. last_frame=True on
        openai-video, whose endpoint is not end_image_capable): the write side cannot stop data already in the DB, so it
        must be filtered before echoing, rather than letting the UI show "override in effect" while the execution layer
        silently ignores it -- echoing it as is would also make the next plain save rejected with 422 by write
        validation, blocking edits unrelated to that override.
        """
        pid = await _seed_provider_with_raw_models(
            custom_providers_app_session_factory,
            [
                {
                    "model_id": VIDEO_MODEL,
                    "display_name": "Sora 2",
                    "endpoint": VIDEO_ENDPOINT,
                    "is_enabled": True,
                    "is_default": True,
                    "capability_overrides": {"last_frame": True},
                }
            ],
        )

        models = capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"]
        assert models[0]["capability_overrides"] is None

    async def test_stale_incoherent_audio_override_filtered_from_response(
        self, capability_client: TestClient, custom_providers_app_session_factory
    ):
        """A legacy row with direct + limit 0: each dimension is valid on its own, so it passes per-key filtering, but the
        execution layer degrades it to none.

        Echoing it as is has two consequences, from the same source as the last_frame one: the UI shows "direct voice in
        effect" while generation actually carries no voice input; and the client sending it back with an audio-unrelated
        edit hits the same invariant on the write side, rejecting the whole save with 422.
        """
        pid = await _seed_provider_with_raw_models(
            custom_providers_app_session_factory,
            [
                {
                    "model_id": LAST_FRAME_MODEL,
                    "display_name": "Seedance",
                    "endpoint": LAST_FRAME_ENDPOINT,
                    "is_enabled": True,
                    "is_default": True,
                    "capability_overrides": {"last_frame": True, "reference_audio_mode": "direct"},
                }
            ],
        )

        models = capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"]
        # Both audio dimensions are stripped as a group; the audio-unrelated last_frame override is kept as is
        assert models[0]["capability_overrides"] == {"last_frame": True}

    async def test_corrupted_non_dict_override_does_not_500_response(
        self, capability_client: TestClient, custom_providers_app_session_factory
    ):
        """Legacy rows / hand-written SQL may leave a non-dict value (string, list, etc.) in the JSON column: the execution
        layer's synthesize_video_capabilities ignores it by design, and the response boundary must be equally tolerant --
        it must not stuff the raw value into a ModelResponse that only accepts dict | None, triggering a Pydantic
        validation error and a 500 for the whole list/detail request -- then the user could not even reach the settings
        page to clean up the bad value.
        """
        pid = await _seed_provider_with_raw_models(
            custom_providers_app_session_factory,
            [
                {
                    "model_id": VIDEO_MODEL,
                    "display_name": "Sora 2",
                    "endpoint": VIDEO_ENDPOINT,
                    "is_enabled": True,
                    "is_default": True,
                    "capability_overrides": "last_frame",
                }
            ],
        )

        resp = capability_client.get(f"/api/v1/custom-providers/{pid}")
        assert resp.status_code == 200
        assert resp.json()["models"][0]["capability_overrides"] is None

    async def test_retired_endpoint_override_does_not_500_response(
        self, capability_client: TestClient, custom_providers_app_session_factory
    ):
        """When an endpoint has been retired from the registry (removed on upgrade), get_endpoint_spec raises ValueError;
        when filtering last_frame overrides the response boundary must tolerate that lookup failure, not let legacy dirty
        config blow up list/detail requests into 500 too.
        """
        pid = await _seed_provider_with_raw_models(
            custom_providers_app_session_factory,
            [
                {
                    "model_id": "retired-model",
                    "display_name": "Retired",
                    "endpoint": "no-such-retired-endpoint",
                    "is_enabled": True,
                    "is_default": True,
                    "capability_overrides": {"last_frame": True},
                }
            ],
        )

        resp = capability_client.get(f"/api/v1/custom-providers/{pid}")
        assert resp.status_code == 200
        assert resp.json()["models"][0]["capability_overrides"] is None

    async def test_unallowlisted_key_dropped_from_response(
        self, capability_client: TestClient, custom_providers_app_session_factory
    ):
        """Keys outside the allowlist left in the DB (e.g. reference_audio_per_image, semantically valid but not open to user
        override) should not be echoed as is: otherwise the UI shows "override in effect" while the write side strips the
        key on save -- the key sets of GET and PUT must match; callers should not need the hidden knowledge that "the echo
        may contain dirty keys but they get stripped on write-back".
        """
        pid = await _seed_provider_with_raw_models(
            custom_providers_app_session_factory,
            [
                {
                    "model_id": VIDEO_MODEL,
                    "display_name": "Sora 2",
                    "endpoint": VIDEO_ENDPOINT,
                    "is_enabled": True,
                    "is_default": True,
                    "capability_overrides": {"reference_audio_per_image": True},
                }
            ],
        )

        models = capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"]
        assert models[0]["capability_overrides"] is None

    async def test_allowlisted_key_kept_when_mixed_with_unallowlisted(
        self, capability_client: TestClient, custom_providers_app_session_factory
    ):
        """A legacy row mixing allowlisted and non-allowlisted keys: the allowlisted key (last_frame) is echoed unchanged,
        the non-allowlisted key (reference_audio_per_image) is stripped; the echoed set matches the persisted write set.
        """
        pid = await _seed_provider_with_raw_models(
            custom_providers_app_session_factory,
            [
                {
                    "model_id": LAST_FRAME_MODEL,
                    "display_name": "Seedance",
                    "endpoint": LAST_FRAME_ENDPOINT,
                    "is_enabled": True,
                    "is_default": True,
                    "capability_overrides": {"last_frame": True, "reference_audio_per_image": True},
                }
            ],
        )

        models = capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"]
        assert models[0]["capability_overrides"] == {"last_frame": True}


class TestSaveDropsUnlistedOverrides:
    """Keys outside the allowlist are silently stripped on save -- that is their only way out.

    Such keys can only come from hand-editing the DB: the UI neither shows them nor offers a way to delete them; if the
    write side errored on them, the user would be stuck at a 422 they cannot deal with, unable even to save a display
    name change.
    """

    def test_unknown_key_stripped_on_create(self, capability_client: TestClient):
        pid = _create_provider(capability_client, [_video_model(capability_overrides={"no_such_capability": True})])

        models = capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"]
        assert models[0]["capability_overrides"] is None

    def test_known_but_unallowlisted_key_stripped_on_create(self, capability_client: TestClient):
        """reference_audio_per_image is a valid VideoCapabilities field, but it is a request-construction shape, not open to
        override.
        """
        pid = _create_provider(
            capability_client, [_video_model(capability_overrides={"reference_audio_per_image": True})]
        )

        models = capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"]
        assert models[0]["capability_overrides"] is None

    async def test_legacy_key_stripped_while_editing_last_frame(
        self, capability_client: TestClient, custom_providers_app_session_factory
    ):
        """A row with a legacy key saves successfully after changing last_frame (no 422); the persisted override dict keeps
        only allowlisted keys.
        """
        pid = await _seed_provider_with_raw_models(
            custom_providers_app_session_factory,
            [
                {
                    "model_id": LAST_FRAME_MODEL,
                    "display_name": "Seedance",
                    "endpoint": LAST_FRAME_ENDPOINT,
                    "is_enabled": True,
                    "is_default": True,
                    "capability_overrides": {"reference_audio_per_image": True},
                }
            ],
        )

        resp = capability_client.put(
            f"/api/v1/custom-providers/{pid}",
            json={
                "display_name": "Relay",
                "base_url": "https://relay.test/v1",
                "models": [
                    _video_model(
                        endpoint=LAST_FRAME_ENDPOINT,
                        model_id=LAST_FRAME_MODEL,
                        # The form sends back the legacy key echoed by GET unchanged, while switching last_frame to "force on"
                        capability_overrides={"reference_audio_per_image": True, "last_frame": True},
                    )
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["models"][0]["capability_overrides"] == {"last_frame": True}

        models = capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"]
        assert models[0]["capability_overrides"] == {"last_frame": True}

    async def test_legacy_key_stripped_on_full_update(
        self, capability_client: TestClient, custom_providers_app_session_factory
    ):
        """Same as above, changing only display_name without touching overrides: historic dirty values should neither block
        the save nor be written back as is.
        """
        pid = await _seed_provider_with_raw_models(
            custom_providers_app_session_factory,
            [
                {
                    "model_id": VIDEO_MODEL,
                    "display_name": "Sora 2",
                    "endpoint": VIDEO_ENDPOINT,
                    "is_enabled": True,
                    "is_default": True,
                    "capability_overrides": {"reference_audio_per_image": True},
                }
            ],
        )

        resp = capability_client.put(
            f"/api/v1/custom-providers/{pid}",
            json={
                "display_name": "Relay Renamed",
                "base_url": "https://relay.test/v1",
                "models": [_video_model(capability_overrides={"reference_audio_per_image": True})],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["display_name"] == "Relay Renamed"
        assert resp.json()["models"][0]["capability_overrides"] is None

    def test_patch_endpoint_absent_from_openapi(self, custom_providers_app):
        """The single-model override PATCH endpoint is removed: locating by (provider_id, model_id, endpoint) cannot reach new
        providers / newly added model rows / rows whose model_id changed; override edits all go through the form's
        whole-table save.
        """
        paths = custom_providers_app.openapi()["paths"]
        assert not [path for path in paths if "capability-overrides" in path]


class TestSaveValidatesOpenOverrides:
    """Allowlisted keys are still strictly validated by endpoint and value type; the user can deal with the errors in
    the UI.
    """

    @pytest.mark.parametrize("bad_value", ["true", 1, 0, None, [], {}])
    def test_wrong_value_type_rejected_on_create(self, capability_client: TestClient, bad_value):
        resp = _post_provider(capability_client, [_video_model(capability_overrides={"last_frame": bad_value})])
        assert resp.status_code == 422

    def test_last_frame_rejected_on_endpoint_without_end_image_support(self, capability_client: TestClient):
        """openai-video's delegate does not pass end_image down: turning the override on only makes the UI claim support
        while the execution layer still silently drops the frame.
        """
        resp = _post_provider(capability_client, [_video_model(capability_overrides={"last_frame": True})])
        assert resp.status_code == 422
        assert "last_frame" in resp.json()["detail"]

    def test_reference_audio_direct_rejected_on_endpoint_without_audio_support(self, capability_client: TestClient):
        """openai-video's delegate does not pass reference_audio_files down: turning the override on only makes the UI claim
        voice input support while the execution layer still generates video with a random voice.
        """
        resp = _post_provider(
            capability_client, [_video_model(capability_overrides={"reference_audio_mode": "direct"})]
        )
        assert resp.status_code == 422
        assert "reference_audio_mode" in resp.json()["detail"]

    def test_unimplemented_reference_audio_dimension_is_locked(self, capability_client: TestClient):
        resp = _post_provider(capability_client, [_video_model(capability_overrides={"reference_audio_mode": "none"})])
        assert resp.status_code == 422

    def test_reference_audio_direct_accepted_on_audio_capable_endpoint(self, capability_client: TestClient):
        resp = _post_provider(
            capability_client,
            [
                _video_model(
                    endpoint=LAST_FRAME_ENDPOINT,
                    model_id=LAST_FRAME_MODEL,
                    capability_overrides={"reference_audio_mode": "direct", "max_reference_audio_count": 2},
                )
            ],
        )
        assert resp.status_code == 201

    def test_reference_audio_direct_accepted_on_vidu_q4(self, capability_client: TestClient):
        """Vidu Q4 参考生视频把参考音频写进 sounds：保存直接参考音频覆盖应当成功。"""
        resp = _post_provider(
            capability_client,
            [
                _video_model(
                    endpoint="vidu-video-q4",
                    model_id="viduq4-preview",
                    capability_overrides={"reference_audio_mode": "direct", "max_reference_audio_count": 3},
                )
            ],
        )
        assert resp.status_code == 201

    def test_reference_audio_direct_rejected_on_vidu_endpoint_without_sounds(self, capability_client: TestClient):
        """同族的 Vidu Q3 Turbo 不收参考音频：开放只给真正下发 sounds 的端点，不按供应商族整体开放。"""
        resp = _post_provider(
            capability_client,
            [
                _video_model(
                    endpoint="vidu-video-q3-turbo",
                    model_id="viduq3-turbo",
                    capability_overrides={"reference_audio_mode": "direct", "max_reference_audio_count": 3},
                )
            ],
        )
        assert resp.status_code == 422
        assert "reference_audio_mode" in resp.json()["detail"]

    def test_direct_without_positive_count_rejected(self, capability_client: TestClient):
        """Post-merge invariant: a combination claiming voice input support but limited to 0 segments is rejected on the
        write side.

        If let through, execution could only silently degrade, and the user would get an impossible-to-follow hint like
        "supports at most 0 segments". The endpoint's system-judged limit is 0, so overriding only the mode produces that
        combination.
        """
        resp = _post_provider(
            capability_client,
            [
                _video_model(
                    endpoint=LAST_FRAME_ENDPOINT,
                    model_id=LAST_FRAME_MODEL,
                    capability_overrides={"reference_audio_mode": "direct"},
                )
            ],
        )
        assert resp.status_code == 422
        assert "max_reference_audio_count" in resp.json()["detail"]

    @pytest.mark.parametrize("bad_value", ["DIRECT", "native", True, 1, None])
    def test_invalid_reference_audio_mode_rejected(self, capability_client: TestClient, bad_value):
        """Enum values are judged the same on both sides: what the write side rejects and what the synthesis layer ignores
        must be the same set, otherwise "the UI allows it, execution goes back on it".
        """
        resp = _post_provider(
            capability_client,
            [
                _video_model(
                    endpoint=LAST_FRAME_ENDPOINT,
                    model_id=LAST_FRAME_MODEL,
                    capability_overrides={"reference_audio_mode": bad_value},
                )
            ],
        )
        assert resp.status_code == 422

    @pytest.mark.parametrize("bad_value", [[], {}, {"mode": "always_on"}, 1, None])
    def test_unhashable_or_non_string_legacy_audio_mode_rejected(self, capability_client: TestClient, bad_value):
        """旧音轨键收到列表/对象等非字符串值时返回结构化 422，不在集合成员检查中抛 TypeError 导致 500。"""
        resp = _post_provider(
            capability_client,
            [
                _video_model(
                    endpoint=LAST_FRAME_ENDPOINT,
                    model_id=LAST_FRAME_MODEL,
                    capability_overrides={"audio_track": bad_value},
                )
            ],
        )
        assert resp.status_code == 422
        assert "has_audio_track" in resp.json()["detail"]

    def test_non_video_endpoint_rejected(self, capability_client: TestClient):
        resp = _post_provider(
            capability_client,
            [
                {
                    "model_id": "dall-e-3",
                    "display_name": "D3",
                    "endpoint": "openai-images",
                    "is_enabled": True,
                    "capability_overrides": {"last_frame": True},
                }
            ],
        )
        assert resp.status_code == 422

    def test_rejected_save_leaves_stored_overrides_intact(self, capability_client: TestClient):
        pid = _create_provider(
            capability_client,
            [
                _video_model(
                    capability_overrides={"last_frame": True},
                    endpoint=LAST_FRAME_ENDPOINT,
                    model_id=LAST_FRAME_MODEL,
                )
            ],
        )

        resp = capability_client.put(
            f"/api/v1/custom-providers/{pid}",
            json={
                "display_name": "Relay",
                "base_url": "https://relay.test/v1",
                "models": [
                    _video_model(
                        endpoint=LAST_FRAME_ENDPOINT,
                        model_id=LAST_FRAME_MODEL,
                        capability_overrides={"last_frame": "yes"},
                    )
                ],
            },
        )
        assert resp.status_code == 422

        models = capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"]
        assert models[0]["capability_overrides"] == {"last_frame": True}


class TestModelFactOverrides:
    """Model fact dimensions (docs/adr/0104): opened by endpoint media type, values replace whole dimensions, echo and
    write key sets match.
    """

    def test_dimensions_of_each_media_type_round_trip(self, capability_client: TestClient):
        video = {
            "durations": [5, 10],
            "resolutions": ["720p", "1080p"],
            "duration_constraints": {"by_resolution": {"1080p": [5]}},
            "max_reference_images": 1,
            "has_audio_track": False,
        }
        text = {
            "image_input": False,
            "structured_output": True,
            "max_output_tokens": 4096,
            "reasoning_efforts": ["off", "low", "high"],
        }
        image = {"text_to_image": False}
        pid = _create_provider(
            capability_client,
            [
                _video_model(capability_overrides=video),
                {
                    "model_id": "relay-llm",
                    "display_name": "LLM",
                    "endpoint": "openai-chat",
                    "is_enabled": True,
                    "capability_overrides": text,
                },
                {
                    "model_id": "relay-image",
                    "display_name": "Image",
                    "endpoint": "openai-images",
                    "is_enabled": True,
                    "capability_overrides": image,
                },
            ],
        )

        models = {m["model_id"]: m for m in capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"]}
        assert models[VIDEO_MODEL]["capability_overrides"] == video
        assert models["relay-llm"]["capability_overrides"] == text
        assert models["relay-image"]["capability_overrides"] == image

    @pytest.mark.parametrize(
        ("model", "capability"),
        [
            ({"endpoint": "openai-chat", "capability_overrides": {"last_frame": False}}, "last_frame"),
            ({"endpoint": "openai-chat", "capability_overrides": {"durations": [5]}}, "durations"),
            ({"endpoint": "openai-images", "capability_overrides": {"image_input": True}}, "image_input"),
            ({"endpoint": "openai-video", "capability_overrides": {"text_to_image": True}}, "text_to_image"),
        ],
    )
    def test_dimension_of_another_media_type_rejected(self, capability_client: TestClient, model, capability):
        resp = _post_provider(capability_client, [{"model_id": "m", "display_name": "M", "is_enabled": True, **model}])
        assert resp.status_code == 422
        assert capability in resp.json()["detail"]

    @pytest.mark.parametrize(
        "overrides",
        [
            {"durations": []},
            {"durations": [0, 5]},
            {"resolutions": "720p"},
            {"duration_constraints": {"by_resolution": {"1080p": []}}},
        ],
    )
    def test_malformed_video_fact_rejected(self, capability_client: TestClient, overrides):
        resp = _post_provider(capability_client, [_video_model(capability_overrides=overrides)])
        assert resp.status_code == 422

    def test_image_capability_the_endpoint_does_not_implement_rejected(self, capability_client: TestClient):
        """openai-images-generations only implements text-to-image: an image-to-image override set to on cannot open it; the
        write side rejects it.
        """
        model = {"model_id": "m", "display_name": "M", "endpoint": "openai-images-generations", "is_enabled": True}
        resp = _post_provider(capability_client, [{**model, "capability_overrides": {"image_to_image": True}}])
        assert resp.status_code == 422
        assert "image_to_image" in resp.json()["detail"]

        # Turning off a dimension the channel implements needs no backing
        resp = _post_provider(capability_client, [{**model, "capability_overrides": {"text_to_image": False}}])
        assert resp.status_code == 201

    def test_text_reasoning_efforts_respects_endpoint_protocol_boundary(self, capability_client: TestClient):
        """文本推理强度覆盖须落在端点协议硬边界内，支持显式空集，且跨端点切换时自动丢弃原端点的不兼容遗留覆盖。"""
        base_model = {
            "model_id": "gemini-custom",
            "display_name": "G",
            "endpoint": "gemini-generate",
            "is_enabled": True,
        }
        rejected = _post_provider(
            capability_client, [{**base_model, "capability_overrides": {"reasoning_efforts": ["xhigh", "low"]}}]
        )
        assert rejected.status_code == 422
        assert "reasoning_efforts" in rejected.json()["detail"]

        pid = _create_provider(
            capability_client,
            [
                {
                    "model_id": "switchable-llm",
                    "display_name": "LLM",
                    "endpoint": "openai-chat",
                    "is_enabled": True,
                    "capability_overrides": {"reasoning_efforts": ["off", "max"], "image_input": False},
                },
                {**base_model, "capability_overrides": {"reasoning_efforts": []}},
            ],
        )
        models = {m["model_id"]: m for m in capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"]}
        assert models["gemini-custom"]["capability_overrides"] == {"reasoning_efforts": []}
        assert models["switchable-llm"]["capability_overrides"] == {
            "reasoning_efforts": ["off", "max"],
            "image_input": False,
        }

        switched = capability_client.put(
            f"/api/v1/custom-providers/{pid}",
            json={
                "display_name": "Relay",
                "base_url": "https://relay.test/v1",
                "models": [
                    {
                        "model_id": "switchable-llm",
                        "display_name": "LLM",
                        "endpoint": "gemini-generate",
                        "is_enabled": True,
                        "capability_overrides": {"reasoning_efforts": ["off", "max"], "image_input": False},
                    }
                ],
            },
        )
        assert switched.status_code == 200
        assert switched.json()["models"][0]["capability_overrides"] == {"image_input": False}


class TestFullUpdateOverrideSemantics:
    """Saving the models list is whole replacement: overrides must be sent back with the list, or they are cleared."""

    def test_invalid_override_rejected_on_full_update(self, capability_client: TestClient):
        pid = _create_provider(capability_client, [_video_model()])

        resp = capability_client.put(
            f"/api/v1/custom-providers/{pid}",
            json={
                "display_name": "Relay",
                "base_url": "https://relay.test/v1",
                "models": [_video_model(capability_overrides={"last_frame": "yes"})],
            },
        )
        assert resp.status_code == 422

    def test_override_written_and_read_back_through_full_update(self, capability_client: TestClient):
        """The settings page form's override edits go through this whole-table PUT: after changing "follow judgment" to
        "force on" and saving, reloading the page (GET) must read back the same override, otherwise the user's choice was
        saved for nothing.
        """
        pid = _create_provider(
            capability_client,
            [_video_model(endpoint=LAST_FRAME_ENDPOINT, model_id=LAST_FRAME_MODEL)],
        )

        resp = capability_client.put(
            f"/api/v1/custom-providers/{pid}",
            json={
                "display_name": "Relay",
                "base_url": "https://relay.test/v1",
                "models": [
                    _video_model(
                        capability_overrides={"last_frame": True},
                        endpoint=LAST_FRAME_ENDPOINT,
                        model_id=LAST_FRAME_MODEL,
                    )
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["models"][0]["capability_overrides"] == {"last_frame": True}

        reloaded = capability_client.get(f"/api/v1/custom-providers/{pid}")
        assert reloaded.status_code == 200
        assert reloaded.json()["models"][0]["capability_overrides"] == {"last_frame": True}

    def test_override_cleared_to_null_through_full_update(self, capability_client: TestClient):
        """When a control returns to "follow judgment" the frontend removes the key from the sparse dict, and an empty dict
        collapses back to null. This PUT must really clear the persisted override so the effective value follows the system
        judgment again.
        """
        pid = _create_provider(
            capability_client,
            [
                _video_model(
                    capability_overrides={"last_frame": True},
                    endpoint=LAST_FRAME_ENDPOINT,
                    model_id=LAST_FRAME_MODEL,
                )
            ],
        )

        resp = capability_client.put(
            f"/api/v1/custom-providers/{pid}",
            json={
                "display_name": "Relay",
                "base_url": "https://relay.test/v1",
                "models": [
                    _video_model(
                        capability_overrides=None,
                        endpoint=LAST_FRAME_ENDPOINT,
                        model_id=LAST_FRAME_MODEL,
                    )
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["models"][0]["capability_overrides"] is None

        reloaded = capability_client.get(f"/api/v1/custom-providers/{pid}")
        assert reloaded.json()["models"][0]["capability_overrides"] is None

    async def test_endpoint_change_drops_incompatible_carried_override(
        self, capability_client: TestClient, custom_providers_app_session_factory
    ):
        pid = await _seed_provider_with_raw_models(
            custom_providers_app_session_factory,
            [
                {
                    "model_id": LAST_FRAME_MODEL,
                    "display_name": "Seedance",
                    "endpoint": LAST_FRAME_ENDPOINT,
                    "is_enabled": True,
                    "is_default": True,
                    "capability_overrides": {"last_frame": True},
                }
            ],
        )

        resp = capability_client.put(
            f"/api/v1/custom-providers/{pid}",
            json={
                "display_name": "Relay",
                "base_url": "https://relay.test/v1",
                "models": [
                    _video_model(
                        model_id=LAST_FRAME_MODEL,
                        # The endpoint is quietly switched to openai-video (not end_image_capable); the override dict is left unchanged
                        endpoint=VIDEO_ENDPOINT,
                        capability_overrides={"last_frame": True},
                    )
                ],
            },
        )
        assert resp.status_code == 200
        assert resp.json()["models"][0]["capability_overrides"] is None


class TestResolverReturnsEffectiveCapabilities:
    """The resolver behind /video-capabilities must return effective capabilities from the same source as the execution
    layer.
    """

    @staticmethod
    async def _seed(
        db_session: AsyncSession,
        *,
        overrides: object | None,
        endpoint: str = VIDEO_ENDPOINT,
        model_id: str = VIDEO_MODEL,
    ) -> str:
        repo = CustomProviderRepository(db_session)
        provider = await repo.create_provider(
            display_name="Relay",
            discovery_format="openai",
            base_url="https://relay.test/v1",
            api_key="sk-relay",
            models=[
                {
                    "model_id": model_id,
                    "display_name": "Sora 2",
                    "endpoint": endpoint,
                    "is_enabled": True,
                    "is_default": True,
                    "capability_overrides": overrides,
                }
            ],
        )
        await db_session.commit()
        return make_provider_id(provider.id)

    @staticmethod
    async def _resolve(db_session: AsyncSession, provider_id: str, model_id: str = VIDEO_MODEL) -> dict:
        from lib.config.resolver import ConfigResolver
        from lib.video_runtime.resolution import VideoRuntime

        factory = async_sessionmaker(bind=db_session.bind, class_=AsyncSession, expire_on_commit=False)
        resolver = ConfigResolver(factory, _bound_session=db_session)
        target = await VideoRuntime(resolver).default({"video_backend": f"{provider_id}/{model_id}"})
        eff = target.snapshot.effective
        return {
            "first_frame": eff["first_frame"],
            "last_frame": eff["last_frame"],
            "max_reference_images": eff["max_reference_images"],
        }

    async def test_custom_model_without_overrides_follows_system(self, db_session: AsyncSession):
        pid = await self._seed(db_session, overrides=None)

        caps = await self._resolve(db_session, pid)
        system = two_sided_video_capabilities(endpoint=VIDEO_ENDPOINT, model_id=VIDEO_MODEL)
        assert caps["last_frame"] is system.last_frame
        assert caps["first_frame"] is system.first_frame
        assert caps["max_reference_images"] == system.max_reference_images

    async def test_override_changes_resolver_output(self, db_session: AsyncSession):
        """AC: after writing an override for a custom model, this endpoint's return value changes accordingly."""
        pid = await self._seed(
            db_session, overrides={"last_frame": True}, endpoint=LAST_FRAME_ENDPOINT, model_id=LAST_FRAME_MODEL
        )

        caps = await self._resolve(db_session, pid, model_id=LAST_FRAME_MODEL)
        assert two_sided_video_capabilities(endpoint=LAST_FRAME_ENDPOINT, model_id=LAST_FRAME_MODEL).last_frame is False
        assert caps["last_frame"] is True

    async def test_override_ignored_when_endpoint_lacks_end_image_support(self, db_session: AsyncSession):
        """openai-video's delegate does not pass end_image down: even if a legacy row / non-API write set last_frame to True,
        the resolver must fall back to the system judgment rather than treat the broken state "synthesis layer claims
        support, execution layer silently drops the frame" as effective.
        """
        pid = await self._seed(db_session, overrides={"last_frame": True})

        caps = await self._resolve(db_session, pid)
        assert caps["last_frame"] is False

    @patch.dict("lib.custom_provider.endpoints.SEEDANCE_BACKENDS", {"ark-seedance-2": MagicMock()})
    async def test_resolver_matches_execution_layer(self, db_session: AsyncSession):
        """The presentation layer and execution layer come from the same synthesis function: compare the resolver and the
        loaded backend field by field.
        """
        pid = await self._seed(
            db_session, overrides={"last_frame": True}, endpoint=LAST_FRAME_ENDPOINT, model_id=LAST_FRAME_MODEL
        )

        caps = await self._resolve(db_session, pid, model_id=LAST_FRAME_MODEL)
        db_session.expunge_all()
        from lib.config.resolver import ConfigResolver
        from lib.video_runtime.resolution import VideoRuntime

        factory = async_sessionmaker(bind=db_session.bind, expire_on_commit=False)
        target = await VideoRuntime(ConfigResolver(factory)).default({"video_backend": f"{pid}/{LAST_FRAME_MODEL}"})
        backend = await assemble_video(target.spec)

        executed = backend.video_capabilities
        assert caps["first_frame"] is executed.first_frame
        assert caps["last_frame"] is executed.last_frame
        assert caps["max_reference_images"] == executed.max_reference_images
        # The same-source criterion: both sides equal the synthesis function's return value for the same input
        expected = synthesize_video_capabilities(
            endpoint=LAST_FRAME_ENDPOINT, model_id=LAST_FRAME_MODEL, overrides={"last_frame": True}
        )
        assert executed == expected

    async def test_disabled_model_falls_back_to_default_model(self, db_session: AsyncSession):
        """When the requested model is disabled, apply the same fallback rule as the execution layer: use the provider's
        default enabled video model instead of erroring -- otherwise /video-capabilities would return 4xx while the actual
        generation request silently succeeds with the default model, and the presentation and execution layers drift.
        """
        repo = CustomProviderRepository(db_session)
        provider = await repo.create_provider(
            display_name="Relay",
            discovery_format="openai",
            base_url="https://relay.test/v1",
            api_key="sk-relay",
            models=[
                {
                    "model_id": "disabled-model",
                    "display_name": "Disabled",
                    "endpoint": VIDEO_ENDPOINT,
                    "is_enabled": False,
                    "is_default": False,
                    "capability_overrides": None,
                },
                {
                    "model_id": VIDEO_MODEL,
                    "display_name": "Sora 2",
                    "endpoint": VIDEO_ENDPOINT,
                    "is_enabled": True,
                    "is_default": True,
                    "capability_overrides": None,
                },
            ],
        )
        await db_session.commit()
        pid = make_provider_id(provider.id)

        caps = await self._resolve(db_session, pid, model_id="disabled-model")
        system = two_sided_video_capabilities(endpoint=VIDEO_ENDPOINT, model_id=VIDEO_MODEL)
        assert caps["last_frame"] is system.last_frame
        assert caps["first_frame"] is system.first_frame

    async def test_media_type_mismatch_falls_back_to_default_model(self, db_session: AsyncSession):
        """When the requested model is still enabled but its endpoint is not of video type, fall back to the provider's
        default enabled video model just like the execution layer, so the presentation and execution layers do not drift.
        """
        repo = CustomProviderRepository(db_session)
        provider = await repo.create_provider(
            display_name="Relay",
            discovery_format="openai",
            base_url="https://relay.test/v1",
            api_key="sk-relay",
            models=[
                {
                    "model_id": "repurposed-model",
                    "display_name": "Repurposed",
                    "endpoint": "openai-images",
                    "is_enabled": True,
                    "is_default": False,
                    "capability_overrides": None,
                },
                {
                    "model_id": VIDEO_MODEL,
                    "display_name": "Sora 2",
                    "endpoint": VIDEO_ENDPOINT,
                    "is_enabled": True,
                    "is_default": True,
                    "capability_overrides": None,
                },
            ],
        )
        await db_session.commit()
        pid = make_provider_id(provider.id)

        caps = await self._resolve(db_session, pid, model_id="repurposed-model")
        system = two_sided_video_capabilities(endpoint=VIDEO_ENDPOINT, model_id=VIDEO_MODEL)
        assert caps["last_frame"] is system.last_frame
        assert caps["first_frame"] is system.first_frame

    async def test_builtin_boolean_caps_come_from_backend(self, db_session: AsyncSession):
        """Boolean bits of built-in branches come from backend pure functions; the registry keeps no second copy."""
        from lib.backends.backend_assembly.specs import builtin_video_capabilities_for_model

        caps = await self._resolve(db_session, "grok", "grok-imagine-video")
        backend_caps = builtin_video_capabilities_for_model("grok", "grok-imagine-video")
        assert caps["first_frame"] is backend_caps.first_frame
        assert caps["last_frame"] is backend_caps.last_frame


class TestBuiltinBackendsDeclareCapabilityFunction:
    """Every built-in provider that can host video models must have its boolean capability bits answerable by a pure
    function.
    """

    def test_every_builtin_video_provider_resolvable(self):
        from arcreel_market_core.video_backend_contract import VideoCapabilities
        from lib.backends.backend_assembly.specs import builtin_video_capabilities_for_model
        from lib.catalog import query as catalog
        from lib.config.registry import PROVIDER_REGISTRY

        for provider_id in PROVIDER_REGISTRY:
            video_models = [mid for mid, mi in catalog.list_models(provider_id).items() if mi.media_type == "video"]
            if not video_models:
                continue
            for model_id in video_models:
                caps = builtin_video_capabilities_for_model(provider_id, model_id)
                assert isinstance(caps, VideoCapabilities), f"{provider_id}/{model_id}"

    def test_unknown_backend_name_fails_loud(self):
        from lib.backends.video_backends.registry import video_capabilities_for_model

        with pytest.raises(ValueError, match="Unknown video backend"):
            video_capabilities_for_model("no-such-backend", "m")


class TestVideoCapabilitiesEndpoint:
    """Response shape and override linkage of GET /projects/{name}/video-capabilities.

    The other same-source tests hit private resolver methods; this covers the HTTP layer: both boolean bits really
    appear in the response, and after writing an override the endpoint's return value changes (not just the resolver
    internals).
    """

    @staticmethod
    def _client(
        monkeypatch, custom_providers_app_session_factory, provider_id: str, model_id: str = VIDEO_MODEL
    ) -> TestClient:

        from server.routers import projects as projects_mod

        class _FakePM:
            def load_project(self, name: str) -> dict:
                return {"name": name, "video_backend": f"{provider_id}/{model_id}"}

        use_projects_session_factory(monkeypatch, custom_providers_app_session_factory)
        use_project_manager(monkeypatch, _FakePM())

        app = FastAPI()
        app.dependency_overrides[get_current_user] = lambda: CurrentUserInfo(id="t", sub="t", role="admin")
        app.include_router(projects_mod.router, prefix="/api/v1", dependencies=AUTH_DEPENDENCIES)
        register_error_handlers(app)
        return TestClient(app)

    async def test_endpoint_returns_effective_boolean_caps(self, custom_providers_app_session_factory, monkeypatch):
        async with custom_providers_app_session_factory() as db_session:
            pid = await TestResolverReturnsEffectiveCapabilities._seed(db_session, overrides=None)

        with self._client(monkeypatch, custom_providers_app_session_factory, pid) as capability_client:
            body = capability_client.get("/api/v1/projects/demo/video-capabilities").json()

        system = two_sided_video_capabilities(endpoint=VIDEO_ENDPOINT, model_id=VIDEO_MODEL)
        assert body["first_frame"] is system.first_frame
        assert body["last_frame"] is system.last_frame is False

    async def test_endpoint_follows_written_override(self, custom_providers_app_session_factory, monkeypatch):
        """AC: after writing an override for a custom model, this endpoint's return value changes accordingly."""
        async with custom_providers_app_session_factory() as db_session:
            pid = await TestResolverReturnsEffectiveCapabilities._seed(
                db_session, overrides={"last_frame": True}, endpoint=LAST_FRAME_ENDPOINT, model_id=LAST_FRAME_MODEL
            )

        with self._client(
            monkeypatch, custom_providers_app_session_factory, pid, model_id=LAST_FRAME_MODEL
        ) as capability_client:
            body = capability_client.get("/api/v1/projects/demo/video-capabilities").json()

        assert two_sided_video_capabilities(endpoint=LAST_FRAME_ENDPOINT, model_id=LAST_FRAME_MODEL).last_frame is False
        assert body["last_frame"] is True


def test_image_reference_limit_override_roundtrip(capability_client: TestClient):
    model = {
        "model_id": "grok-imagine-image",
        "display_name": "Image",
        "endpoint": "openai-images",
        "is_enabled": True,
        "capability_overrides": {"image_to_image": True, "max_reference_images": 8},
    }
    pid = _create_provider(capability_client, [model])
    url = f"/api/v1/custom-providers/{pid}"
    saved = capability_client.get(url).json()["models"][0]
    assert saved["capability_overrides"] == model["capability_overrides"]


@pytest.mark.parametrize(
    ("endpoint", "overrides", "expected"),
    [
        ("dashscope-video", None, "always_on"),
        ("minimax-hailuo-v1", None, "always_off"),
        ("newapi-video", None, "controllable"),
        ("newapi-video", {"audio_track": "always_off"}, "always_off"),
    ],
)
def test_custom_model_catalog_exposes_effective_audio_for_settings(capability_client, endpoint, overrides, expected):
    pid = _create_provider(capability_client, [_video_model(endpoint=endpoint, capability_overrides=overrides)])
    model = capability_client.get(f"/api/v1/custom-providers/{pid}").json()["models"][0]
    assert model["audio_track"] == expected
    assert model["reference_route_audio_track"] == expected
    assert model["voice_consistency"] == ("none" if expected == "always_off" else "soft")


async def test_legacy_silent_model_survives_full_replacement(capability_client, custom_providers_app_session_factory):
    pid = await _seed_provider_with_raw_models(
        custom_providers_app_session_factory,
        [_video_model(endpoint="newapi-video", capability_overrides={"audio_track": "always_off"})],
    )
    url = f"/api/v1/custom-providers/{pid}"
    model = capability_client.get(url).json()["models"][0]
    assert model["capability_overrides"] == {"has_audio_track": False}
    model["capability_overrides"]["max_prompt_chars"] = 500
    saved = capability_client.put(
        url, json={"models": [model], "display_name": "Relay", "base_url": "https://relay.test/v1"}
    )
    assert saved.status_code == 200, saved.text
    reopened = capability_client.get(url).json()["models"][0]
    assert reopened["capability_overrides"] == {"has_audio_track": False, "max_prompt_chars": 500}
    async with custom_providers_app_session_factory() as session:
        (row,) = await CustomProviderRepository(session).list_models(pid)
        assert row.capability_overrides == reopened["capability_overrides"]
        caps = synthesize_video_capabilities(
            endpoint=row.endpoint, model_id=row.model_id, overrides=row.capability_overrides
        )
        assert caps.audio_track_for_route("i2v").value == caps.audio_track_for_route("r2v").value == "always_off"


@pytest.mark.parametrize(
    ("endpoint", "overrides"),
    [
        ("dashscope-video", {"audio_track": "controllable"}),
        ("dashscope-video", {"audio_track": "always_off", "has_audio_track": True}),
        ("kling-video-audio", {"reference_route_has_audio_track": True}),
        ("openai-video", {"max_reference_images": 2}),
    ],
)
def test_batch_save_rejects_invalid_video_overrides_atomically(capability_client, endpoint, overrides):
    initial = _video_model(endpoint=endpoint, capability_overrides={"has_audio_track": True})
    pid = _create_provider(capability_client, [initial])
    url = f"/api/v1/custom-providers/{pid}"
    response = capability_client.put(
        url,
        json={
            "display_name": "Changed",
            "base_url": "https://relay.test/v1",
            "models": [{**initial, "capability_overrides": overrides}],
        },
    )
    assert response.status_code == 422
    saved = capability_client.get(url).json()
    assert saved["display_name"] == "Relay"
    assert saved["models"][0]["capability_overrides"] == {"has_audio_track": True}


async def test_endpoint_change_drops_carried_legacy_controllable_audio(
    capability_client, custom_providers_app_session_factory
):
    pid = await _seed_provider_with_raw_models(
        custom_providers_app_session_factory,
        [_video_model(endpoint="newapi-video", capability_overrides={"audio_track": "controllable", "durations": [5]})],
    )
    url = f"/api/v1/custom-providers/{pid}"
    saved = capability_client.put(
        url,
        json={
            "display_name": "Relay",
            "base_url": "https://relay.test/v1",
            "models": [
                _video_model(
                    endpoint="dashscope-video",
                    capability_overrides={"audio_track": "controllable", "durations": [5]},
                )
            ],
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["models"][0]["capability_overrides"] == {"durations": [5]}


def test_video_override_rejection_reports_specific_guidance(capability_client):
    incoherent = _post_provider(
        capability_client,
        [
            _video_model(
                endpoint="ark-seedance-2",
                model_id="doubao-seedance-2-0",
                capability_overrides={"reference_audio_mode": "direct", "max_reference_audio_count": 0},
            )
        ],
    )
    assert incoherent.status_code == 422
    assert "max_reference_audio_count" in incoherent.json()["detail"]
    assert "none" in incoherent.json()["detail"]

    invalid_type = _post_provider(
        capability_client,
        [_video_model(endpoint="dashscope-video", capability_overrides={"last_frame": "true"})],
    )
    assert invalid_type.status_code == 422
    assert "bool" in invalid_type.json()["detail"]
