"""v8->v9: video units converge to "one body + planned duration".

Reference-to-video units previously stored their body split into ``shots[]`` and derived a separate
``references[]``. Both are results of machine splitting with no creator value (see ADR 0064); this migration
removes them:

- ``shots[*].text`` is joined back into ``text`` with newlines in array order. No segment prefixes are re-injected
  neither deleted nor changed. Existing durations still attached to shots are first absorbed to unit level
  (``lib.script.reference_video.duration_migration``); that step was previously done only lazily by the load chain,
  and ``shots`` no longer exists after this migration.
- Delete ``references[]``: reference images are instead resolved at execution time from ``@[name]`` in the body,
  in order of first mention.
- Delete ``migration_requires_content_replan``: it recorded evidence left by v6->v7 folding the shot structure;
  with the shot structure gone this provenance has nothing to point to; the ``needs_replan`` it implies is kept
  as-is, so problem units still block generation and still need replanning.

The same rewrite applies to episode scripts and script_plan drafts: a draft is the previous form of the same body,
and leaving it in the old shape would make the review gate unable to read its content. Drafts that can't be read
or rewritten are kept as-is, without refusing the whole project (ADR 0098). Units in scripts that can't be
converted or don't match the current unit model likewise don't refuse the whole project: they're marked for replan
and handled by replanning at runtime.

Write order follows this directory's convention: first a read-only pre-check of all files computing target
payloads; only after everything passes are backups created, then files atomically replaced one by one, finally the
``project.json`` version committed. The ``project.json`` backup is also created by this migration itself at that
commit boundary (the runner's ``_MIGRATORS_WITH_OWNED_BACKUP``), otherwise the runner would write a backup file
before the pre-check. If any script is corrupt, not a single byte of the project directory has been touched, and
the runner records a "needs repair" verdict on that basis.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from lib.episode.episode_paths import episode_drafts_dir
from lib.infra.json_io import atomic_write_json, load_json
from lib.infra.path_safety import safe_join
from lib.project.project_migration_failure import ProjectMigrationError
from lib.project.project_migrations.backups import ensure_versioned_backup
from lib.script.reference_video.duration_migration import migrate_unit_durations
from lib.script.script_models import ReferenceScriptPlanUnit, ReferenceVideoUnit

logger = logging.getLogger(__name__)

_TARGET_VERSION = 9

#: The two reference-to-video script plan draft names this step may encounter, in lookup order. Projects starting
#: below v8 were already renamed to ``script_plan_*`` up front in v7->v8; projects starting exactly at v8 didn't go
#: through that step, so their drafts are still v8's on-disk fact ``step1_*``. Both names are historical facts,
#: hard-coded in this step, not following current naming.
_REFERENCE_UNITS_FILENAMES = ("script_plan_reference_units.json", "step1_reference_units.json")


def _reference_units_draft_path(project_dir: Path, episode: int) -> Path:
    """Get the episode's on-disk script plan draft path; when neither name exists, return the preferred name (the read
    side treats it as nonexistent).
    """

    drafts_dir = episode_drafts_dir(project_dir, episode)
    for name in _REFERENCE_UNITS_FILENAMES:
        candidate = drafts_dir / name
        if candidate.exists():
            return candidate
    return drafts_dir / _REFERENCE_UNITS_FILENAMES[0]


def _unit_text(unit: dict[str, Any], location: str) -> str:
    """Join ``shots[*].text`` back into the unit body in order; units already in body form are returned as-is."""

    if "shots" not in unit:
        text = unit.get("text")
        if not isinstance(text, str):
            raise ValueError(f"{location} 既没有 shots 也没有字符串 text")
        return text
    shots = unit.get("shots")
    if not isinstance(shots, list):
        raise ValueError(f"{location}.shots 必须是数组")
    parts: list[str] = []
    for index, shot in enumerate(shots):
        if not isinstance(shot, dict):
            raise ValueError(f"{location}.shots[{index}] 必须是对象")
        text = shot.get("text")
        if text is not None and not isinstance(text, str):
            raise ValueError(f"{location}.shots[{index}].text 必须是字符串")
        parts.append(text or "")
    return "\n".join(parts)


def _convert_unit(unit: object, location: str) -> dict[str, Any]:
    """Mechanically rewrite one unit's shape: absorb shot durations, join the body back, remove ``shots`` and
    ``references``.
    """

    if not isinstance(unit, dict):
        raise ValueError(f"{location} 必须是对象")
    migrated = copy.deepcopy(unit)
    # Durations used to be on shots[*].duration and were previously absorbed only lazily by the load chain -- existing
    # data on disk may still have only shot durations. shots is deleted right below, so this is the last moment those
    # durations can be read; absorb first, then join the body.
    migrate_unit_durations([migrated])
    text = _unit_text(migrated, location)
    migrated.pop("shots", None)
    migrated.pop("references", None)
    # The old marker only served the shot structure; the needs_replan it implies is kept explicitly on the next line.
    if migrated.pop("migration_requires_content_replan", None) is True:
        migrated["needs_replan"] = True
    migrated["text"] = text
    return migrated


def _without_transition(unit: dict[str, Any]) -> dict[str, Any]:
    # Transitions are only removed from entries in v15->v16; the current model of the self-check no longer includes them.
    return {key: value for key, value in unit.items() if key != "transition_to_next"}


def _migrate_unit(unit: object, location: str, model: type[BaseModel]) -> dict[str, Any]:
    """Convert one unit and self-check it against the target model.

    Validation covers only the unit itself: this migration only changes unit shape, and validating the whole script
    would let one existing dirty field unrelated to shots (missing title and the like) judge the whole project "needs
    repair".
    """

    migrated = _convert_unit(unit, location)
    model.model_validate(_without_transition(migrated))
    return migrated


def _migrate_script_unit(unit: object, location: str) -> dict[str, Any]:
    """Convert one unit in a script; units that can't be converted or don't match the current unit model are marked for
    replan, without refusing the whole project.

    Units that can't be converted are left as-is; units that fail after conversion keep the converted result. Both are
    handled by replanning at runtime (ADR 0098).
    """

    if not isinstance(unit, dict):
        raise ValueError(f"{location} 必须是对象")
    try:
        migrated = _convert_unit(unit, location)
    except ValueError as exc:
        logger.warning("%s 无法转换，原样保留并标为待重新规划：%s", location, exc)
        kept = copy.deepcopy(unit)
        kept["needs_replan"] = True
        return kept
    try:
        ReferenceVideoUnit.model_validate(_without_transition(migrated))
    except ValidationError as exc:
        logger.warning("%s 不符合当前单元模型，标为待重新规划：%s", location, exc)
        migrated["needs_replan"] = True
        text = migrated.get("text")
        if isinstance(text, str) and not text.strip():
            # Units without body text are treated as empty shells pending replan: an empty shell's planned duration is 0.
            migrated["duration_seconds"] = 0
    return migrated


def migrate_reference_script(payload: dict[str, Any], *, location: str) -> dict[str, Any]:
    """Purely convert one reference-to-video episode script; scripts already in v9 shape are validated and returned as-is."""

    units = payload.get("video_units")
    if not isinstance(units, list):
        raise ValueError(f"{location}.video_units 必须是数组")
    migrated = copy.deepcopy(payload)
    migrated["video_units"] = [
        _migrate_script_unit(unit, f"{location}.video_units[{index}]") for index, unit in enumerate(units)
    ]
    return migrated


def migrate_reference_script_plan_draft(payload: dict[str, Any], *, location: str) -> dict[str, Any]:
    """Purely convert one script_plan draft; drafts already in v9 shape are validated and returned as-is."""

    units = payload.get("units")
    if not isinstance(units, list):
        raise ValueError(f"{location}.units 必须是数组")
    migrated = copy.deepcopy(payload)
    migrated["units"] = [
        _migrate_unit(unit, f"{location}.units[{index}]", ReferenceScriptPlanUnit) for index, unit in enumerate(units)
    ]
    return migrated


def _episode_entries(project_dir: Path, project: dict[str, Any]) -> list[tuple[Path, int]]:
    episodes = project.get("episodes")
    if not isinstance(episodes, list):
        raise ValueError("project.episodes 必须是数组")
    result: list[tuple[Path, int]] = []
    seen: set[Path] = set()
    for index, entry in enumerate(episodes):
        if not isinstance(entry, dict):
            raise ValueError(f"project.episodes[{index}] 必须是对象")
        episode = entry.get("episode")
        script_file = entry.get("script_file")
        if not isinstance(episode, int) or isinstance(episode, bool) or episode <= 0:
            raise ValueError(f"project.episodes[{index}].episode 必须是正整数")
        if not isinstance(script_file, str) or not script_file:
            raise ValueError(f"project.episodes[{index}].script_file 必须是非空字符串")
        path = safe_join(project_dir, script_file)
        if path in seen:
            raise ValueError(f"多个 episode 指向同一剧本文件: {script_file}")
        seen.add(path)
        result.append((path, episode))
    return result


def _readable_file(path: Path, label: str) -> dict[str, Any] | None:
    if path.is_symlink():
        raise ValueError(f"{label} 不是普通文件")
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError(f"{label} 不是普通文件")
    payload = load_json(path)
    if not isinstance(payload, dict):
        raise ValueError(f"{label} 必须是对象")
    return payload


@contextmanager
def _located(episode: int, file: str) -> Generator[None]:
    """Turn a structural violation raised by the pre-check into a migration error with location facts.

    The "needs repair" verdict navigates the user and the Agent by ``(episode, file)``; the message text alone can't
    locate the episode and file.
    """

    try:
        yield
    except ProjectMigrationError:
        raise
    except ValueError as exc:
        raise ProjectMigrationError(str(exc), episode=episode, file=file) from exc


def migrate_v8_to_v9(project_dir: Path) -> None:
    """Single entry point shared by the startup scan and archive import (called via ``migrate_project_dir``)."""

    project_dir = Path(project_dir)
    project_file = project_dir / "project.json"
    if not project_file.is_file():
        return
    project = load_json(project_file)
    if not isinstance(project, dict):
        raise ValueError("project.json 必须是对象")
    if int(project.get("schema_version") or 0) >= _TARGET_VERSION:
        return

    plans: list[tuple[Path, dict[str, Any]]] = []
    if project.get("generation_mode") == "reference_video":
        for script_path, episode in _episode_entries(project_dir, project):
            label = script_path.name
            with _located(episode, label):
                payload = _readable_file(script_path, f"剧本 {label}")
                if payload is not None:
                    plans.append((script_path, migrate_reference_script(payload, location=f"剧本 {label}")))

            draft_path = _reference_units_draft_path(project_dir, episode)
            draft_label = f"第 {episode} 集 {draft_path.name}"
            try:
                draft = _readable_file(draft_path, draft_label)
                if draft is not None:
                    plans.append((draft_path, migrate_reference_script_plan_draft(draft, location=draft_label)))
            except (OSError, ValueError) as exc:
                # Corrupt or unopenable script plan drafts are kept as-is and not rewritten, without refusing the whole project
                # (ADR 0098 narrows ADR 0064).
                logger.warning("第 %s 集脚本规划草稿无法迁移，原样保留：%s（%s）", episode, draft_path, exc)

    # Backups are created only after all pre-checks succeed; all files (including project.json) are backed up before
    # replacing begins.
    for path, _payload in [*plans, (project_file, project)]:
        ensure_versioned_backup(path, 8)
    for path, payload in plans:
        atomic_write_json(path, payload)

    migrated_project = copy.deepcopy(project)
    migrated_project["schema_version"] = _TARGET_VERSION
    atomic_write_json(project_file, migrated_project)


__all__ = ["migrate_reference_script", "migrate_reference_script_plan_draft", "migrate_v8_to_v9"]
