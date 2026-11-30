"""Tests for the script editing core (pure functions).

Only external behavior is asserted: feed a plain dict + an operation, and assert the array/id/asset
results of the returned dict, or that an invalid operation raises `ScriptEditError`. Covers
patch/insert/remove/split for all three modes and the mode dispatch, without patching private methods.
Fixture shapes match `tests/test_script_structure_validator.py`.
"""

from __future__ import annotations

import pytest

from lib.script.script_editor import (
    ScriptEditError,
    insert_segment,
    patch_field,
    remove_segment,
    resolve_items,
    split_segment,
)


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
        "generated_assets": {"storyboard_image": "scripts/x.png", "status": "completed"},
    }


def _narration(segments: list[dict] | None = None) -> dict:
    return {
        "title": "标题",
        "content_mode": "narration",
        "episode": 1,
        "summary": "摘要",
        "novel": {"title": "小说", "chapter": "第一章"},
        "segments": segments if segments is not None else [_segment("E1S01"), _segment("E1S02")],
    }


def _scene(scene_id: str = "E1S01", duration: int = 8) -> dict:
    return {
        "scene_id": scene_id,
        "duration_seconds": duration,
        "scene_type": "剧情",
        "characters_in_scene": ["角色A"],
        "image_prompt": {
            "scene": "场景描述",
            "composition": {"shot_type": "Medium Shot", "lighting": "暖光", "ambiance": "薄雾"},
        },
        "video_prompt": {"action": "转身", "camera_motion": "Static", "ambiance_audio": "风声"},
        "generated_assets": {"storyboard_image": "scripts/y.png"},
    }


def _drama(scenes: list[dict] | None = None) -> dict:
    return {
        "title": "标题",
        "content_mode": "drama",
        "episode": 1,
        "summary": "摘要",
        "novel": {"title": "小说", "chapter": "第一章"},
        "scenes": scenes if scenes is not None else [_scene("E1S01"), _scene("E1S02")],
    }


def _unit(unit_id: str = "E1U1", shots: list[dict] | None = None) -> dict:
    shots = shots if shots is not None else [{"text": "镜头1"}, {"text": "镜头2"}]
    return {
        "unit_id": unit_id,
        "shots": shots,
        "references": [],
        "duration_seconds": 8,
        "generated_assets": {"video_clip": "scripts/z.mp4"},
    }


def _reference(units: list[dict] | None = None) -> dict:
    return {
        "title": "标题",
        "content_mode": "narration",
        "generation_mode": "reference_video",
        "episode": 1,
        "summary": "摘要",
        "novel": {"title": "小说", "chapter": "第一章"},
        "video_units": units if units is not None else [_unit("E1U1"), _unit("E1U2")],
    }


class TestResolveItems:
    def test_narration(self):
        items, id_field, kind = resolve_items(_narration())
        assert id_field == "segment_id"
        assert kind == "segments"
        assert len(items) == 2

    def test_returned_list_is_live_reference(self):
        script = _narration()
        items, _id, _kind = resolve_items(script)
        items.append(_segment("E1S03"))
        assert len(script["segments"]) == 3

    def test_missing_key_is_empty_list(self):
        items, _id, kind = resolve_items({"content_mode": "narration"})
        assert kind == "segments"
        assert items == []

    def test_non_list_items_fail_loud(self):
        # Key present but not a list (corrupted data) -> fail loudly rather than silently degrading to []
        with pytest.raises(ScriptEditError):
            resolve_items({"content_mode": "narration", "segments": "oops"})

    def test_present_but_null_fails_loud(self):
        # Key present but null (corrupted data) -> fail loudly, not conflated with "key missing" as an empty
        # draft
        with pytest.raises(ScriptEditError):
            resolve_items({"content_mode": "narration", "segments": None})


class TestPatchField:
    def test_patch_top_level_field(self):
        script = patch_field(_narration(), "E1S02", "duration_seconds", 9)
        assert script["segments"][1]["duration_seconds"] == 9

    def test_patch_nested_field(self):
        script = patch_field(_narration(), "E1S01", "image_prompt.scene", "新场景")
        assert script["segments"][0]["image_prompt"]["scene"] == "新场景"

    def test_patch_drama_by_scene_id(self):
        script = patch_field(_drama(), "E1S02", "scene_type", "空镜")
        assert script["scenes"][1]["scene_type"] == "空镜"

    def test_patch_reference_unit_field(self):
        script = patch_field(_reference(), "E1U2", "note", "备注")
        assert script["video_units"][1]["note"] == "备注"

    def test_patch_unknown_leaf_field_succeeds_at_set_nested_layer(self):
        # At the unit level _set_nested allows leaf writes; dict operations do not check the schema.
        # But what is written here is video_prompt.note (VideoPrompt actually has no note field),
        # a hallucinated field; it really is written into the dict at the _set_nested layer, but via
        # _write_script_unlocked's _guard_no_worse it is refused by Pydantic extra="forbid",
        # and the real tool chain does not allow writing it to disk (see
        # test_patch_unknown_leaf_blocked_at_write_throat).
        script = patch_field(_narration(), "E1S01", "video_prompt.note", "新增备注")
        assert script["segments"][0]["video_prompt"]["note"] == "新增备注"

    def test_patch_optional_leaf_present_in_schema_succeeds(self):
        # A valid "fill in an optional field the LLM left out": NarrationSegment.note is a schema
        # SkipJsonSchema[str | None] field that may be filled via patch; this path both writes successfully
        # in _set_nested and passes _guard_no_worse validation (the field is a valid schema field).
        # But the _narration() fixture carries note=None by default, so it would have to be stripped first to
        # test "fill in";
        # as a fallback, test "write a valid schema field" itself instead.
        script = _narration()
        for seg in script["segments"]:
            seg.pop("note", None)
        script = patch_field(script, "E1S01", "note", "补全的备注")
        assert script["segments"][0]["note"] == "补全的备注"

    def test_patch_unknown_id_raises(self):
        with pytest.raises(ScriptEditError):
            patch_field(_narration(), "E9S99", "duration_seconds", 9)

    def test_patch_generated_assets_rejected(self):
        with pytest.raises(ScriptEditError):
            patch_field(_narration(), "E1S01", "generated_assets.status", "completed")

    @pytest.mark.parametrize("id_field", ["segment_id", "scene_id", "unit_id"])
    def test_patch_id_field_rejected(self, id_field):
        # None of the three id fields (segment/scene/unit) can be changed directly: ids are derived by
        # insert/split, and an agent changing an id
        # would make other helpers that locate by id write back to the wrong shot, or create duplicate-id
        # ambiguity.
        with pytest.raises(ScriptEditError, match="cannot change the shot id field"):
            patch_field(_narration(), "E1S01", id_field, "X")

    def test_patch_end_frame_image_rejected(self):
        # The end-frame field is only written by the end-frame set/clear endpoints: letting patch through
        # would let the agent write any string as-is,
        # bypassing the snapshot copy and reintroducing dangling references and out-of-bounds paths.
        with pytest.raises(ScriptEditError, match="cannot change end_frame_image"):
            patch_field(_narration(), "E1S01", "end_frame_image", "../../../etc/passwd")

    def test_patch_pending_authoring_rejected(self):
        # Pending authoring is only set by new entries and cleared by prompt authoring; letting patch through
        # would let the Agent hand-edit this statement.
        with pytest.raises(ScriptEditError, match="cannot change pending_authoring"):
            patch_field(_narration(), "E1S01", "pending_authoring", False)

    @pytest.mark.parametrize("field", ["image_prompt", "video_prompt"])
    def test_patch_cannot_clear_a_prompt_to_none(self, field):
        # None is the prompt's "to be generated" state and is only written by the script plan's mechanical
        # conversion; once the script model accepts None,
        # patch is the only way to clear an existing prompt, so it must be refused here.
        with pytest.raises(ScriptEditError, match="to null"):
            patch_field(_narration(), "E1S01", field, None)
        with pytest.raises(ScriptEditError, match="to null"):
            patch_field(_drama(), "E1S01", field, None)

    def test_patch_does_not_touch_generated_assets(self):
        script = patch_field(_narration(), "E1S01", "duration_seconds", 7)
        assert script["segments"][0]["generated_assets"]["status"] == "completed"

    def test_patch_missing_parent_path_raises(self):
        with pytest.raises(ScriptEditError):
            patch_field(_narration(), "E1S01", "no_such.deep", 1)


class TestInsertSegment:
    def test_insert_after_takes_the_next_main_number_at_right_position(self):
        script = insert_segment(_narration(), "E1S01", _segment("IGNORED"))
        ids = [s["segment_id"] for s in script["segments"]]
        assert ids == ["E1S01", "E1S03", "E1S02"]

    def test_insert_without_anchor_goes_first(self):
        script = insert_segment(_narration([]), None, _segment("X"))
        assert [s["segment_id"] for s in script["segments"]] == ["E1S01"]

    def test_insert_clears_generated_assets(self):
        script = insert_segment(_narration(), "E1S01", _segment("X"))
        assert script["segments"][1]["generated_assets"] == {}

    def test_insert_drops_end_frame_image(self):
        # There is no snapshot under the new id yet; a value the agent brings would only point at the anchor's
        # snapshot or a nonexistent path.
        new_item = _segment("X") | {"end_frame_image": "end_frames/scene_E1S01.png"}
        script = insert_segment(_narration(), "E1S01", new_item)
        assert script["segments"][1].get("end_frame_image") is None

    def test_insert_number_counts_suffixed_ids(self):
        script = insert_segment(_narration([_segment("E1S01"), _segment("E1S04_1")]), "E1S01", _segment("X"))
        ids = [s["segment_id"] for s in script["segments"]]
        assert ids == ["E1S01", "E1S05", "E1S04_1"]

    def test_insert_unknown_anchor_raises(self):
        with pytest.raises(ScriptEditError):
            insert_segment(_narration(), "E9S99", _segment("X"))

    def test_insert_reference_unit(self):
        script = insert_segment(_reference(), "E1U1", _unit("X"))
        ids = [u["unit_id"] for u in script["video_units"]]
        assert ids == ["E1U1", "E1U3", "E1U2"]


class TestRemoveSegment:
    def test_remove_by_id(self):
        script = remove_segment(_narration(), "E1S01")
        assert [s["segment_id"] for s in script["segments"]] == ["E1S02"]

    def test_remove_does_not_renumber_others(self):
        script = remove_segment(_narration([_segment("E1S01"), _segment("E1S02"), _segment("E1S03")]), "E1S02")
        assert [s["segment_id"] for s in script["segments"]] == ["E1S01", "E1S03"]

    def test_remove_unknown_id_raises(self):
        with pytest.raises(ScriptEditError):
            remove_segment(_narration(), "E9S99")


class TestSplitSegment:
    def test_split_keeps_first_id_and_issues_new_numbers_for_the_rest(self):
        parts = [_segment("a"), _segment("b"), _segment("c")]
        script = split_segment(_narration(), "E1S01", parts)
        ids = [s["segment_id"] for s in script["segments"]]
        assert ids == ["E1S01", "E1S03", "E1S04", "E1S02"]

    def test_split_issues_numbers_after_the_floor(self):
        # floor is the largest number used in this episode (including deleted numbers); new shots split off
        # take numbers after it
        script = split_segment(_narration(), "E1S01", [_segment("a"), _segment("b")], floor=7)
        assert [s["segment_id"] for s in script["segments"]] == ["E1S01", "E1S08", "E1S02"]

    def test_split_keeps_anchor_assets_clears_new_parts(self):
        # The anchor's (parts[0], keeps the original id) generated_assets are untouched, aligned with
        # insert_segment's "anchor assets
        # untouched" semantics; the other parts (newly derived ids) clear generated_assets and go back to
        # pending for regeneration.
        # Even if the agent brings generated_assets in parts[0], the original shot's actual value wins, so
        # the agent cannot
        # write asset paths out of nothing.
        anchor_assets = _narration()["segments"][0]["generated_assets"]
        script = split_segment(_narration(), "E1S01", [_segment("a"), _segment("b")])
        assert script["segments"][0]["generated_assets"] == anchor_assets
        assert script["segments"][1]["generated_assets"] == {}

    def test_split_keeps_anchor_end_frame_clears_new_parts(self):
        # End-frame snapshots are named by shot id: the anchor keeps the original id, so the snapshot still
        # belongs to it; newly derived ids have no snapshot,
        # and the original shot's actual value wins, so the agent cannot rewrite the snapshot path out of
        # nothing in parts[0].
        script_in = _narration()
        script_in["segments"][0]["end_frame_image"] = "end_frames/scene_E1S01.png"
        parts = [_segment("a") | {"end_frame_image": "end_frames/forged.png"}, _segment("b")]
        script = split_segment(script_in, "E1S01", parts)
        assert script["segments"][0]["end_frame_image"] == "end_frames/scene_E1S01.png"
        assert script["segments"][1].get("end_frame_image") is None

    def test_split_anchor_without_end_frame_drops_agent_supplied_value(self):
        parts = [_segment("a") | {"end_frame_image": "end_frames/forged.png"}, _segment("b")]
        script = split_segment(_narration(), "E1S01", parts)
        assert script["segments"][0].get("end_frame_image") is None

    def test_split_requires_at_least_two_parts(self):
        with pytest.raises(ScriptEditError):
            split_segment(_narration(), "E1S01", [_segment("a")])

    def test_split_unknown_id_raises(self):
        with pytest.raises(ScriptEditError):
            split_segment(_narration(), "E9S99", [_segment("a"), _segment("b")])

    def test_split_reference_units_act_on_video_units(self):
        anchor_assets = _reference()["video_units"][0]["generated_assets"]
        script = split_segment(_reference(), "E1U1", [_unit("a"), _unit("b")])
        ids = [u["unit_id"] for u in script["video_units"]]
        assert ids == ["E1U1", "E1U3", "E1U2"]
        # The anchor video_unit keeps its original generated_assets; newly derived units are cleared
        assert script["video_units"][0]["generated_assets"] == anchor_assets
        assert script["video_units"][1]["generated_assets"] == {}

    def test_split_warns_when_anchor_assets_dirty_non_dict(self, caplog):
        """When the anchor's generated_assets has an abnormal shape (non-dict dirty data) it degrades to an
        empty dict, but must warn, per the ADR-0003 addendum's "no zero-signal success" principle.
        anchor_assets is None counts as a valid initial state and does not warn; only real dirty data
        such as list / str / int warns.
        """
        import logging

        script_dirty = _narration([_segment("E1S01"), _segment("E1S02")])
        script_dirty["segments"][0]["generated_assets"] = ["unexpected_list_form"]

        with caplog.at_level(logging.WARNING, logger="lib.script.script_editor"):
            split_segment(script_dirty, "E1S01", [_segment("a"), _segment("b")])

        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("E1S01" in m and "list" in m for m in warnings), warnings

    def test_split_no_warn_when_anchor_assets_none(self, caplog):
        """anchor generated_assets is None / missing is a valid initial state (not generated) and should not
        warn.
        """
        import logging

        script_clean = _narration([_segment("E1S01"), _segment("E1S02")])
        script_clean["segments"][0].pop("generated_assets", None)

        with caplog.at_level(logging.WARNING, logger="lib.script.script_editor"):
            split_segment(script_clean, "E1S01", [_segment("a"), _segment("b")])

        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert not warnings, f"unexpected warnings: {warnings}"
