"""Content review resolves the script by per-episode binding: when the bound file is absent, a file of
another episode at the canonical path is not taken as this episode's output.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from lib.script.script_review import (
    ForeignFormalScriptError,
    formal_script_filename,
    formal_script_overwrite,
    prompt_authoring_generated,
    review_status,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _project(binding: str) -> dict[str, Any]:
    return {
        "content_mode": "narration",
        "generation_mode": "standard",
        "episodes": [{"episode": 1, "script_file": binding}],
    }


def _project_dir(tmp_path: Path, *, canonical_holds: int | None, bound_present: bool) -> Path:
    project_dir = tmp_path / "demo"
    _write_json(project_dir / "drafts" / "episode_1" / "script_plan_segments.json", {"segments": [{"id": "E1S01"}]})
    if canonical_holds is not None:
        _write_json(project_dir / "scripts" / "episode_1.json", {"episode": canonical_holds, "segments": []})
    if bound_present:
        _write_json(project_dir / "scripts" / "custom.json", {"episode": 1, "segments": []})
    return project_dir


def test_absent_binding_is_not_grandfathered_by_the_file_at_the_canonical_path(tmp_path: Path) -> None:
    """A shape the migration skipped: the bound file is absent and the canonical path holds another
    episode's script; this episode has no output and must not be let through as confirmed.
    """

    project_dir = _project_dir(tmp_path, canonical_holds=2, bound_present=False)
    project = _project("scripts/custom.json")

    assert prompt_authoring_generated(project_dir, project, 1) is False
    assert review_status(project_dir, project, 1) == "pending_review"


def test_present_binding_counts_as_this_episodes_output(tmp_path: Path) -> None:
    project_dir = _project_dir(tmp_path, canonical_holds=None, bound_present=True)
    project = _project("scripts/custom.json")

    assert formal_script_filename(project_dir, project, 1) == "custom.json"
    assert prompt_authoring_generated(project_dir, project, 1) is True


def test_unbound_episode_still_falls_back_to_the_canonical_path(tmp_path: Path) -> None:
    project_dir = _project_dir(tmp_path, canonical_holds=1, bound_present=False)
    project: dict[str, Any] = {
        "content_mode": "narration",
        "generation_mode": "standard",
        "episodes": [{"episode": 1}],
    }

    assert prompt_authoring_generated(project_dir, project, 1) is True


def test_canonical_fallback_refuses_a_file_that_holds_another_episode(tmp_path: Path) -> None:
    """Bound file absent and another episode's script at the canonical path: this episode's final script
    cannot be resolved, and the overwrite list counts it as having no script.

    Falling back to that file would make content review rebuild the other episode's live script wholesale
    and bind this episode to it.
    """

    project_dir = _project_dir(tmp_path, canonical_holds=2, bound_present=False)
    project = _project("scripts/custom.json")

    with pytest.raises(ForeignFormalScriptError) as excinfo:
        formal_script_filename(project_dir, project, 1)
    assert (excinfo.value.episode, excinfo.value.filename) == (1, "episode_1.json")
    assert formal_script_overwrite(project_dir, project, 1) is None


def test_canonical_fallback_refuses_a_file_that_is_not_a_script_object(tmp_path: Path) -> None:
    """Same criterion as the ownership check before the v14->v15 rename: if it cannot be read as an object,
    there is no fallback either.
    """

    project_dir = _project_dir(tmp_path, canonical_holds=None, bound_present=False)
    (project_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (project_dir / "scripts" / "episode_1.json").write_text("[]", encoding="utf-8")
    project = _project("scripts/custom.json")

    with pytest.raises(ForeignFormalScriptError):
        formal_script_filename(project_dir, project, 1)


def test_canonical_fallback_refuses_a_boolean_episode(tmp_path: Path) -> None:
    """``episode`` inside the script is JSON ``true``: ``True == 1``, so comparing with ``!=`` would pass it
    off as episode 1 and allow the fallback.
    """

    project_dir = _project_dir(tmp_path, canonical_holds=None, bound_present=False)
    _write_json(project_dir / "scripts" / "episode_1.json", {"episode": True, "segments": []})
    project = _project("scripts/custom.json")

    with pytest.raises(ForeignFormalScriptError):
        formal_script_filename(project_dir, project, 1)


def test_canonical_fallback_stands_when_the_path_is_free_or_holds_this_episode(tmp_path: Path) -> None:
    """When the canonical path is free (the landing spot of a first write) or holds this episode's script,
    the fallback still applies.
    """

    free = _project_dir(tmp_path / "free", canonical_holds=None, bound_present=False)
    assert formal_script_filename(free, _project("scripts/custom.json"), 1) == "episode_1.json"

    mine = _project_dir(tmp_path / "mine", canonical_holds=1, bound_present=False)
    assert formal_script_filename(mine, _project("scripts/custom.json"), 1) == "episode_1.json"
