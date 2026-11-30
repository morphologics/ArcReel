"""Tests for the script structure validator (pure functions).

Only external behavior is asserted: feed a plain dict and assert the returned ValidationResult. Covers
valid/invalid decisions and mode detection for all three modes one by one, without patching private
methods.
"""

from __future__ import annotations

from lib.script.script_structure_validator import validate_script_structure


def _segment(segment_id: str = "E1S01", duration: int = 4) -> dict:
    return {
        "segment_id": segment_id,
        "duration_seconds": duration,
        "novel_text": "原文",
        "characters_in_segment": ["角色A"],
        "image_prompt": {
            "scene": "场景描述",
            "composition": {"shot_type": "Medium Shot", "lighting": "暖光", "ambiance": "薄雾"},
        },
        "video_prompt": {"action": "转身", "camera_motion": "Static", "ambiance_audio": "风声"},
    }


def _narration(segments: list[dict] | None = None) -> dict:
    return {
        "title": "标题",
        "content_mode": "narration",
        "novel": {"title": "小说", "chapter": "第一章"},
        "segments": segments if segments is not None else [_segment()],
    }


def _scene(scene_id: str = "E1S01", duration: int = 8) -> dict:
    return {
        "scene_id": scene_id,
        "duration_seconds": duration,
        "characters_in_scene": ["角色A"],
        "image_prompt": {
            "scene": "场景描述",
            "composition": {"shot_type": "Medium Shot", "lighting": "暖光", "ambiance": "薄雾"},
        },
        "video_prompt": {"action": "转身", "camera_motion": "Static", "ambiance_audio": "风声"},
    }


def _drama(scenes: list[dict] | None = None) -> dict:
    return {
        "title": "标题",
        "content_mode": "drama",
        "novel": {"title": "小说", "chapter": "第一章"},
        "scenes": scenes if scenes is not None else [_scene()],
    }


def _unit(unit_id: str = "E1U1", text: str | None = None, duration: int | None = None, **extra) -> dict:
    unit = {
        "unit_id": unit_id,
        "text": text if text is not None else "中景，@[张三] 推门。\n近景，他抬眼。",
        "duration_seconds": duration if duration is not None else 8,
    }
    unit.update(extra)
    return unit


def _reference(units: list[dict] | None = None, content_mode: str = "narration") -> dict:
    return {
        "title": "标题",
        "content_mode": content_mode,
        "generation_mode": "reference_video",
        "novel": {"title": "小说", "chapter": "第一章"},
        "video_units": units if units is not None else [_unit()],
    }


class TestValidScripts:
    def test_valid_narration(self):
        assert validate_script_structure(_narration()).valid

    def test_valid_drama(self):
        assert validate_script_structure(_drama()).valid

    def test_valid_reference_video(self):
        assert validate_script_structure(_reference()).valid


class TestModeDetection:
    def test_video_units_only_picks_reference_model(self):
        """When only video_units exists (no segments/scenes) it goes to ReferenceVideoScript, whatever the
        content_mode marker says: routed by data shape (introduced in action 5).

        A reference script has only video_units and no segments; if misjudged as NarrationEpisodeScript
        it would be invalid for lacking segments. A valid result proves the decision went to
        ReferenceVideoScript.
        """
        script = _reference(content_mode="narration")
        assert script.get("content_mode") == "narration"
        assert validate_script_structure(script).valid

    def test_partial_migration_segments_picks_narration_model(self):
        """Partial migration: generation_mode='reference_video' but the data is still in segments, so it
        should go to NarrationEpisodeScript by data shape rather than letting generation_mode win
        one-sidedly; forcing ReferenceVideoScript validation would be invalid because video_units is
        missing.
        """
        # Use the segments of _narration(), but with the generation_mode='reference_video' marker (partial
        # migration)
        script = _narration()
        script["generation_mode"] = "reference_video"
        assert validate_script_structure(script).valid

    def test_stray_video_units_do_not_hijack_storyboard_script(self):
        """Historical dirty data: stray video_units stuffed into a narration script. When video_units and
        segments coexist without an explicit reference mode, the decision should not be taken over by
        ReferenceVideoScript (which would refuse writing the real segments for lack of valid units), but
        should follow content_mode to Narration (the extra video_units key is ignored by extra=ignore).
        """
        script = _narration()
        script["video_units"] = [{"unit_id": "E1U1", "generated_assets": {"status": "pending"}}]
        assert validate_script_structure(script).valid

    def test_empty_scenes_drama_detected_by_content_mode(self):
        """An empty-scene drama (scenes=[], structurally valid) should be judged Drama by content_mode,
        rather than falling back to Narration by list truthiness.

        scenes has no min_length constraint, and an empty list is valid (matching the flow "create an
        empty drama first, then fill in scenes gradually"). Deciding by the truthiness of
        script.get("scenes"), a falsy [] would wrongly fall to NarrationEpisodeScript and be refused.
        """
        script = _drama(scenes=[])
        assert validate_script_structure(script).valid

    def test_drama_detected_by_scenes_key_when_content_mode_absent(self):
        script = _drama(scenes=[])
        del script["content_mode"]
        assert validate_script_structure(script).valid

    def test_narration_is_default_fallback(self):
        # No content_mode, no scenes/video_units: fall back to NarrationEpisodeScript
        script = _narration()
        del script["content_mode"]
        assert validate_script_structure(script).valid


class TestInvalidNarration:
    def test_missing_required_top_field(self):
        script = _narration()
        del script["title"]
        result = validate_script_structure(script)
        assert not result.valid
        assert any("title" in e for e in result.errors)

    def test_missing_segment_required_field(self):
        seg = _segment()
        del seg["novel_text"]
        result = validate_script_structure(_narration([seg]))
        assert not result.valid
        assert any("novel_text" in e for e in result.errors)

    def test_duration_below_range(self):
        result = validate_script_structure(_narration([_segment(duration=0)]))
        assert not result.valid

    def test_duration_above_range(self):
        result = validate_script_structure(_narration([_segment(duration=61)]))
        assert not result.valid

    def test_video_prompt_wrong_shape(self):
        seg = _segment()
        seg["video_prompt"] = 123
        result = validate_script_structure(_narration([seg]))
        assert not result.valid
        assert any("video_prompt" in e for e in result.errors)

    def test_video_prompt_blank_text_rejected(self):
        seg = _segment()
        seg["video_prompt"] = "   "
        result = validate_script_structure(_narration([seg]))
        assert not result.valid
        assert any("video_prompt" in e for e in result.errors)

    def test_image_prompt_missing_composition(self):
        seg = _segment()
        seg["image_prompt"] = {"scene": "只有 scene"}
        result = validate_script_structure(_narration([seg]))
        assert not result.valid
        assert any("composition" in e for e in result.errors)


class TestInvalidReferenceVideo:
    def test_duration_out_of_structural_range_rejected(self):
        # Unit duration is the only source of truth, unrelated to the body, and only bounded by the structural
        # sanity range
        result = validate_script_structure(_reference([_unit(duration=9999)]))
        assert not result.valid
        assert any("duration" in e.lower() for e in result.errors)

    def test_duration_independent_of_text_length(self):
        assert validate_script_structure(_reference([_unit(duration=12)])).valid
        assert validate_script_structure(_reference([_unit(text="一行", duration=12)])).valid

    def test_empty_text_rejected_unless_replan_shell(self):
        assert not validate_script_structure(_reference([_unit(text="", duration=8)])).valid
        assert validate_script_structure(_reference([_unit(text="", duration=0, needs_replan=True)])).valid

    def test_legacy_shot_fields_rejected(self):
        unit = _unit(shots=[{"text": "镜头1"}])
        assert not validate_script_structure(_reference([unit])).valid


def _ad_shot(shot_id: str = "E1S01", duration: int = 3) -> dict:
    return {
        "shot_id": shot_id,
        "section": "hook",
        "duration_seconds": duration,
        "voiceover_text": "口播文案",
        "image_prompt": {
            "scene": "场景描述",
            "composition": {"shot_type": "Medium Shot", "lighting": "暖光", "ambiance": "薄雾"},
        },
        "video_prompt": {"action": "转身", "camera_motion": "Static", "ambiance_audio": "风声"},
    }


def _ad(shots: list[dict] | None = None) -> dict:
    return {
        "title": "短片",
        "content_mode": "ad",
        "novel": {"title": "", "chapter": ""},
        "shots": shots if shots is not None else [_ad_shot()],
    }


class TestAdScripts:
    def test_valid_ad(self):
        assert validate_script_structure(_ad()).valid

    def test_ad_detected_by_content_mode(self):
        """An ad script is validated as AdEpisodeScript and does not fall to the narration/drama models."""
        bad = _ad()
        del bad["shots"][0]["voiceover_text"]
        result = validate_script_structure(bad)
        assert not result.valid
        assert any("voiceover_text" in e for e in result.errors)

    def test_ad_detected_by_shots_key_when_content_mode_absent(self):
        script = _ad()
        del script["content_mode"]
        assert validate_script_structure(script).valid

    def test_resolve_kind_and_items_for_ad(self):
        from lib.script.script_editor import resolve_items
        from lib.script.script_skeleton import resolve_script_kind

        script = _ad()
        assert resolve_script_kind(script) == "shots"
        items, id_field, kind = resolve_items(script)
        assert (id_field, kind) == ("shot_id", "shots")
        assert items[0]["shot_id"] == "E1S01"
