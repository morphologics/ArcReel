"""Tests for the "not worse" structural validation guard on the unified write entry.

Only external behavior is asserted: build before/after scripts and assert whether the write raises
ScriptStructureValidationError, plus the asset write-back exemption and the validate default; no private
methods are patched.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from lib.project.project_manager import ProjectManager
from lib.script.script_editor import ScriptEditError
from lib.script.script_structure_validator import ScriptStructureValidationError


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


def _valid_script(segments: list[dict] | None = None) -> dict:
    return {
        "episode": 1,
        "title": "标题",
        "content_mode": "narration",
        "summary": "摘要",
        "novel": {"title": "小说", "chapter": "第一章"},
        "segments": segments if segments is not None else [_segment()],
    }


def _invalid_script() -> dict:
    # Missing summary/novel, wrong image_prompt/video_prompt shape: structurally invalid
    return {
        "episode": 1,
        "title": "标题",
        "content_mode": "narration",
        "segments": [{"segment_id": "E1S01", "duration_seconds": 4, "image_prompt": "x", "video_prompt": "y"}],
    }


def _pm(tmp_path: Path) -> ProjectManager:
    pm = ProjectManager(tmp_path)
    pm.create_project("demo")
    pm.create_project_metadata("demo", "Demo", "Anime", "narration")
    return pm


class TestNoWorseSemantics:
    def test_valid_to_invalid_is_rejected(self, tmp_path: Path):
        """Valid before ∧ invalid after -> refused (this edit introduced a new structural error)."""
        pm = _pm(tmp_path)
        pm.save_script("demo", _valid_script(), "episode_1.json")

        with pytest.raises(ScriptStructureValidationError), pm.locked_script("demo", "episode_1.json") as script:
            script["segments"][0]["duration_seconds"] = 999

    def test_invalid_to_invalid_is_allowed(self, tmp_path: Path):
        """Invalid before -> allowed (not taking the blame for legacy problems), even if still invalid
        after.
        """
        pm = _pm(tmp_path)
        pm.save_script("demo", _invalid_script(), "episode_1.json", validate=False)

        with pm.locked_script("demo", "episode_1.json") as script:
            script["title"] = "新标题"

        assert pm.load_script("demo", "episode_1.json")["title"] == "新标题"

    def test_valid_to_valid_is_allowed(self, tmp_path: Path):
        """Valid before and after -> allowed."""
        pm = _pm(tmp_path)
        pm.save_script("demo", _valid_script(), "episode_1.json")

        with pm.locked_script("demo", "episode_1.json") as script:
            script["segments"][0]["duration_seconds"] = 10

        assert pm.load_script("demo", "episode_1.json")["segments"][0]["duration_seconds"] == 10

    def test_fresh_save_invalid_is_rejected(self, tmp_path: Path):
        """Fresh save (no before) + invalid -> strictly refused."""
        pm = _pm(tmp_path)
        with pytest.raises(ScriptStructureValidationError):
            pm.save_script("demo", _invalid_script(), "episode_1.json")

        scripts_dir = pm.get_project_path("demo") / "scripts"
        assert not (scripts_dir / "episode_1.json").exists()

    def test_fresh_save_valid_is_allowed(self, tmp_path: Path):
        """Fresh save (no before) + valid -> allowed."""
        pm = _pm(tmp_path)
        pm.save_script("demo", _valid_script(), "episode_1.json")
        assert pm.load_script("demo", "episode_1.json")["title"] == "标题"


class TestValidateDefaultsOn:
    def test_locked_script_validates_by_default(self, tmp_path: Path):
        """When validate is not passed explicitly, validation is on by default (fail-safe)."""
        pm = _pm(tmp_path)
        pm.save_script("demo", _valid_script(), "episode_1.json")

        with pytest.raises(ScriptStructureValidationError), pm.locked_script("demo", "episode_1.json") as script:
            script["segments"][0]["video_prompt"] = 123

    def test_validate_false_bypasses_guard(self, tmp_path: Path):
        """With an explicit validate=False, even an invalid structure is let through."""
        pm = _pm(tmp_path)
        pm.save_script("demo", _valid_script(), "episode_1.json")

        with pm.locked_script("demo", "episode_1.json", validate=False) as script:
            script["segments"][0]["video_prompt"] = 123

        assert pm.load_script("demo", "episode_1.json")["segments"][0]["video_prompt"] == 123


def _drama_scene(scene_id: str = "E1S01") -> dict:
    return {
        "scene_id": scene_id,
        "duration_seconds": 8,
        "characters_in_scene": ["角色A"],
        "scenes": [],
        "props": [],
        "image_prompt": {
            "scene": "场景描述",
            "composition": {"shot_type": "Medium Shot", "lighting": "暖光", "ambiance": "薄雾"},
        },
        "video_prompt": {"action": "转身", "camera_motion": "Static", "ambiance_audio": "风声"},
        "utterances": [{"kind": "dialogue", "speaker": "角色A", "text": "你来了。"}],
    }


def _valid_drama_script(scenes: list[dict] | None = None) -> dict:
    return {
        "episode": 1,
        "title": "标题",
        "content_mode": "drama",
        "novel": {"title": "小说", "chapter": "第一章"},
        "scenes": scenes if scenes is not None else [_drama_scene()],
    }


def _pm_drama(tmp_path: Path) -> ProjectManager:
    pm = ProjectManager(tmp_path)
    pm.create_project("demo")
    pm.create_project_metadata("demo", "Demo", "Anime", "drama")
    return pm


class TestUtterancesEditGuard:
    """Editing drama shot-level utterances in the shot detail goes through locked_script -> the write
    validation of the "not worse" guard.
    """

    def test_valid_utterances_edit_persists(self, tmp_path: Path):
        """A valid utterances edit (dialogue with a speaker, voiceover without) is persisted."""
        pm = _pm_drama(tmp_path)
        pm.save_script("demo", _valid_drama_script(), "episode_1.json")

        with pm.locked_script("demo", "episode_1.json") as script:
            script["scenes"][0]["utterances"] = [
                {"kind": "dialogue", "speaker": "角色A", "text": "改后的台词。"},
                {"kind": "voiceover", "speaker": None, "text": "旁白。"},
            ]

        saved = pm.load_script("demo", "episode_1.json")["scenes"][0]["utterances"]
        assert saved[0] == {"kind": "dialogue", "speaker": "角色A", "text": "改后的台词。"}
        assert saved[1]["kind"] == "voiceover"

    def test_illegal_utterance_kind_speaker_is_rejected(self, tmp_path: Path):
        """dialogue lacking a non-empty speaker -> the guard refuses, and the old content is kept
        (project.json is not corrupted).
        """
        pm = _pm_drama(tmp_path)
        pm.save_script("demo", _valid_drama_script(), "episode_1.json")

        with pytest.raises(ScriptStructureValidationError), pm.locked_script("demo", "episode_1.json") as script:
            script["scenes"][0]["utterances"] = [{"kind": "dialogue", "speaker": "", "text": "无主台词"}]

        saved = pm.load_script("demo", "episode_1.json")["scenes"][0]["utterances"]
        assert saved == [{"kind": "dialogue", "speaker": "角色A", "text": "你来了。"}]


def _unit(unit_id: str = "E1U1", duration_seconds: int = 8) -> dict:
    return {
        "unit_id": unit_id,
        "text": "中景，@[角色A] 推门。\n近景，他抬眼。",
        "duration_seconds": duration_seconds,
    }


def _reference_script(units: list[dict] | None = None) -> dict:
    return {
        "episode": 1,
        "title": "标题",
        "content_mode": "narration",
        "generation_mode": "reference_video",
        "summary": "摘要",
        "novel": {"title": "小说", "chapter": "第一章"},
        "video_units": units if units is not None else [_unit("E1U1", 6), _unit("E1U2", 8)],
    }


class TestAssetWritebackExemption:
    def test_update_scene_asset_succeeds_on_invalid_script(self, tmp_path: Path):
        """Asset write-back (validate=False) still succeeds when the script is already invalid."""
        pm = _pm(tmp_path)
        pm.save_script("demo", _invalid_script(), "episode_1.json", validate=False)

        pm.update_scene_asset("demo", "episode_1.json", "E1S01", "storyboard_image", "storyboards/E1S01.png")

        saved = pm.load_script("demo", "episode_1.json")
        assert saved["segments"][0]["generated_assets"]["storyboard_image"] == "storyboards/E1S01.png"

    def test_batch_update_scene_assets_succeeds_on_invalid_script(self, tmp_path: Path):
        pm = _pm(tmp_path)
        pm.save_script("demo", _invalid_script(), "episode_1.json", validate=False)

        pm.batch_update_scene_assets("demo", "episode_1.json", [("E1S01", "video_clip", "videos/E1S01.mp4")])

        saved = pm.load_script("demo", "episode_1.json")
        assert saved["segments"][0]["generated_assets"]["video_clip"] == "videos/E1S01.mp4"

    def _seed_corrupted_null_segments(self, pm, tmp_path: Path) -> None:
        """Build a dirty script with segments=null written straight to disk, bypassing save_script, to
        simulate legacy data.
        """
        script_dir = tmp_path / "projects" / "demo" / "scripts"
        script_dir.mkdir(parents=True, exist_ok=True)
        (script_dir / "episode_1.json").write_text(
            '{"episode": 1, "title": "x", "content_mode": "narration", "segments": null, '
            '"novel": {"title": "n", "chapter": "c"}, "summary": ""}',
            encoding="utf-8",
        )

    def _seed_corrupted_null_video_units(self, tmp_path: Path) -> None:
        """Build a dirty reference-mode script with video_units=null and sensible prior metadata (simulating
        the state before the data was corrupted), to verify that asset write-back on dirty data does not
        rewrite existing metadata.
        """
        script_dir = tmp_path / "projects" / "demo" / "scripts"
        script_dir.mkdir(parents=True, exist_ok=True)
        (script_dir / "episode_1.json").write_text(
            '{"episode": 1, "title": "x", "content_mode": "narration", '
            '"generation_mode": "reference_video", "video_units": null, '
            '"novel": {"title": "n", "chapter": "c"}, "summary": "", '
            '"metadata": {"created_at": "2024-01-01T00:00:00+00:00", "status": "draft", '
            '"updated_at": "2024-01-01T00:00:00+00:00", "total_scenes": 5, "estimated_duration_seconds": 40}}',
            encoding="utf-8",
        )

    def test_update_scene_asset_fails_loud_on_corrupted_list_key(self, tmp_path: Path):
        """`update_scene_asset` must fail loudly (raise ScriptEditError) on `segments: null`: a silent no-op
        would make the worker think the write-back succeeded while the data is actually lost. The worker
        layer should catch this error and mark the task failed, so ops see "data corrupted" rather than
        "succeeded but empty".
        """
        pm = _pm(tmp_path)
        self._seed_corrupted_null_segments(pm, tmp_path)
        with pytest.raises(ScriptEditError, match="must be a list"):
            pm.update_scene_asset("demo", "episode_1.json", "E1S01", "storyboard_image", "x.png")

    def test_batch_update_scene_assets_fails_loud_on_corrupted_list_key(self, tmp_path: Path):
        """`batch_update_scene_assets` must fail loudly on `segments: null`; a silent no-op does more harm
        in the batch case: the N clips the worker wrote are all dropped, SSE still broadcasts "all
        updated", and the UI stays pending forever.
        """
        pm = _pm(tmp_path)
        self._seed_corrupted_null_segments(pm, tmp_path)
        with pytest.raises(ScriptEditError, match="must be a list"):
            pm.batch_update_scene_assets("demo", "episode_1.json", [("E1S01", "video_clip", "videos/E1S01.mp4")])

    def test_writeback_preserves_old_metadata_on_corrupted_list_key(self, tmp_path: Path):
        """The asset write-back hot path does not rewrite existing metadata in reference mode with
        `video_units: null`: stats keys left on existing scripts are kept as-is and only updated_at is
        refreshed. Dirty data is "not made worse": the write side does not take the chance to rewrite
        content it cannot understand.
        """
        pm = _pm(tmp_path)
        self._seed_corrupted_null_video_units(tmp_path)

        with pm.locked_script("demo", "episode_1.json", validate=False) as script:
            script["generated_assets_demo"] = "anything"

        saved = pm.load_script("demo", "episode_1.json")
        assert saved["metadata"]["total_scenes"] == 5
        assert saved["metadata"]["estimated_duration_seconds"] == 40
        assert saved.get("generated_assets_demo") == "anything"

    def test_get_pending_scenes_warns_and_returns_empty_on_corrupted_list_key(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        """The read path (get_pending_scenes) does not block UI rendering on dirty data: it returns [] and
        emits an observable warning log, so ops get a signal to repair by hand and the degradation does
        not become invisible.
        """
        pm = _pm(tmp_path)
        self._seed_corrupted_null_segments(pm, tmp_path)
        with caplog.at_level(logging.WARNING, logger="lib.project.project_manager"):
            result = pm.get_pending_scenes("demo", "episode_1.json", "storyboard_image")
        assert result == []
        assert any("segments" in rec.message and "corrupted" in rec.message for rec in caplog.records)

    def test_get_scenes_needing_storyboard_warns_and_returns_empty_on_corrupted_list_key(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        """Same as above: get_scenes_needing_storyboard also warns + [] on dirty data."""
        pm = _pm(tmp_path)
        self._seed_corrupted_null_segments(pm, tmp_path)
        with caplog.at_level(logging.WARNING, logger="lib.project.project_manager"):
            result = pm.get_scenes_needing_storyboard("demo", "episode_1.json")
        assert result == []
        assert any("segments" in rec.message and "corrupted" in rec.message for rec in caplog.records)

    def test_get_pending_scenes_handles_item_without_generated_assets(self, tmp_path: Path):
        """Read-side tolerance: when an item in the list lacks the generated_assets field (structurally
        dirty data but the list itself is intact) it should not raise KeyError and counts as pending as
        "not generated"; aligned with the tolerance of get_scenes_needing_storyboard.
        """
        pm = _pm(tmp_path)
        # Written straight to disk: segments is a valid list, but an item inside lacks generated_assets
        script_dir = tmp_path / "projects" / "demo" / "scripts"
        script_dir.mkdir(parents=True, exist_ok=True)
        (script_dir / "episode_1.json").write_text(
            '{"episode": 1, "title": "x", "content_mode": "narration", '
            '"segments": [{"segment_id": "E1S01", "duration_seconds": 4}], '
            '"novel": {"title": "n", "chapter": "c"}, "summary": ""}',
            encoding="utf-8",
        )
        result = pm.get_pending_scenes("demo", "episode_1.json", "storyboard_image")
        assert len(result) == 1
        assert result[0]["segment_id"] == "E1S01"

    def test_reference_video_read_helpers_return_units(self, tmp_path: Path):
        """In reference mode get_pending_scenes / get_scenes_needing_storyboard must return pending items
        from video_units; the old `_script_items_shape` fell through to the drama fallback in reference
        mode and read the "scenes" key, which reference scripts lack, silently returning [] and the UI
        showing "nothing pending". Fixed by switching to resolve_items, which distinguishes all three
        modes.
        """
        pm = _pm(tmp_path)
        pm.save_script("demo", _reference_script(), "episode_1.json")

        pending = pm.get_pending_scenes("demo", "episode_1.json", "storyboard_image")
        assert [item["unit_id"] for item in pending] == ["E1U1", "E1U2"]

        needing = pm.get_scenes_needing_storyboard("demo", "episode_1.json")
        assert [item["unit_id"] for item in needing] == ["E1U1", "E1U2"]

    def test_reference_video_update_scene_asset_writes_unit(self, tmp_path: Path):
        """In reference mode update_scene_asset must write assets back to video_units indexed by unit_id;
        the old helper read the "scenes" key in reference mode and found no unit_id, and
        """
        pm = _pm(tmp_path)
        pm.save_script("demo", _reference_script(), "episode_1.json")

        pm.update_scene_asset("demo", "episode_1.json", "E1U1", "storyboard_image", "storyboards/E1U1.png")

        saved = pm.load_script("demo", "episode_1.json")
        assert saved["video_units"][0]["generated_assets"]["storyboard_image"] == "storyboards/E1U1.png"

    @pytest.mark.parametrize(
        "assets_json",
        ["null", '"corrupted"', "[]"],
        ids=["null", "string", "list"],
    )
    def test_get_pending_scenes_handles_non_dict_generated_assets(self, tmp_path: Path, assets_json: str):
        """Read-side tolerance: when item.generated_assets exists but is null / a string / not a dict, do
        not raise AttributeError; count it as pending as "not generated". `item.get("generated_assets",
        {}).get(...)` only guards a missing key, and None / non-dict still crash; an isinstance check is
        required, mirroring the write side's update_scene_asset.
        """
        pm = _pm(tmp_path)
        script_dir = tmp_path / "projects" / "demo" / "scripts"
        script_dir.mkdir(parents=True, exist_ok=True)
        (script_dir / "episode_1.json").write_text(
            '{"episode": 1, "title": "x", "content_mode": "narration", '
            f'"segments": [{{"segment_id": "E1S01", "duration_seconds": 4, "generated_assets": {assets_json}}}], '
            '"novel": {"title": "n", "chapter": "c"}, "summary": ""}',
            encoding="utf-8",
        )
        result = pm.get_pending_scenes("demo", "episode_1.json", "storyboard_image")
        assert len(result) == 1
        result2 = pm.get_scenes_needing_storyboard("demo", "episode_1.json")
        assert len(result2) == 1

    def _seed_non_dict_element(self, tmp_path: Path) -> None:
        """Write a dirty script to disk with a valid list mixed with a non-dict element ("foo"), simulating
        hand-edited/corrupted data.
        """
        script_dir = tmp_path / "projects" / "demo" / "scripts"
        script_dir.mkdir(parents=True, exist_ok=True)
        (script_dir / "episode_1.json").write_text(
            '{"episode": 1, "title": "x", "content_mode": "narration", '
            '"segments": ["foo", {"segment_id": "E1S01", "duration_seconds": 4}], '
            '"novel": {"title": "n", "chapter": "c"}, "summary": ""}',
            encoding="utf-8",
        )

    def test_read_helpers_skip_non_dict_items(self, tmp_path: Path):
        """Read side: when the array mixes in a non-dict element ("foo"), skip it and return only valid dict
        items, without raising AttributeError. Consistent with the isinstance filter of
        script_editor.new_item_ids.
        """
        pm = _pm(tmp_path)
        self._seed_non_dict_element(tmp_path)
        pending = pm.get_pending_scenes("demo", "episode_1.json", "storyboard_image")
        assert [item["segment_id"] for item in pending] == ["E1S01"]
        needing = pm.get_scenes_needing_storyboard("demo", "episode_1.json")
        assert [item["segment_id"] for item in needing] == ["E1S01"]

    def test_update_scene_asset_writes_with_non_dict_sibling(self, tmp_path: Path):
        """Write side update_scene_asset: non-dict sibling elements are skipped, valid ids are written back
        normally, no AttributeError.
        """
        pm = _pm(tmp_path)
        self._seed_non_dict_element(tmp_path)
        pm.update_scene_asset("demo", "episode_1.json", "E1S01", "storyboard_image", "storyboards/E1S01.png")
        saved = pm.load_script("demo", "episode_1.json")
        target = next(s for s in saved["segments"] if isinstance(s, dict) and s.get("segment_id") == "E1S01")
        assert target["generated_assets"]["storyboard_image"] == "storyboards/E1S01.png"

    def test_batch_update_scene_assets_writes_with_non_dict_sibling(self, tmp_path: Path):
        """Batch write: non-dict sibling elements are filtered out, valid ids are written back successfully,
        no AttributeError.
        """
        pm = _pm(tmp_path)
        self._seed_non_dict_element(tmp_path)
        pm.batch_update_scene_assets("demo", "episode_1.json", [("E1S01", "video_clip", "videos/E1S01.mp4")])
        saved = pm.load_script("demo", "episode_1.json")
        target = next(s for s in saved["segments"] if isinstance(s, dict) and s.get("segment_id") == "E1S01")
        assert target["generated_assets"]["video_clip"] == "videos/E1S01.mp4"

    def test_batch_update_scene_assets_missing_id_fails_loud_with_non_dict_sibling(self, tmp_path: Path):
        """Hitting a nonexistent id still fails loudly (KeyError): after filtering, non-dict elements are
        not mistaken for an id match.
        """
        pm = _pm(tmp_path)
        self._seed_non_dict_element(tmp_path)
        with pytest.raises(KeyError):
            pm.batch_update_scene_assets("demo", "episode_1.json", [("E1S99", "video_clip", "videos/x.mp4")])
