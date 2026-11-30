"""Tests for emit_generation_success_batch."""

import pytest

from lib.project.asset_derivatives import DERIVATIVE_TASK_TYPE
from server.services.tasks import generation_tasks
from tests.fakes import use_project_manager
from tests.integration.server.services.tasks.generation_tasks_support import (
    _FakePM,
)


class TestGenerationTasks:
    def test_emit_success_batch_includes_fingerprints(self, monkeypatch, tmp_path):
        """The generation success event should carry asset_fingerprints"""
        captured = []
        monkeypatch.setattr(
            generation_tasks,
            "emit_project_change_batch",
            lambda project_name, changes: captured.append(changes),
        )

        project_path = tmp_path / "demo"
        project_path.mkdir()
        (project_path / "storyboards").mkdir()
        sb = project_path / "storyboards" / "scene_E1S01.png"
        sb.write_bytes(b"img")

        fake_pm = _FakePM(project_path)
        use_project_manager(monkeypatch, fake_pm)

        generation_tasks.emit_generation_success_batch(
            task_type="storyboard",
            project_name="demo",
            resource_id="E1S01",
            payload={"script_file": "ep01.json"},
        )

        assert len(captured) == 1
        change = captured[0][0]
        assert "asset_fingerprints" in change
        assert "storyboards/scene_E1S01.png" in change["asset_fingerprints"]
        assert isinstance(change["asset_fingerprints"]["storyboards/scene_E1S01.png"], int)

    def test_emit_success_batch_includes_derivative_sheet_fingerprint(self, monkeypatch, tmp_path):
        """The completion event of a derivative sheet carries that image's fingerprint: the frontend cache-busts with it,
        so the overlay does not stay on the old image.
        """
        captured = []
        monkeypatch.setattr(
            generation_tasks,
            "emit_project_change_batch",
            lambda project_name, changes: captured.append(changes),
        )

        project_path = tmp_path / "demo"
        sheet = project_path / "characters" / "derivatives" / "阿岚" / "战斗装.png"
        sheet.parent.mkdir(parents=True)
        sheet.write_bytes(b"img")
        use_project_manager(monkeypatch, _FakePM(project_path))

        generation_tasks.emit_generation_success_batch(
            task_type=DERIVATIVE_TASK_TYPE,
            project_name="demo",
            resource_id="阿岚/战斗装",
            payload={},
        )

        assert len(captured) == 1
        change = captured[0][0]
        assert change["entity_id"] == "阿岚/战斗装"
        fingerprints = change["asset_fingerprints"]
        assert isinstance(fingerprints["characters/derivatives/阿岚/战斗装.png"], int)

    @pytest.mark.parametrize(
        ("task_type", "expected_label_key", "expected_label"),
        [
            pytest.param("grid", "grid", "多宫格分镜「E1G01」", id="grid"),
            pytest.param("grid_split", "grid_split", "多宫格分镜「E1G01」切分", id="grid-split"),
            pytest.param("voice_sample", "voice_sample", "「E1G01」试听样本", id="voice-sample"),
            pytest.param("character", "asset_image_character", "角色「E1G01」资产图", id="character-sheet"),
            pytest.param("prop", "asset_image_prop", "道具「E1G01」资产图", id="prop-sheet"),
            pytest.param(
                DERIVATIVE_TASK_TYPE,
                "asset_image_character_derivative",
                "角色衍生「E1G01」资产图",
                id="character-derivative-sheet",
            ),
        ],
    )
    def test_emit_success_batch_carries_label_key_and_params(
        self, monkeypatch, tmp_path, task_type, expected_label_key, expected_label
    ):
        """The completion event carries a stable label_key and params so the UI can phrase it in the user's language;
        label is only the default-language fallback.
        """
        captured = []
        monkeypatch.setattr(
            generation_tasks,
            "emit_project_change_batch",
            lambda project_name, changes: captured.append(changes),
        )

        project_path = tmp_path / "demo"
        project_path.mkdir()
        use_project_manager(monkeypatch, _FakePM(project_path))

        generation_tasks.emit_generation_success_batch(
            task_type=task_type,
            project_name="demo",
            resource_id="E1G01",
            payload={},
        )

        assert len(captured) == 1
        change = captured[0][0]
        assert change["label_key"] == expected_label_key
        assert change["label_params"] == {"id": "E1G01"}
        assert change["label"] == expected_label

    @pytest.mark.parametrize(
        ("script", "expected_entity_type", "expected_label"),
        [
            pytest.param(
                {"content_mode": "drama", "scenes": [{"scene_id": "E1S01"}]},
                "drama_scene",
                "分镜「E1S01」",
                id="drama-scenes",
            ),
            pytest.param(
                {"content_mode": "ad", "shots": [{"shot_id": "E1S01"}]},
                "shot",
                "分镜「E1S01」",
                id="ad-shots",
            ),
            pytest.param(
                {"content_mode": "narration", "segments": [{"segment_id": "E1S01"}]},
                "segment",
                "分镜「E1S01」",
                id="narration-segments",
            ),
        ],
    )
    def test_emit_success_batch_storyboard_entity_type_follows_skeleton(
        self, monkeypatch, tmp_path, script, expected_entity_type, expected_label
    ):
        """storyboard/video task completion notices follow the same rule as shot-level events: the entity type is
        resolved from the project's script skeleton, and the Chinese noun for all three shot skeletons is unified as
        "shot".
        """
        captured = []
        monkeypatch.setattr(
            generation_tasks,
            "emit_project_change_batch",
            lambda project_name, changes: captured.append(changes),
        )

        project_path = tmp_path / "demo"
        project_path.mkdir()
        fake_pm = _FakePM(project_path)
        fake_pm.script = script
        use_project_manager(monkeypatch, fake_pm)

        for task_type, action in (("storyboard", "storyboard_ready"), ("video", "video_ready")):
            captured.clear()
            generation_tasks.emit_generation_success_batch(
                task_type=task_type,
                project_name="demo",
                resource_id="E1S01",
                payload={"script_file": "ep01.json"},
            )
            assert len(captured) == 1
            change = captured[0][0]
            assert change["entity_type"] == expected_entity_type
            assert change["action"] == action
            assert change["label"] == expected_label

    def test_emit_success_batch_reference_video_entity_type_aligns_with_frontend(self, monkeypatch, tmp_path):
        """The entity_type of a reference-to-video task completion notice must be "reference_unit", known to the
        frontend union type (not "reference_video_unit", known only on this side), so the group title lands on
        "video unit" rather than the "content" fallback; entry text consistently uses "video unit", not changing
        with the skeleton noun.
        """
        captured = []
        monkeypatch.setattr(
            generation_tasks,
            "emit_project_change_batch",
            lambda project_name, changes: captured.append(changes),
        )

        project_path = tmp_path / "demo"
        project_path.mkdir()
        fake_pm = _FakePM(project_path)
        fake_pm.script = {"content_mode": "narration", "video_units": [{"unit_id": "U01"}]}
        use_project_manager(monkeypatch, fake_pm)

        generation_tasks.emit_generation_success_batch(
            task_type="reference_video",
            project_name="demo",
            resource_id="U01",
            payload={"script_file": "ep01.json"},
        )

        assert len(captured) == 1
        change = captured[0][0]
        assert change["entity_type"] == "reference_unit"
        assert change["action"] == "reference_video_ready"
        assert change["label_key"] == "skeleton_video_units"
        assert change["label"] == "视频单元「U01」"

    def test_emit_success_batch_reference_video_ad_entity_type_not_shot(self, monkeypatch, tmp_path):
        """The ad script skeleton is always shots[]; the video_unit index derived by the reference_video path lives in
        the same script JSON as shots - resolve_script_kind's data-shape check would fall back to
        content_mode==ad->shots because the shots key is still there, which does not match the video_unit resource
        the task actually corresponds to, so it must be resolved fixedly and not drift to "shot" with the skeleton
        check.
        """
        captured = []
        monkeypatch.setattr(
            generation_tasks,
            "emit_project_change_batch",
            lambda project_name, changes: captured.append(changes),
        )

        project_path = tmp_path / "demo"
        project_path.mkdir()
        fake_pm = _FakePM(project_path)
        fake_pm.script = {
            "content_mode": "ad",
            "shots": [{"shot_id": "E1S01"}],
            "video_units": [{"unit_id": "U01", "shot_ids": ["E1S01"]}],
        }
        use_project_manager(monkeypatch, fake_pm)

        generation_tasks.emit_generation_success_batch(
            task_type="reference_video",
            project_name="demo",
            resource_id="U01",
            payload={"script_file": "episode_1.json"},
        )

        assert len(captured) == 1
        change = captured[0][0]
        assert change["entity_type"] == "reference_unit"
        assert change["action"] == "reference_video_ready"
        assert change["label_key"] == "skeleton_video_units"
        assert change["label"] == "视频单元「U01」"

    def test_emit_success_batch_reference_video_tts_entity_type_not_shot(self, monkeypatch, tmp_path):
        """TTS tasks share the project generation mode with video tasks; the mixed skeleton of ad reference-to-video
        must not file unit events under shot.
        """
        captured = []
        monkeypatch.setattr(
            generation_tasks,
            "emit_project_change_batch",
            lambda project_name, changes: captured.append(changes),
        )

        project_path = tmp_path / "demo"
        project_path.mkdir()
        fake_pm = _FakePM(project_path)
        fake_pm.project.update(content_mode="ad", generation_mode="reference_video")
        fake_pm.script = {
            "content_mode": "ad",
            "shots": [{"shot_id": "E1S01"}],
            "video_units": [{"unit_id": "E1U01"}],
        }
        use_project_manager(monkeypatch, fake_pm)

        generation_tasks.emit_generation_success_batch(
            task_type="tts",
            project_name="demo",
            resource_id="E1U01",
            payload={"script_file": "episode_1.json"},
        )

        assert len(captured) == 1
        change = captured[0][0]
        assert change["entity_type"] == "reference_unit"
        assert change["action"] == "tts_ready"
        assert change["label_key"] == "narration_audio"
        assert change["label"] == "旁白配音「E1U01」"

    def test_emit_success_batch_falls_back_to_segments_when_script_load_fails(self, monkeypatch, tmp_path):
        """When the skeleton check cannot get the script (script missing/corrupt), fall back to segments/"shot" so
        sending the notice is not interrupted.
        """
        captured = []
        monkeypatch.setattr(
            generation_tasks,
            "emit_project_change_batch",
            lambda project_name, changes: captured.append(changes),
        )

        project_path = tmp_path / "demo"
        project_path.mkdir()
        fake_pm = _FakePM(project_path)

        def _raise_load_script(project_name, script_file):
            raise FileNotFoundError(script_file)

        fake_pm.load_script = _raise_load_script
        use_project_manager(monkeypatch, fake_pm)

        generation_tasks.emit_generation_success_batch(
            task_type="storyboard",
            project_name="demo",
            resource_id="E1S01",
            payload={"script_file": "missing.json"},
        )

        assert len(captured) == 1
        change = captured[0][0]
        assert change["entity_type"] == "segment"
        assert change["label"] == "分镜「E1S01」"

    def test_emit_success_batch_falls_back_to_segments_when_script_not_a_dict(self, monkeypatch, tmp_path):
        """When the script file content is corrupted into a non-dict (e.g. a top-level array), fall back to
        segments/"shot" so the .get() call inside resolve_script_kind does not raise AttributeError and interrupt
        sending the notice.
        """
        captured = []
        monkeypatch.setattr(
            generation_tasks,
            "emit_project_change_batch",
            lambda project_name, changes: captured.append(changes),
        )

        project_path = tmp_path / "demo"
        project_path.mkdir()
        fake_pm = _FakePM(project_path)
        fake_pm.script = ["not", "a", "dict"]
        use_project_manager(monkeypatch, fake_pm)

        generation_tasks.emit_generation_success_batch(
            task_type="storyboard",
            project_name="demo",
            resource_id="E1S01",
            payload={"script_file": "corrupted.json"},
        )

        assert len(captured) == 1
        change = captured[0][0]
        assert change["entity_type"] == "segment"
        assert change["label"] == "分镜「E1S01」"

    def test_emit_success_batch_attaches_script_file_and_episode(self, monkeypatch, tmp_path):
        """Skeleton-driven completion events must attach script_file and episode (for episode-scoped consumers) -
        locking this attachment down so future emit changes do not silently drop the fields.
        """
        captured = []
        monkeypatch.setattr(
            generation_tasks,
            "emit_project_change_batch",
            lambda project_name, changes: captured.append(changes),
        )

        project_path = tmp_path / "demo"
        project_path.mkdir()
        fake_pm = _FakePM(project_path)
        fake_pm.script = {"content_mode": "narration", "episode": 3, "segments": [{"segment_id": "E3S01"}]}
        use_project_manager(monkeypatch, fake_pm)

        for task_type in ("storyboard", "video", "reference_video"):
            captured.clear()
            generation_tasks.emit_generation_success_batch(
                task_type=task_type,
                project_name="demo",
                resource_id="E3S01",
                payload={"script_file": "ep03.json"},
            )
            assert len(captured) == 1
            change = captured[0][0]
            assert change["script_file"] == "ep03.json"
            assert change["episode"] == 3
