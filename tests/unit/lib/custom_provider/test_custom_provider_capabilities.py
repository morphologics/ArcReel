"""Custom provider video capability synthesis (system decision ⊕ user overrides)."""

from __future__ import annotations

import logging

import pytest

from arcreel_market_core.video_backend_contract import ReferenceAudioMode, VideoAudioMode, VideoCapabilities
from lib.custom_provider.capabilities import (
    filter_valid_overrides,
    synthesize_video_capabilities,
    synthesize_video_capabilities_with_overrides,
    system_video_capabilities,
    two_sided_video_capabilities,
    video_capabilities_from_definition,
)
from lib.custom_provider.endpoints import EndpointSpec, comfyui_endpoint_spec
from tests.factories import comfyui_endpoint_definition


class TestOverrideFieldSchema:
    def test_open_dimensions_cover_both_kinds(self):
        """Capability overrides open two kinds of dimensions, model facts and channel facts; channel facts
        include the audio-track shape (``docs/adr/0104``).
        """
        from server.routers.custom_providers import CAPABILITY_OVERRIDE_ALLOWLIST

        assert {
            "image_input",
            "structured_output",
            "max_output_tokens",
            "reasoning_efforts",
            "text_to_image",
            "image_to_image",
            "durations",
            "resolutions",
            "duration_constraints",
            "text_to_video",
            "first_frame",
            "last_frame",
            "max_reference_images",
            "reference_audio_mode",
            "max_reference_audio_count",
            "max_reference_audio_total_seconds",
            "max_prompt_chars",
            "has_audio_track",
            "reference_route_has_audio_track",
            "audio_track",
            "reference_route_audio_track",
            "sizes",  # YouReel: a fixed-size image model's accepted sizes
        } == CAPABILITY_OVERRIDE_ALLOWLIST


class TestCapabilitiesFromDefinition:
    """Protocol capabilities of declarative definitions: explicit declarations are taken as-is, and
    ``text_to_video`` is derived mechanically from required image inputs.
    """

    @staticmethod
    def _definition(*, source: str = "start_image", required: bool | None = None, **capabilities: object) -> dict:
        declaration: dict[str, object] = {"source": source, "encoding": "data_uri"}
        if required is not None:
            declaration["required"] = required
        return {"inputs": {"asset": declaration}, "capabilities": capabilities}

    def test_required_image_input_yields_no_text_to_video(self):
        caps = video_capabilities_from_definition(
            self._definition(required=True, first_frame=True, text_to_video=False)
        )
        assert caps.text_to_video is False
        assert caps.first_frame is True

    def test_optional_image_input_keeps_text_to_video(self):
        caps = video_capabilities_from_definition(
            self._definition(required=False, first_frame=True, text_to_video=True)
        )
        assert caps.text_to_video is True

    def test_undeclared_required_defaults_to_optional(self):
        """``required`` defaults to optional: an absent key should not be treated as "required" and wrongly
        turn off text-to-video.
        """
        caps = video_capabilities_from_definition(self._definition(first_frame=True))
        assert caps.text_to_video is True

    def test_required_audio_input_does_not_close_text_to_video(self):
        """Only image inputs take part in the derivation: a required reference audio does not change whether
        a pure text request is feasible.
        """
        caps = video_capabilities_from_definition(
            self._definition(
                source="reference_audio_files",
                required=True,
                reference_audio_mode="direct",
                max_reference_audio_count=2,
            ),
        )
        assert caps.text_to_video is True

    def test_definition_without_first_frame_declaration_does_not_inherit_dataclass_default(self):
        """The ``VideoCapabilities`` first_frame default of true does not apply to declarative definitions:
        undeclared means unsupported.
        """
        caps = video_capabilities_from_definition({"inputs": {}, "capabilities": {}})
        assert caps.first_frame is False
        assert caps.text_to_video is True

    @pytest.mark.parametrize("limit", [0, 0.0, 1, 1.0])
    def test_integral_reference_limits_become_integer_capabilities(self, limit: int | float):
        caps = video_capabilities_from_definition(
            self._definition(source="reference_images", max_reference_images=limit)
        )

        assert caps.max_reference_images == limit
        assert type(caps.max_reference_images) is int

    @pytest.mark.parametrize(
        "capabilities",
        [
            {"not_a_capability": True},
            {"max_reference_images": -1},
            {"max_reference_images": 1.5},
            {"max_reference_images": True},
            {"first_frame": "yes"},
        ],
        ids=["unknown-key", "negative-count", "fractional-count", "boolean-count", "wrong-type"],
    )
    def test_invalid_capability_declaration_raises(self, capabilities: dict[str, object]):
        """The capability section of a definition does not use the overrides approach of "drop bad keys and
        keep going": the definition is the single source of truth, so a bad declaration must blow up.
        """
        with pytest.raises(ValueError, match="invalid capability"):
            video_capabilities_from_definition({"inputs": {}, "capabilities": capabilities})


class TestOptionalDimensionSchema:
    """The annotation of an optional dimension (``T | None``) is not a ``type``, and no consumer of the
    schema may assume it is.
    """

    def test_invalid_optional_float_override_is_dropped_with_warning(self, caplog):
        """Bad values from existing dirty rows / non-API write paths go to a degradation log instead of
        raising AttributeError.
        """
        with caplog.at_level(logging.WARNING):
            applied = filter_valid_overrides(
                endpoint="vidu-video-q3-turbo",
                model_id="viduq3",
                overrides={"max_reference_audio_total_seconds": "15"},
            )
        assert applied == {}
        assert "max_reference_audio_total_seconds" in caplog.text

    def test_integer_override_is_coerced_to_float_on_merge(self):
        """After validation lets integer literals through, merging must restore them to float; the field
        keeps no int.
        """
        caps = synthesize_video_capabilities(
            endpoint="ark-seedance-2",
            model_id="doubao-seedance-2-0-260128",
            overrides={"max_reference_audio_total_seconds": 12},
        )
        assert caps.max_reference_audio_total_seconds == 12.0
        assert isinstance(caps.max_reference_audio_total_seconds, float)


class TestSystemCapabilities:
    def test_openai_capabilities_keep_single_image_and_no_audio_switch(self):
        """OpenAI 端点的单图槽与无音轨开关同取后端声明。"""
        caps = system_video_capabilities(endpoint="openai-video", model_id="sora-2")
        assert caps == VideoCapabilities(
            first_frame=True, last_frame=False, max_reference_images=1, audio_track=VideoAudioMode.ALWAYS_ON
        )

    def test_endpoint_declaring_zero_cap_yields_no_reference_images(self):
        caps = system_video_capabilities(endpoint="newapi-video", model_id="whatever")
        assert caps.max_reference_images == 0

    def test_endpoint_with_caps_fn_delegates_to_backend_declaration(self):
        """When the endpoint declares no hard limit, the backend's per-model pure function is used, taking
        all four fields from its declaration.
        """
        from lib.backends.video_backends.vidu import ViduQ3TurboVideoBackend

        caps = system_video_capabilities(endpoint="vidu-video-q3-turbo", model_id="viduq3")
        assert caps == ViduQ3TurboVideoBackend.video_capabilities_for_model("viduq3")

    def test_non_video_endpoint_raises(self):
        with pytest.raises(ValueError, match="not video"):
            system_video_capabilities(endpoint="openai-chat", model_id="gpt-4o")

    def test_unknown_endpoint_raises(self):
        with pytest.raises(ValueError, match=r"unknown endpoint"):
            system_video_capabilities(endpoint="no-such-endpoint", model_id="x")


class TestSynthesize:
    @pytest.mark.parametrize("overrides", [None, {}])
    def test_absent_overrides_follow_system(self, overrides: dict | None):
        """A NULL column and an empty dict are both equivalent to "follow the system decision everywhere"."""
        assert synthesize_video_capabilities(
            endpoint="openai-video", model_id="sora-2", overrides=overrides
        ) == system_video_capabilities(endpoint="openai-video", model_id="sora-2")

    def test_missing_key_follows_system(self):
        """The dict exists but lacks a key -> that dimension follows the system decision, and the other keys
        override as usual.
        """
        caps = synthesize_video_capabilities(
            endpoint="ark-seedance-2", model_id="doubao-seedance-1-0-pro-fast-251015", overrides={"first_frame": False}
        )
        assert caps.first_frame is False
        assert caps.last_frame is False
        assert caps.max_reference_images is None

    def test_force_on(self):
        caps = synthesize_video_capabilities(
            endpoint="ark-seedance-2",
            model_id="doubao-seedance-1-0-pro-fast-251015",
            overrides={"last_frame": True, "max_reference_images": 4},
        )
        assert caps.last_frame is True
        assert caps.max_reference_images == 4

    def test_force_off(self):
        caps = synthesize_video_capabilities(
            endpoint="openai-video", model_id="sora-2", overrides={"first_frame": False}
        )
        assert caps.first_frame is False
        assert caps.max_reference_images == 1

    def test_force_off_on_last_frame(self):
        """last_frame 是首批开放的覆盖维度，单独验一遍「系统判定 True → 强制关」。

        用 viduq3-turbo 而非 viduq3：后者的条目记录不接受尾帧（只做参考生视频），两侧求值本身就是 False，
        验不出"强制关"的效果。
        """
        assert two_sided_video_capabilities(endpoint="vidu-video-q3-turbo", model_id="viduq3-turbo").last_frame is True
        caps = synthesize_video_capabilities(
            endpoint="vidu-video-q3-turbo", model_id="viduq3-turbo", overrides={"last_frame": False}
        )
        assert caps.last_frame is False
        assert caps.first_frame is True

    def test_reference_image_override_cannot_expand_single_wire_slot(self):
        caps = synthesize_video_capabilities(
            endpoint="openai-video", model_id="sora-2", overrides={"max_reference_images": 3}
        )
        assert caps.max_reference_images == 1

    def test_system_capabilities_not_mutated_across_calls(self):
        """Synthesis returns a new instance and must not mutate the system decision in place (caps_fn may
        return a shared object).
        """
        first = synthesize_video_capabilities(
            endpoint="ark-seedance-2", model_id="doubao-seedance-1-0-pro-fast-251015", overrides={"last_frame": True}
        )
        second = two_sided_video_capabilities(endpoint="ark-seedance-2", model_id="doubao-seedance-1-0-pro-fast-251015")
        assert first.last_frame is True
        assert second.last_frame is False


class TestTolerance:
    """Tolerance for existing data: the synthesis function is the last stop in the execution layer, so bad
    data degrades to "follow the system decision" instead of raising.

    Validity checks belong to the write side; existing rows, manual SQL and narrowing of the field set
    can all make this read unknown keys, and raising would make the whole generation pipeline unusable
    because of one dirty config.
    """

    def test_unknown_key_ignored_with_warning(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.WARNING, logger="lib.custom_provider.capabilities"):
            caps = synthesize_video_capabilities(
                endpoint="ark-seedance-2",
                model_id="doubao-seedance-1-0-pro-fast-251015",
                overrides={"last_frame": True, "audio_track": True},
            )
        assert caps.last_frame is True
        assert caps == VideoCapabilities(first_frame=True, last_frame=True, max_reference_images=None)
        assert "audio_track" in caplog.text

    def test_last_frame_override_ignored_when_endpoint_lacks_end_image_support(self, caplog: pytest.LogCaptureFixture):
        """openai-video's delegate does not pass end_image down: an override would only make the synthesis
        layer claim support while the execution layer still silently drops the frame, so it must degrade
        to the system decision.
        """
        with caplog.at_level(logging.WARNING, logger="lib.custom_provider.capabilities"):
            caps = synthesize_video_capabilities(
                endpoint="openai-video", model_id="sora-2", overrides={"last_frame": True}
            )
        assert caps.last_frame is False
        assert "last_frame" in caplog.text

    @pytest.mark.parametrize("bad", ["true", 1, None, [], {"x": 1}])
    def test_non_bool_value_on_bool_field_ignored(self, bad: object, caplog: pytest.LogCaptureFixture):
        """Boolean dimensions only accept a real bool; loose truthy values such as 1/"true" are not mapped
        semantically and always degrade to following.
        """
        with caplog.at_level(logging.WARNING, logger="lib.custom_provider.capabilities"):
            caps = synthesize_video_capabilities(
                endpoint="openai-video", model_id="sora-2", overrides={"last_frame": bad}
            )
        assert caps.last_frame is False
        assert "last_frame" in caplog.text

    @pytest.mark.parametrize("bad", [True, -1, "2", 1.5, None])
    def test_bad_value_on_int_field_ignored(self, bad: object, caplog: pytest.LogCaptureFixture):
        """Numeric dimensions only accept non-negative int; bool is a subclass of int and must be explicitly
        excluded.
        """
        with caplog.at_level(logging.WARNING, logger="lib.custom_provider.capabilities"):
            caps = synthesize_video_capabilities(
                endpoint="openai-video", model_id="sora-2", overrides={"max_reference_images": bad}
            )
        assert caps.max_reference_images == 1
        assert "max_reference_images" in caplog.text

    @pytest.mark.parametrize("bad", ["last_frame", ["last_frame"], 42])
    def test_non_dict_overrides_ignored(self, bad: object, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.WARNING, logger="lib.custom_provider.capabilities"):
            caps = synthesize_video_capabilities(endpoint="openai-video", model_id="sora-2", overrides=bad)
        assert caps == system_video_capabilities(endpoint="openai-video", model_id="sora-2")
        assert caplog.records

    def test_last_frame_override_on_retired_endpoint_does_not_raise(self, caplog: pytest.LogCaptureFixture):
        """When the endpoint has been removed from the registry (removed in an upgrade), get_endpoint_spec
        raises ValueError; filter_valid_overrides is the last stop at the API response filtering boundary
        and must not let existing dirty config blow through it as well; it must degrade, drop and warn
        instead of raising.
        """
        with caplog.at_level(logging.WARNING, logger="lib.custom_provider.capabilities"):
            applied = filter_valid_overrides(
                endpoint="no-such-retired-endpoint", model_id="whatever", overrides={"last_frame": True}
            )
        assert applied == {}
        assert "last_frame" in caplog.text


class TestComfyuiOverridesAreIgnored:
    """ComfyUI endpoint capabilities are derived only from node bindings; existing overrides are always
    dropped on the read side.

    The ignoring happens in :func:`filter_valid_overrides`: API echo and runtime capability synthesis
    read this one seam, and blocking writes only in the route would still let an override already in the
    database be read at execution time.
    """

    @staticmethod
    def _spec() -> EndpointSpec:
        return comfyui_endpoint_spec("ce-7", comfyui_endpoint_definition())

    def test_a_stored_override_is_dropped_with_a_warning(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.WARNING, logger="lib.custom_provider.capabilities"):
            applied = filter_valid_overrides(
                endpoint="ce-7",
                model_id="wan-t2v",
                overrides={"last_frame": True},
                endpoint_spec=self._spec(),
            )
        assert applied == {}
        assert "ce-7" in caplog.text

    def test_the_runtime_synthesis_path_drops_it_too(self):
        """The capabilities the execution layer reads must not diverge from the settings page echo because
        of an override.
        """
        caps, applied = synthesize_video_capabilities_with_overrides(
            endpoint="ce-7",
            model_id="wan-t2v",
            overrides={"last_frame": True, "max_reference_images": 4},
            endpoint_spec=self._spec(),
        )
        assert applied == {}
        assert caps.last_frame is False
        assert caps.max_reference_images == 0


class TestReferenceAudioOverrideGuards:
    """Three guards for the audio dimension: the EndpointSpec transport declaration, the post-merge
    invariant, and enum values judged the same on both sides.
    """

    def test_direct_override_applies_on_audio_capable_endpoint(self):
        caps = synthesize_video_capabilities(
            endpoint="ark-seedance-2",
            model_id="doubao-seedance-1-0-pro-fast-251015",
            overrides={"reference_audio_mode": "direct", "max_reference_audio_count": 2},
        )
        assert caps.reference_audio_mode == ReferenceAudioMode.DIRECT
        assert caps.max_reference_audio_count == 2

    def test_direct_override_ignored_when_endpoint_cannot_send_audio(self, caplog: pytest.LogCaptureFixture):
        """When the endpoint's delegate does not pass reference audio down, an override would only distort
        the declaration, so it must degrade to the system decision.
        """
        with caplog.at_level(logging.WARNING, logger="lib.custom_provider.capabilities"):
            caps = synthesize_video_capabilities(
                endpoint="openai-video", model_id="sora-2", overrides={"reference_audio_mode": "direct"}
            )

        assert caps.reference_audio_mode is ReferenceAudioMode.NONE
        assert "reference_audio_mode=direct" in caplog.text

    def test_none_override_needs_no_endpoint_support(self):
        """Turning off voice capability needs no transport backing: the guard only blocks the direction of
        "claiming support".
        """
        caps = synthesize_video_capabilities(
            endpoint="openai-video", model_id="sora-2", overrides={"reference_audio_mode": "none"}
        )
        assert caps.reference_audio_mode == ReferenceAudioMode.NONE

    def test_invalid_enum_value_falls_back_to_system_judgement(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.WARNING, logger="lib.custom_provider.capabilities"):
            caps = synthesize_video_capabilities(
                endpoint="ark-seedance-2",
                model_id="doubao-seedance-2-0-260128",
                overrides={"reference_audio_mode": "DIRECT"},
            )

        assert caps.reference_audio_mode is ReferenceAudioMode.DIRECT
        assert "reference_audio_mode" in caplog.text

    def test_direct_without_positive_count_falls_back_to_none(self, caplog: pytest.LogCaptureFixture):
        """A sparse override writes only the mode: after merging it is direct ⊕ limit 0, each dimension
        valid alone but meaningless together.

        Without a fix, the gate would pass the mode check first and then hit the limit 0, reporting
        "reference audio not supported" as "at most 0 clips supported", and a user cutting characters
        down to zero clips as told would still not pass.
        """
        with caplog.at_level(logging.WARNING, logger="lib.custom_provider.capabilities"):
            caps = synthesize_video_capabilities(
                endpoint="ark-seedance-2",
                model_id="doubao-seedance-1-0-pro-fast-251015",
                overrides={"reference_audio_mode": "direct"},
            )

        assert caps.reference_audio_mode is ReferenceAudioMode.NONE
        assert caps.max_reference_audio_count == 0
        assert "reference_audio_mode" in caplog.text

    def test_zero_count_override_disables_audio_on_capable_model(self):
        """The reverse combination converges too: the system decision is direct, the user presses the limit
        down to 0, and the mode drops to none with it.
        """
        caps = synthesize_video_capabilities(
            endpoint="ark-seedance-2",
            model_id="doubao-seedance-2-0-260128",
            overrides={"max_reference_audio_count": 0},
        )
        assert caps.reference_audio_mode is ReferenceAudioMode.NONE

    def test_none_mode_with_positive_count_is_not_a_violation(self):
        """The reverse combination is not a violation: with mode none the limit takes no part in the check,
        and flagging a violation would turn the capability the user disabled back on.
        """
        caps = synthesize_video_capabilities(
            endpoint="ark-seedance-2",
            model_id="doubao-seedance-2-0-260128",
            overrides={"reference_audio_mode": "none"},
        )
        assert caps.reference_audio_mode is ReferenceAudioMode.NONE
        assert caps.max_reference_audio_count == 3
