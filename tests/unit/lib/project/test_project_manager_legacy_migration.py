"""Test that project.video_model_settings[model].resolution is migrated automatically when model_settings is
written.
"""

import json

import pytest

from lib.project.project_manager import ProjectManager


@pytest.fixture
def pm_tmp(tmp_path):
    pm = ProjectManager(tmp_path)
    (pm.projects_dir / "demo").mkdir()
    (pm.projects_dir / "demo" / "project.json").write_text(
        json.dumps(
            {
                "video_model_settings": {"veo-3.1": {"resolution": "1080p"}},
            }
        )
    )
    return pm, pm.projects_dir


def test_writing_model_settings_migrates_legacy(pm_tmp):
    pm, root = pm_tmp
    project = json.loads((root / "demo" / "project.json").read_text())
    project["model_settings"] = {"gemini-aistudio/veo-3.1": {"resolution": "720p"}}
    pm.save_project("demo", project)

    saved = json.loads((root / "demo" / "project.json").read_text())
    assert saved.get("video_model_settings", {}).get("veo-3.1") in (None, {})
    assert saved["model_settings"]["gemini-aistudio/veo-3.1"]["resolution"] == "720p"


def test_save_without_model_settings_preserves_legacy(pm_tmp):
    """If this save does not change model_settings, the legacy field is kept (the read path stays
    compatible).
    """
    pm, root = pm_tmp
    project = json.loads((root / "demo" / "project.json").read_text())
    project["title"] = "hello"
    pm.save_project("demo", project)

    saved = json.loads((root / "demo" / "project.json").read_text())
    assert saved["video_model_settings"]["veo-3.1"]["resolution"] == "1080p"


def test_writing_model_settings_for_different_model_preserves_unrelated_legacy(pm_tmp):
    """Migration only affects the matched model_id; unmatched legacy entries are kept."""
    pm, root = pm_tmp
    project = json.loads((root / "demo" / "project.json").read_text())
    project["video_model_settings"]["some-other-model"] = {"resolution": "480p"}
    project["model_settings"] = {"gemini-aistudio/veo-3.1": {"resolution": "720p"}}
    pm.save_project("demo", project)

    saved = json.loads((root / "demo" / "project.json").read_text())
    assert saved.get("video_model_settings", {}).get("veo-3.1") in (None, {})
    assert saved["video_model_settings"]["some-other-model"]["resolution"] == "480p"


def test_legacy_dict_cleared_when_all_entries_migrated(pm_tmp):
    """When the legacy dict is completely empty the whole field is deleted (clean)."""
    pm, root = pm_tmp
    project = json.loads((root / "demo" / "project.json").read_text())
    project["model_settings"] = {"gemini-aistudio/veo-3.1": {"resolution": "720p"}}
    pm.save_project("demo", project)

    saved = json.loads((root / "demo" / "project.json").read_text())
    assert "video_model_settings" not in saved


def test_empty_resolution_in_new_does_not_migrate_legacy(pm_tmp):
    """A resolution of empty string/None in the new model_settings counts as unconfigured and does not
    trigger migration.
    """
    pm, root = pm_tmp
    project = json.loads((root / "demo" / "project.json").read_text())
    project["model_settings"] = {"gemini-aistudio/veo-3.1": {"resolution": ""}}
    pm.save_project("demo", project)

    saved = json.loads((root / "demo" / "project.json").read_text())
    assert saved["video_model_settings"]["veo-3.1"]["resolution"] == "1080p"
