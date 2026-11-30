"""v10->v11 migration: back-fill the project-level character voice binding method; existing projects' behavior
unchanged.

The value is derived as "any character has ``reference_audio`` set -> ``reference_audio``, otherwise ``prompt``":
projects that gave characters reference audio delivered their final cuts with the reference audio passed through
directly, and back-filling the default option would silently switch the voice basis on the next generation. Both
branches faithfully keep the project's pre-migration delivery basis.

Only changes one field in ``project.json``, not scripts, drafts or the artifact manifest: the binding method only
affects the next render and artifact currency judgment, and doesn't change the identity of any artifact on disk.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from lib.infra.json_io import atomic_write_json, load_json
from lib.speech.character_voice import DEFAULT_CHARACTER_VOICE_BINDING, PROJECT_FIELD, VALID_CHARACTER_VOICE_BINDINGS

_TARGET_VERSION = 11


def _any_character_has_reference_audio(project: dict[str, Any]) -> bool:
    """Whether any character in the project has reference audio set.

    project.json is a plain-text file, and the character bucket and entries may be hand-edited into non-dicts;
    unparseable shapes always count as "not set", consistent with the pre-migration read side's handling of the same
    dirty values (an unreadable ``reference_audio`` couldn't attach audio anyway).
    """
    characters = project.get("characters")
    if not isinstance(characters, dict):
        return False
    for entry in characters.values():
        if isinstance(entry, dict) and isinstance(entry.get("reference_audio"), str) and entry["reference_audio"]:
            return True
    return False


def migrate_project_dict(project: dict[str, Any]) -> dict[str, Any]:
    """Pure function: convert a v10-shaped project dict into the v11 shape. Idempotent.

    Projects already carrying a valid value are kept as-is (including those where the field was written by hand
    beforehand); doesn't change schema_version (written when the file-level migrate commits).
    """
    data = dict(project)
    existing = data.get(PROJECT_FIELD)
    if isinstance(existing, str) and existing in VALID_CHARACTER_VOICE_BINDINGS:
        return data
    data[PROJECT_FIELD] = (
        "reference_audio" if _any_character_has_reference_audio(data) else DEFAULT_CHARACTER_VOICE_BINDING
    )
    return data


def migrate_v10_to_v11(project_dir: Path) -> None:
    """v10->v11 file-level migration. A single atomic write, crash-retryable (either old value or new value, no half
    state).
    """
    pj = project_dir / "project.json"
    if not pj.exists():
        return
    data = load_json(pj)
    if not isinstance(data, dict):
        raise ValueError("project.json 必须是对象")
    # int-normalize the same way as the runner's version read: historical project.json may store a string version number
    if int(data.get("schema_version") or 0) >= _TARGET_VERSION:
        return
    migrated = migrate_project_dict(data)
    migrated["schema_version"] = _TARGET_VERSION
    atomic_write_json(pj, migrated)


__all__ = ["migrate_project_dict", "migrate_v10_to_v11"]
