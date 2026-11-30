"""Direct unit tests for request-time capability checks (gate_video_request) and frame slot assembly (plan_frame_slots)."""

from pathlib import Path

import pytest

from arcreel_market_core.video_backend_contract import ReferenceAudioMode, VideoCapabilities, VideoCapabilityError
from lib.backends.video_frame_slots import (
    FIRST_FRAME_ADAPTIVE_RATIO,
    gate_video_request,
    plan_frame_slots,
    resolve_first_frame_aspect_ratio,
    resolve_video_capabilities,
)
from lib.references.reference_compression import RefRole

CAPS_WITH_LAST_FRAME = VideoCapabilities(first_frame=True, last_frame=True, max_reference_images=4)
CAPS_NO_LAST_FRAME = VideoCapabilities(first_frame=True, last_frame=False, max_reference_images=4)
CAPS_WITH_AUDIO = VideoCapabilities(
    first_frame=True,
    max_reference_images=4,
    reference_audio_mode=ReferenceAudioMode.DIRECT,
    max_reference_audio_count=3,
)
CAPS_WITH_AUDIO_DURATION_LIMIT = VideoCapabilities(
    first_frame=True,
    max_reference_images=4,
    reference_audio_mode=ReferenceAudioMode.DIRECT,
    max_reference_audio_count=3,
    max_reference_audio_total_seconds=15.0,
)
CAPS_WITH_PROMPT_LIMIT = VideoCapabilities(first_frame=True, max_prompt_chars=100)


def _gate(caps: VideoCapabilities | None, **kwargs):
    """Run the request-time check once and pass through its return value.

    The validator's pass contract is "does not raise and returns nothing", so passing cases assert ``is None`` -- otherwise
    "passed" could only be expressed implicitly by "this test did not blow up", and nobody would notice if the test body were emptied.
    """
    return gate_video_request(caps=caps, provider="acme", model="acme-v1", **kwargs)


def _plan(caps: VideoCapabilities | None, **kwargs):
    """Follows the production call order "validate, then assemble": assembly is a pure function and no longer judges capabilities itself."""
    gate_kwargs = {k: v for k, v in kwargs.items() if k != "start_image"}
    _gate(caps, **gate_kwargs)
    return plan_frame_slots(**kwargs)


class TestFirstFrameGating:
    def test_first_frame_on_caps_without_first_frame_raises(self):
        """Capability first_frame=False x a first frame actually sent: hard failure, same as end frames."""
        with pytest.raises(VideoCapabilityError) as exc:
            _gate(VideoCapabilities(first_frame=False), has_image=True, has_first_frame=True)

        assert exc.value.code == "video_first_frame_unsupported"
        assert exc.value.params == {"provider": "acme", "model": "acme-v1"}

    def test_no_first_frame_on_caps_without_first_frame_passes(self):
        assert _gate(VideoCapabilities(first_frame=False, max_reference_images=2), has_image=True) is None

    def test_first_frame_without_caps_raises(self):
        with pytest.raises(VideoCapabilityError) as exc:
            _gate(None, has_image=True, has_first_frame=True)

        assert exc.value.code == "video_first_frame_unsupported"


class TestLastFrameGating:
    def test_unsupported_last_frame_with_end_image_raises(self):
        """End frame unsupported x end frame given: hard failure, no silent degradation."""
        with pytest.raises(VideoCapabilityError) as exc:
            _plan(CAPS_NO_LAST_FRAME, start_image=Path("start.png"), end_image=Path("end.png"))

        assert exc.value.code == "video_last_frame_unsupported"
        assert exc.value.params == {"provider": "acme", "model": "acme-v1"}

    def test_unsupported_last_frame_without_end_image_passes(self):
        """End frame unsupported x no end frame: passes normally, no end frame slot."""
        plan = _plan(CAPS_NO_LAST_FRAME, start_image=Path("start.png"))

        assert plan.end_index is None
        assert [s.source for s in plan.specs] == [Path("start.png")]

    def test_supported_last_frame_with_end_image_passes(self):
        """End frame supported x end frame given: the end frame enters a slot (first_last mode)."""
        plan = _plan(CAPS_WITH_LAST_FRAME, start_image=Path("start.png"), end_image=Path("end.png"))

        assert plan.start_index == 0
        assert plan.end_index == 1
        assert [s.role for s in plan.specs] == [RefRole.FRAME, RefRole.FRAME]

    def test_supported_last_frame_without_end_image_passes(self):
        plan = _plan(CAPS_WITH_LAST_FRAME, start_image=Path("start.png"))

        assert plan.end_index is None
        assert plan.start_index == 0

    def test_end_image_without_start_image_still_gated(self):
        """An end frame on its own is gated too -- not bypassed because the first frame is missing."""
        with pytest.raises(VideoCapabilityError):
            _plan(CAPS_NO_LAST_FRAME, end_image=Path("end.png"))

    def test_end_image_only_takes_first_slot_when_supported(self):
        plan = _plan(CAPS_WITH_LAST_FRAME, end_image=Path("end.png"))

        assert plan.start_index is None
        assert plan.end_index == 0

    def test_uncharted_caps_without_end_image_passes(self):
        """caps=None (caller did not query capabilities) x none of the three paths taken: passes without any capability declaration."""
        assert _gate(None) is None

    def test_uncharted_caps_with_end_image_raises(self):
        """caps=None x end frame given: an end frame not verified against capabilities is always rejected, not allowed as "supported"."""
        with pytest.raises(VideoCapabilityError) as exc:
            _plan(None, start_image=Path("start.png"), end_image=Path("end.png"))

        assert exc.value.code == "video_last_frame_unsupported"


class TestSlotAssembly:
    def test_no_inputs_yields_empty_plan(self):
        plan = _plan(CAPS_WITH_LAST_FRAME)

        assert plan.specs == []
        assert (plan.start_index, plan.end_index, plan.reference_start_index) == (None, None, None)

    def test_reference_images_follow_frames(self):
        """Array reference images always come after the first/end frames; the caller slices from the start index to recover them."""
        plan = _plan(
            CAPS_WITH_LAST_FRAME,
            start_image=Path("start.png"),
            end_image=Path("end.png"),
            reference_images=[Path("r1.png"), Path("r2.png")],
        )

        assert (plan.start_index, plan.end_index, plan.reference_start_index) == (0, 1, 2)
        assert [s.role for s in plan.specs] == [RefRole.FRAME, RefRole.FRAME, RefRole.ARRAY, RefRole.ARRAY]
        assert [s.source for s in plan.specs[plan.reference_start_index :]] == [Path("r1.png"), Path("r2.png")]

    def test_empty_reference_list_yields_no_reference_index(self):
        """Empty list means the same as None: no start index set; the caller falls back to the original field, keeping the [] / None semantics."""
        plan = _plan(CAPS_WITH_LAST_FRAME, start_image=Path("start.png"), reference_images=[])

        assert plan.reference_start_index is None
        assert len(plan.specs) == 1

    def test_str_start_image_normalized_to_path(self):
        plan = _plan(CAPS_WITH_LAST_FRAME, start_image="start.png")

        assert plan.specs[0].source == Path("start.png")

    def test_pil_start_image_skips_compression(self):
        """A PIL.Image first frame does not go into the compressor, keeping the original request.start_image=None behavior."""
        from PIL import Image

        plan = _plan(CAPS_WITH_LAST_FRAME, start_image=Image.new("RGB", (2, 2)), end_image=Path("end.png"))

        assert plan.start_index is None
        assert plan.end_index == 0


class TestTextToVideoGating:
    def test_text_only_request_on_image_only_model_raises(self):
        with pytest.raises(VideoCapabilityError) as exc:
            _gate(VideoCapabilities(text_to_video=False))

        assert exc.value.code == "video_capability_missing_t2v"
        assert exc.value.params == {"provider": "acme", "model": "acme-v1"}

    def test_image_request_on_image_only_model_passes(self):
        assert _gate(VideoCapabilities(text_to_video=False), has_image=True) is None

    def test_text_only_request_on_default_model_passes(self):
        assert _gate(VideoCapabilities()) is None


class TestResolveVideoCapabilities:
    def test_prefers_tier_aware_query(self):
        """When the backend implements video_capabilities_for_tier, narrow by the actual tier instead of reading the conservative attribute."""
        seen: dict[str, object] = {}

        class TierAwareBackend:
            video_capabilities = CAPS_NO_LAST_FRAME

            def video_capabilities_for_tier(self, service_tier: str, resolution: str | None = None):
                seen["service_tier"] = service_tier
                seen["resolution"] = resolution
                return CAPS_WITH_LAST_FRAME

        caps = resolve_video_capabilities(TierAwareBackend(), service_tier="pro", resolution="1080p")

        assert caps.last_frame is True
        assert seen == {"service_tier": "pro", "resolution": "1080p"}

    def test_falls_back_to_static_property(self):
        class PlainBackend:
            video_capabilities = CAPS_NO_LAST_FRAME

        assert resolve_video_capabilities(PlainBackend()).last_frame is False


class TestReferenceImageGating:
    def test_reference_images_beyond_limit_raise(self):
        """Exceeding the limit fails hard: silent truncation would make the user think all reference images took effect."""
        with pytest.raises(VideoCapabilityError) as exc:
            _gate(CAPS_WITH_LAST_FRAME, reference_images=[Path(f"r{i}.png") for i in range(5)])

        assert exc.value.code == "video_reference_images_exceeded"
        assert exc.value.params == {"names": "r4.png", "provider": "acme", "model": "acme-v1", "limit": 4, "count": 5}

    def test_reference_images_at_limit_pass(self):
        assert _gate(CAPS_WITH_LAST_FRAME, reference_images=[Path(f"r{i}.png") for i in range(4)]) is None

    def test_reference_images_on_zero_capacity_model_raise(self):
        with pytest.raises(VideoCapabilityError) as exc:
            _gate(VideoCapabilities(), reference_images=[Path("r.png")])

        assert exc.value.code == "video_reference_images_unsupported"

    def test_uncharted_caps_with_reference_images_raise(self):
        """caps=None x reference images given: same as end frames, not allowed without capability verification."""
        with pytest.raises(VideoCapabilityError) as exc:
            _gate(None, reference_images=[Path("r.png")])

        assert exc.value.code == "video_reference_images_unsupported"


class TestReferenceAudioGating:
    def test_audio_on_model_without_capability_raises(self):
        """A model without voice-input capability receives audio: hard failure, rather than silently dropping it and billing a random-voice generation."""
        with pytest.raises(VideoCapabilityError) as exc:
            _gate(CAPS_WITH_LAST_FRAME, reference_audio_files=[Path("a.mp3")])

        assert exc.value.code == "video_reference_audio_unsupported"
        assert exc.value.params == {"provider": "acme", "model": "acme-v1"}

    def test_audio_within_limit_passes(self):
        assert _gate(CAPS_WITH_AUDIO, reference_audio_files=[Path("a.mp3"), Path("b.wav")]) is None

    def test_audio_at_limit_passes(self):
        assert _gate(CAPS_WITH_AUDIO, reference_audio_files=[Path(f"a{i}.mp3") for i in range(3)]) is None

    def test_audio_beyond_limit_raises(self):
        with pytest.raises(VideoCapabilityError) as exc:
            _gate(CAPS_WITH_AUDIO, reference_audio_files=[Path(f"a{i}.mp3") for i in range(4)])

        assert exc.value.code == "video_reference_audio_exceeded"
        assert exc.value.params == {"provider": "acme", "model": "acme-v1", "limit": 3, "count": 4}

    def test_uncharted_caps_with_audio_raises(self):
        with pytest.raises(VideoCapabilityError) as exc:
            _gate(None, reference_audio_files=[Path("a.mp3")])

        assert exc.value.code == "video_reference_audio_unsupported"

    def test_empty_audio_list_passes_on_incapable_model(self):
        """Empty list means the same as None: with no audio requested, the audio capability must not block."""
        assert _gate(CAPS_WITH_LAST_FRAME, reference_audio_files=[]) is None


class TestReferenceAudioDurationGating:
    def test_total_within_limit_passes(self):
        assert (
            _gate(
                CAPS_WITH_AUDIO_DURATION_LIMIT,
                reference_audio_files=[Path("a.mp3"), Path("b.wav")],
                reference_audio_total_seconds=14.9,
            )
            is None
        )

    def test_total_at_limit_passes(self):
        assert (
            _gate(
                CAPS_WITH_AUDIO_DURATION_LIMIT,
                reference_audio_files=[Path("a.mp3"), Path("b.wav")],
                reference_audio_total_seconds=15.0,
            )
            is None
        )

    def test_total_beyond_limit_raises(self):
        with pytest.raises(VideoCapabilityError) as exc:
            _gate(
                CAPS_WITH_AUDIO_DURATION_LIMIT,
                reference_audio_files=[Path("a.mp3"), Path("b.wav")],
                reference_audio_total_seconds=15.1,
            )

        assert exc.value.code == "video_reference_audio_duration_exceeded"
        assert exc.value.params == {"provider": "acme", "model": "acme-v1", "limit": 15.0, "total": 15.1}

    def test_unknown_total_skips_check_even_when_limit_declared(self):
        """Probe failure (total=None) skips the check per the repo's existing degradation rule; not rejected as over the limit."""
        assert (
            _gate(
                CAPS_WITH_AUDIO_DURATION_LIMIT,
                reference_audio_files=[Path("a.mp3"), Path("b.wav")],
                reference_audio_total_seconds=None,
            )
            is None
        )

    def test_no_declared_limit_skips_check_regardless_of_total(self):
        """caps declares no total-duration constraint (None): even a large total is not blocked -- that dimension does not apply to this backend."""
        assert (
            _gate(
                CAPS_WITH_AUDIO,
                reference_audio_files=[Path("a.mp3"), Path("b.wav")],
                reference_audio_total_seconds=1000.0,
            )
            is None
        )


class TestPromptLengthGating:
    def test_prompt_within_limit_passes(self):
        assert _gate(CAPS_WITH_PROMPT_LIMIT, prompt="x" * 99) is None

    def test_prompt_at_limit_passes(self):
        assert _gate(CAPS_WITH_PROMPT_LIMIT, prompt="x" * 100) is None

    def test_prompt_beyond_limit_raises(self):
        with pytest.raises(VideoCapabilityError) as exc:
            _gate(CAPS_WITH_PROMPT_LIMIT, prompt="x" * 101)

        assert exc.value.code == "video_prompt_too_long"
        assert exc.value.params == {"provider": "acme", "model": "acme-v1", "limit": 100, "count": 101}

    def test_limit_counts_characters_not_bytes(self):
        """The metering unit is characters, Chinese and English weigh the same -- counting bytes would wrongly reject Chinese prompts."""
        assert _gate(CAPS_WITH_PROMPT_LIMIT, prompt="中" * 100) is None

    def test_no_declared_limit_skips_check(self):
        """caps declares no limit: any length passes; undeclared does not mean a limit of 0."""
        assert _gate(CAPS_WITH_LAST_FRAME, prompt="x" * 100_000) is None

    def test_none_caps_skips_check(self):
        """With capabilities not queried (caps=None) the prompt is not blocked -- the limit is unknown, and rejecting would do harm."""
        assert _gate(None, prompt="x" * 100_000) is None

    def test_prompt_checked_before_optional_paths(self):
        """A prompt violation is reported before optional paths like end frames; the user sees only the first one hit."""
        with pytest.raises(VideoCapabilityError) as exc:
            _gate(CAPS_WITH_PROMPT_LIMIT, prompt="x" * 101, end_image=Path("end.png"))

        assert exc.value.code == "video_prompt_too_long"


class TestGateAndAssemblySeparation:
    def test_plan_frame_slots_does_not_gate(self):
        """Assembly is a pure function: slots are laid out even if end frames are unsupported; rejection is entirely the gate's job."""
        plan = plan_frame_slots(start_image=Path("start.png"), end_image=Path("end.png"))

        assert (plan.start_index, plan.end_index) == (0, 1)


class TestResolveFirstFrameAspectRatio:
    CAPS_ADAPTIVE_ONLY = VideoCapabilities(first_frame_ratio_adaptive_only=True)

    def test_declared_constraint_with_first_frame_forces_adaptive(self):
        ratio = resolve_first_frame_aspect_ratio(
            caps=self.CAPS_ADAPTIVE_ONLY, aspect_ratio="9:16", has_first_frame=True
        )

        assert ratio == FIRST_FRAME_ADAPTIVE_RATIO

    def test_declared_constraint_without_first_frame_passes_through(self):
        """Without a first frame (pure text-to-video / reference images only) this constraint does not apply; the user's aspect ratio passes through as is."""
        ratio = resolve_first_frame_aspect_ratio(
            caps=self.CAPS_ADAPTIVE_ONLY, aspect_ratio="9:16", has_first_frame=False
        )

        assert ratio == "9:16"

    def test_default_caps_unaffected(self):
        """Default False: existing models' request payloads are unchanged."""
        ratio = resolve_first_frame_aspect_ratio(caps=CAPS_WITH_LAST_FRAME, aspect_ratio="16:9", has_first_frame=True)

        assert ratio == "16:9"

    def test_none_caps_passes_through(self):
        ratio = resolve_first_frame_aspect_ratio(caps=None, aspect_ratio="1:1", has_first_frame=True)

        assert ratio == "1:1"
