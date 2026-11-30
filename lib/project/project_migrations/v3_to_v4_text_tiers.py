"""v3->v4 migration: old task-level text backend keys -> task tier keys (docs/adr/0051).

Mapping: text_backend_script -> text_backend_complex; text_backend_overview / text_backend_style ->
text_backend_simple; when both have values, take style's (style tasks need vision; the reverse would move style
analysis to a model that may not support image input). Old keys are deleted after migration.
"""

from __future__ import annotations

from pathlib import Path

from lib.infra.json_io import atomic_write_json, load_json

_LEGACY_TEXT_TASK_KEYS = ("text_backend_script", "text_backend_overview", "text_backend_style")


def _clean_str(value: object) -> str | None:
    """Non-empty strings are returned as-is; anything else (missing / null / empty string / non-string dirty values) counts
    as unset.
    """
    if isinstance(value, str) and value.strip():
        return value
    return None


def migrate_project_dict(project: dict) -> dict:
    """Pure function: convert a v3-shaped project dict into the v4 shape. Idempotent.

    Tier keys that already have values aren't overwritten (so a retry doesn't revert newer values the user set later).
    Doesn't change schema_version (written when the file-level migrate commits).
    """
    data = dict(project)

    script = _clean_str(data.get("text_backend_script"))
    if script and not _clean_str(data.get("text_backend_complex")):
        data["text_backend_complex"] = script

    simple = _clean_str(data.get("text_backend_style")) or _clean_str(data.get("text_backend_overview"))
    if simple and not _clean_str(data.get("text_backend_simple")):
        data["text_backend_simple"] = simple

    for key in _LEGACY_TEXT_TASK_KEYS:
        data.pop(key, None)

    return data


def migrate_v3_to_v4(project_dir: Path) -> None:
    """v3->v4 file-level migration. A single atomic write, crash-retryable (either old value or new value, no half state)."""
    pj = project_dir / "project.json"
    if not pj.exists():
        return
    data = load_json(pj)
    # int-normalize the same way as the runner's version read: historical project.json may store a string version number
    if int(data.get("schema_version") or 0) >= 4:
        return
    migrated = migrate_project_dict(data)
    migrated["schema_version"] = 4
    atomic_write_json(pj, migrated)
