"""Centralized matrix tests for the script skeleton registry and the declared/evidence-based resolvers.

Five quadrants:
- table self-consistency: all four rows present, fields valid, import-time validation triggers
- all combinations of declared resolution: 3 content_mode × storyboard/grid/reference_video
- the evidence ladder step by step
- fail-loud: unknown/missing content_mode raises ValueError (the old "unknown falls to drama" semantics
  are reversed)
- generation mode gate: cross-family mismatches are refused, differences within a family are allowed
"""

from __future__ import annotations

import pytest

from lib.script import script_skeleton
from lib.script.script_skeleton import (
    SKELETONS,
    Skeleton,
    SkeletonRouteMismatchError,
    ensure_route_skeleton,
    resolve_declared_kind,
    resolve_kind_items,
    resolve_script_kind,
)


class TestRegistrySelfConsistency:
    def test_four_kinds_complete(self):
        assert set(SKELETONS) == {"segments", "scenes", "shots", "video_units"}

    def test_id_fields(self):
        assert SKELETONS["segments"].id_field == "segment_id"
        assert SKELETONS["scenes"].id_field == "scene_id"
        assert SKELETONS["shots"].id_field == "shot_id"
        assert SKELETONS["video_units"].id_field == "unit_id"

    def test_chars_fields_declared_or_explicitly_absent(self):
        assert SKELETONS["segments"].chars_field == "characters_in_segment"
        assert SKELETONS["scenes"].chars_field == "characters_in_scene"
        assert SKELETONS["shots"].chars_field == "characters_in_shot"
        # video_units has no per-entry character list (characters exist as character entries in references):
        # the table honestly declares the absence (None) rather than giving a fake field name.
        assert SKELETONS["video_units"].chars_field is None

    def test_real_registry_passes_validation(self):
        """The real registry is self-consistent: the contract for the validator letting it through is "does
        not raise and returns nothing".
        """
        assert script_skeleton._validate_registry() is None

    def test_missing_kind_fails_fast(self, monkeypatch):
        broken = {k: v for k, v in SKELETONS.items() if k != "video_units"}
        monkeypatch.setattr(script_skeleton, "SKELETONS", broken)
        with pytest.raises(RuntimeError):
            script_skeleton._validate_registry()

    def test_empty_id_field_fails_fast(self, monkeypatch):
        broken = dict(SKELETONS)
        broken["segments"] = Skeleton("", "characters_in_segment")
        monkeypatch.setattr(script_skeleton, "SKELETONS", broken)
        with pytest.raises(RuntimeError):
            script_skeleton._validate_registry()

    def test_empty_chars_field_fails_fast(self, monkeypatch):
        broken = dict(SKELETONS)
        broken["scenes"] = Skeleton("scene_id", "")
        monkeypatch.setattr(script_skeleton, "SKELETONS", broken)
        with pytest.raises(RuntimeError):
            script_skeleton._validate_registry()


class TestDeclaredResolver:
    """All combinations of declared resolution: (content_mode, generation_mode) -> kind."""

    @pytest.mark.parametrize("generation_mode", [None, "storyboard", "grid_4", "grid_6", "grid_9"])
    def test_storyboard_and_grid_paths(self, generation_mode):
        # Non-reference generation paths: content_mode -> content skeleton, not varying with storyboard/grid.
        assert resolve_declared_kind("narration", generation_mode) == "segments"
        assert resolve_declared_kind("drama", generation_mode) == "scenes"
        assert resolve_declared_kind("ad", generation_mode) == "shots"

    def test_reference_video_routes_all_content_modes_to_video_units(self):
        assert resolve_declared_kind("narration", "reference_video") == "video_units"
        assert resolve_declared_kind("drama", "reference_video") == "video_units"
        assert resolve_declared_kind("ad", "reference_video") == "video_units"

    @pytest.mark.parametrize("content_mode", [None, "", "reference_video", "unknown"])
    @pytest.mark.parametrize("generation_mode", [None, "reference_video"])
    def test_unknown_or_missing_content_mode_raises(self, content_mode, generation_mode):
        with pytest.raises(ValueError, match=r"Unknown or missing content_mode"):
            resolve_declared_kind(content_mode, generation_mode)


class TestScriptResolver:
    """The evidence-based resolution ladder step by step (decision order 1->4 + final fallback)."""

    def test_script_plan_video_units_alone(self):
        # video_units present and none of segments/scenes/shots present -> reference.
        assert resolve_script_kind({"video_units": []}) == "video_units"

    def test_script_plan_floating_video_units_does_not_hijack_storyboard(self):
        assert resolve_script_kind({"video_units": [], "segments": [], "content_mode": "narration"}) == "segments"

    def test_script_plan_floating_video_units_hijack_guard_without_content_mode(self):
        # Stray video_units + segments together but no content_mode: the script_plan guard still stops
        # video_units from taking over,
        # and with content_mode missing it falls to the key-existence ladder (step4/final fallback) and
        # returns segments. Covers the evidence path for
        # historical dirty storyboard scripts (stray video_units stuffed in by mistake, no content_mode
        # stamp) not being misjudged as reference.
        assert resolve_script_kind({"video_units": [], "segments": []}) == "segments"

    def test_prompt_authoring_content_mode_authority(self):
        assert resolve_script_kind({"content_mode": "ad"}) == "shots"
        assert resolve_script_kind({"content_mode": "drama"}) == "scenes"
        assert resolve_script_kind({"content_mode": "narration", "segments": []}) == "segments"

    def test_step3_narration_falls_back_to_scenes_key(self):
        # content_mode=narration but the data is under the scenes key (no segments) -> fall back to scenes.
        assert resolve_script_kind({"content_mode": "narration", "scenes": []}) == "scenes"

    def test_residual_generation_mode_field_is_ignored(self):
        # A generation mode marker left on existing scripts is an unknown field: evidence-based resolution
        # only looks at data shape and returns segments, so editing is not lost.
        script = {"content_mode": "narration", "generation_mode": "reference_video", "segments": []}
        assert resolve_script_kind(script) == "segments"

    def test_step4_key_existence_inference_when_content_mode_absent(self):
        assert resolve_script_kind({"scenes": []}) == "scenes"
        assert resolve_script_kind({"shots": []}) == "shots"

    def test_final_fallback_segments(self):
        assert resolve_script_kind({}) == "segments"


class TestRouteSkeletonGate:
    """Generation mode gate: a script skeleton and the project's generation mode from different families are
    refused; differences within a family are allowed.
    """

    def test_matched_reference_route_passes(self):
        script = {"content_mode": "narration", "video_units": []}
        assert ensure_route_skeleton(script, "narration", "reference_video") == "video_units"

    def test_matched_storyboard_route_passes(self):
        script = {"content_mode": "drama", "scenes": []}
        assert ensure_route_skeleton(script, "drama", "storyboard") == "scenes"

    def test_ad_reference_route_expects_video_units(self):
        script = {"content_mode": "ad", "video_units": []}
        assert ensure_route_skeleton(script, "ad", "reference_video") == "video_units"

    def test_ad_reference_route_rejects_legacy_shots_skeleton(self):
        script = {"content_mode": "ad", "shots": []}
        with pytest.raises(SkeletonRouteMismatchError) as exc:
            ensure_route_skeleton(script, "ad", "reference_video")
        assert (exc.value.expected, exc.value.actual) == ("video_units", "shots")

    def test_narration_data_in_scenes_key_is_not_a_mismatch(self):
        # Historical shapes within a family (narration data under the scenes key) are returned as they are and
        # not refused as mismatches.
        script = {"content_mode": "narration", "scenes": []}
        assert ensure_route_skeleton(script, "narration", "storyboard") == "scenes"

    def test_reference_route_passes_with_residual_storyboard_array(self):
        # A reference-to-video script with a leftover storyboard-family array: evidence resolution answers
        # segments by shape first, but the generation side reads video_units,
        # so the leftover array takes no part in the vote and the gate must allow it (same rule as cost
        # estimation pricing by units).
        script = {
            "content_mode": "narration",
            "video_units": [{"unit_id": "E1U1"}],
            "segments": [{"segment_id": "E1S1"}],
        }
        assert ensure_route_skeleton(script, "narration", "reference_video") == "video_units"

    def test_storyboard_route_passes_with_residual_unit_array(self):
        # Reverse: a storyboard-to-video script with leftover video_units is allowed as long as the shot array
        # is present.
        script = {"content_mode": "narration", "segments": [{"segment_id": "E1S1"}], "video_units": []}
        assert ensure_route_skeleton(script, "narration", "storyboard") == "segments"

    def test_unit_script_on_storyboard_route_is_rejected(self):
        script = {"content_mode": "narration", "video_units": []}
        with pytest.raises(SkeletonRouteMismatchError) as exc:
            ensure_route_skeleton(script, "narration", "storyboard")
        assert exc.value.expected == "segments"
        assert exc.value.actual == "video_units"
        assert "骨架" in str(exc.value)
        assert "重新拆分" in str(exc.value)
        assert "查看" in str(exc.value)

    def test_storyboard_script_on_reference_route_is_rejected(self):
        script = {"content_mode": "narration", "segments": []}
        with pytest.raises(SkeletonRouteMismatchError) as exc:
            ensure_route_skeleton(script, "narration", "reference_video")
        assert exc.value.expected == "video_units"
        assert exc.value.actual == "segments"
        assert "generate_script_plan" in str(exc.value)

    def test_storyboard_route_rejects_script_without_any_skeleton_array(self):
        # All three shot keys missing: resolve_script_kind would synthesize segments from content_mode, and
        # allowing it on that basis
        # would make storyboard image enqueueing land in the false success "all shots' storyboard images are
        # already generated". The criterion is key presence, so it is refused.
        script = {"content_mode": "narration", "title": "第一集"}
        with pytest.raises(SkeletonRouteMismatchError) as exc:
            ensure_route_skeleton(script, "narration", "storyboard")
        assert exc.value.expected == "segments"
        assert exc.value.actual is None
        # "No skeleton array" and "an array that belongs to another family" are worded separately, so it never
        # reports "requires segments, currently segments".
        assert "没有任何骨架数组" in str(exc.value)
        assert "当前剧本是" not in str(exc.value)

    def test_reference_route_rejects_script_without_any_skeleton_array(self):
        script = {"content_mode": "narration"}
        with pytest.raises(SkeletonRouteMismatchError) as exc:
            ensure_route_skeleton(script, "narration", "reference_video")
        assert exc.value.expected == "video_units"
        assert exc.value.actual is None
        assert "没有任何骨架数组" in str(exc.value)

    def test_ad_route_rejects_script_without_any_skeleton_array(self):
        script = {"content_mode": "ad"}
        with pytest.raises(SkeletonRouteMismatchError) as exc:
            ensure_route_skeleton(script, "ad", "reference_video")
        assert exc.value.expected == "video_units"
        assert exc.value.actual is None

    def test_empty_skeleton_array_is_present_and_passes(self):
        # Key present means allowed: an empty array is "split but no entries", which differs from "not split
        # at all" and is not refused by this gate.
        assert ensure_route_skeleton({"content_mode": "narration", "segments": []}, "narration", "storyboard") == (
            "segments"
        )

    def test_unknown_content_mode_still_fails_loud(self):
        with pytest.raises(ValueError, match=r"Unknown or missing content_mode"):
            ensure_route_skeleton({"segments": []}, None, "storyboard")


class TestKindItemsAccessor:
    """The single entry point for entry access: two sources of kind decision × entry values returned as-is."""

    def test_forensic_kind_when_not_given(self):
        script = {"content_mode": "drama", "scenes": [{"scene_id": "E1S01"}]}
        items, id_field, kind = resolve_kind_items(script)
        assert kind == "scenes"
        assert id_field == SKELETONS["scenes"].id_field
        assert items == [{"scene_id": "E1S01"}]

    def test_explicit_kind_skips_forensics(self):
        # An explicit kind overrides the data shape: evidence resolution would say segments, but specifying
        # video_units takes values from the latter.
        script = {"content_mode": "narration", "segments": [], "video_units": [{"unit_id": "E1U01"}]}
        items, id_field, kind = resolve_kind_items(script, kind="video_units")
        assert (kind, id_field) == ("video_units", SKELETONS["video_units"].id_field)
        assert items == [{"unit_id": "E1U01"}]

    def test_id_field_per_kind(self):
        for kind, expected in (
            ("segments", "segment_id"),
            ("scenes", "scene_id"),
            ("shots", "shot_id"),
            ("video_units", "unit_id"),
        ):
            assert resolve_kind_items({}, kind=kind)[1] == expected

    def test_items_returned_by_reference(self):
        # What is returned is the actual reference inside script, so in-place edits take effect for the
        # caller.
        items_in_script: list[dict[str, object]] = []
        script = {"content_mode": "narration", "segments": items_in_script}
        items, _id_field, _kind = resolve_kind_items(script)
        assert items is items_in_script

    def test_missing_key_yields_none_not_empty_list(self):
        # A missing key is not backfilled with an empty array: "key missing" and "key present but empty" get
        # their own policies from the caller.
        items, id_field, kind = resolve_kind_items({"content_mode": "narration"})
        assert (items, kind) == (None, "segments")
        assert id_field == "segment_id"

    def test_non_list_value_returned_as_is(self):
        assert resolve_kind_items({"content_mode": "narration", "segments": None})[0] is None
        assert resolve_kind_items({"content_mode": "drama", "scenes": "E1S01"})[0] == "E1S01"
