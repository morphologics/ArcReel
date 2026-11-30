"""v14->v15 migration: the final script becomes the episode's only content truth, and the script plan's entry
fingerprints and incremental merge are retired accordingly (ADR 0080).

Existing projects are absorbed into the new mechanism's shape in this step:

- **Episode binding**: ``script_file`` only accepts bindings literally equal to the episode's canonical script
  ``scripts/episode_N.json``. Non-canonical bindings and duplicate episode numbers written by old versions are
  normalized to canonical shape before this step by the legacy shape normalization on the chain
  (:mod:`lib.project.project_migrations.legacy_shapes`); this step still refuses the two shapes that slipped
  through before writing, with the verdict naming the episode number and binding. Episodes without a binding are
  handled by the canonical path.
- **Fingerprint fields**: ``script_plan_entry_revision`` on script entries and ``script_plan_revision`` in script
  metadata are deleted.
- **Confirmed episodes without a final script yet**: the confirmed script plan is converted as a whole into a final
  script (all entries pending authoring), the same projection as content review
  (``lib.script.script_document.build_materialized_script``). Episodes that can't be projected or fail structural
  validation aren't converted and go into the migration report.
- **Episodes with a final script**: shots (segments / scenes / shots) whose visual layer is empty on both sides get
  the pending-authoring mark; drama shots missing ``scene_description`` are back-filled from the script plan;
  reference-to-video units missing ``source_text`` are filled from the script plan, left empty if unavailable.
- **Grandfathered episodes** (final script, script plan, no confirmation record): the current plan fingerprint is
  recorded as the confirmation baseline, so rerunning the script plan afterwards returns to pending confirmation.
  Episodes stale in the ledger aren't recorded: their confirmation must come from the first confirmation after
  replanning.
- **Script manifest registration**: since v3 the script basis doesn't take the script plan as input. Registrations
  that were current before the rewrite (v2 digests computed from the current plan, or digests without plan basis)
  are rewritten to v3 registrations; already stale ones are kept as-is; newly converted scripts and previously
  unregistered present scripts are registered under v3.

Ad projects have no script plan; this step only bumps the version number. Commit order is scripts -> manifest ->
``project.json``: after a mid-way crash the whole step reruns, already written scripts and manifest are skipped as
"already in target shape", and the ``project.json`` version number is written last.
"""

from __future__ import annotations

import contextlib
import copy
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lib.artifacts.artifact_manifest import (
    MANIFEST_FILENAME,
    ArtifactBasis,
    ArtifactKey,
    ArtifactManifestEntry,
    ProjectArtifactManifestAdapter,
)
from lib.artifacts.artifact_planner import ArtifactTargetStatePlan, TargetStatePlanner
from lib.artifacts.artifact_provenance import SCRIPT_PLAN_BASIS_INPUT_KEY, project_episode_script_prompt_inputs
from lib.artifacts.formal_write import project_metadata_lock
from lib.episode.episode_paths import episode_script_relpath
from lib.infra.json_io import atomic_write_json
from lib.infra.path_safety import try_safe_join
from lib.project.project_manager import is_episode_number
from lib.project.project_migration_failure import ProjectMigrationError
from lib.project.project_migration_report import ArtifactBackfillOutcome, MigrationSkippedArtifact
from lib.project.project_migrations.backups import ensure_versioned_backup
from lib.project.project_migrations.legacy_audio import V1_AUDIO_RULES, legacy_narrated_duration
from lib.project.project_schema import parse_project_schema_version
from lib.script.script_document import build_materialized_script
from lib.script.script_models import PENDING_AUTHORING_FIELD
from lib.script.script_plan_entries import ScriptPlanKind, entry_id_field, plan_entries_from_document, plan_variant
from lib.script.script_review import (
    REVIEW_FIELD,
    content_fingerprint,
    script_plan_kind,
    script_plan_path,
    stored_review,
)
from lib.script.script_skeleton import SKELETONS, rewrite_episode_prefix
from lib.script.script_structure_validator import validate_script_structure

TARGET_SCHEMA_VERSION = 15

_ENTRY_REVISION_FIELD = "script_plan_entry_revision"
_SCRIPT_REVISION_FIELD = "script_plan_revision"

#: Visual-layer fields of shot-shaped entries; the visual layer of reference-to-video units is the body itself, not
#: judged pending authoring by "empty".
_STORYBOARD_KINDS = ("segments", "scenes", "shots")
_VISUAL_FIELDS = ("image_prompt", "video_prompt")

#: Historical versions of the script basis: v2 takes script plan content as input; the version without plan basis
#: contains only the episode number.
_LEGACY_SCRIPT_BASIS_KIND = "structured-content/episode-script"
_LEGACY_PLANLESS_SCRIPT_BASIS_KIND = "structured-content/episode-script-without-plan"


@dataclass
class _EpisodeWork:
    episode: int
    script_rel: str
    script: dict[str, Any] | None = None
    materialized: bool = False


@dataclass
class _Plan:
    project: dict[str, Any]
    works: list[_EpisodeWork] = field(default_factory=list)
    #: Episode number -> that episode's script path taking part in the manifest rewrite and the pre-rewrite script plan
    #: content (None without a plan).
    registrations: dict[int, tuple[str, object | None]] = field(default_factory=dict)
    skipped: list[MigrationSkippedArtifact] = field(default_factory=list)


def _visual_empty(value: object) -> bool:
    return not (value.strip() if isinstance(value, str) else value)


def _load_object(path: Path) -> dict[str, Any] | None:
    """Read a JSON object; missing, corrupt or non-object all return None (not repaired in this step)."""

    try:
        parsed = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _is_canonical_binding(raw_binding: str, episode: int) -> bool:
    r"""Whether this binding literally equals the episode's canonical script ``scripts/episode_N.json``.

    The criterion is literal equality with no normalization: the bare name ``episode_1.json``, a ``./`` prefix, the
    backslash spelling (``scripts\episode_1.json``), ``scripts/archive/custom.json`` with a directory segment, and
    ``scripts/episode_01.json`` with a mismatched number all count as non-canonical bindings. All backend write points
    write canonical names, and from v15 bindings are always canonical; this step is stricter than the target-state
    planner.
    """

    return raw_binding == episode_script_relpath(episode)


def _strip_revisions(script: dict[str, Any]) -> None:
    metadata = script.get("metadata")
    if isinstance(metadata, dict):
        metadata.pop(_SCRIPT_REVISION_FIELD, None)
    for skeleton in SKELETONS:
        items = script.get(skeleton)
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict):
                item.pop(_ENTRY_REVISION_FIELD, None)


def _plan_items_by_id(kind: ScriptPlanKind, plan_document: object, episode: int) -> dict[str, dict[str, object]]:
    entries = plan_entries_from_document(kind, plan_document)
    id_field = entry_id_field(kind)
    by_id: dict[str, dict[str, object]] = {}
    for entry in entries:
        entry_id = rewrite_episode_prefix(entry.get(id_field), episode)
        if isinstance(entry_id, str) and entry_id and entry_id not in by_id:
            by_id[entry_id] = entry
    return by_id


def _fill_from_plan(
    kind: ScriptPlanKind | None, script: dict[str, Any], plan_document: object | None, episode: int
) -> None:
    """Episodes with a final script: mark shots with an empty visual layer, back-fill drama visual bases and reference
    units' source text.
    """

    if kind is None:
        return
    variant = plan_variant(kind)
    items = script.get(variant.skeleton_kind)
    if not isinstance(items, list):
        return
    id_field = entry_id_field(kind)
    plan_items = _plan_items_by_id(kind, plan_document, episode) if plan_document is not None else {}
    for item in items:
        if not isinstance(item, dict):
            continue
        plan_item = plan_items.get(str(item.get(id_field)))
        if variant.skeleton_kind in _STORYBOARD_KINDS and all(_visual_empty(item.get(f)) for f in _VISUAL_FIELDS):
            item[PENDING_AUTHORING_FIELD] = True
        if kind == "drama" and plan_item is not None and not item.get("scene_description"):
            description = plan_item.get("scene_description")
            if isinstance(description, str) and description.strip():
                item["scene_description"] = description
        if kind == "reference_video" and not item.get("source_text"):
            source_text = plan_item.get("source_text") if plan_item is not None else None
            item["source_text"] = source_text if isinstance(source_text, str) else ""


def _materialize(
    project: dict[str, Any], kind: ScriptPlanKind, plan_document: object, episode: int
) -> tuple[dict[str, Any] | None, str | None]:
    """Project a whole final script from the confirmed script plan; return (None, reason) when it can't be projected."""

    entries = plan_entries_from_document(kind, plan_document)
    if not entries:
        return None, "confirmed script_plan has no readable entries"
    id_field = entry_id_field(kind)
    ids = [rewrite_episode_prefix(entry.get(id_field), episode) for entry in entries]
    if any(not isinstance(entry_id, str) or not entry_id for entry_id in ids) or len(set(ids)) != len(ids):
        return None, "confirmed script_plan entry ids are missing or duplicated"
    raw_title = plan_document.get("title") if isinstance(plan_document, Mapping) else None
    title = raw_title if kind == "drama" and isinstance(raw_title, str) and raw_title.strip() else None
    script = build_materialized_script(
        project,
        episode,
        plan_kind=kind,
        plan_entries=entries,
        title=title,
    )
    if not validate_script_structure(script).valid:
        return None, "materialized script from the confirmed script_plan fails structure validation"
    # Consistent with the default status that ``ProjectManager.save_script`` fills in when writing.
    script["metadata"].setdefault("status", "draft")
    _stamp_confirmation_time(script["metadata"], stored_review(project, episode).get("confirmed_at"))
    return script, None


def _stamp_confirmation_time(metadata: dict[str, Any], confirmed_at: object) -> None:
    """The converted final script uses the confirmation time as its creation and update time.

    The projection stamps the time the migration runs; the script's ``updated_at`` is a source of the project's recent
    activity time, and keeping it would push the project to the front of the lobby because of the migration. When the
    confirmation time can't be read, both timestamps are removed and the recent activity time falls back to other
    sources.
    """
    try:
        valid = isinstance(confirmed_at, str) and datetime.fromisoformat(confirmed_at).tzinfo is not None
    except ValueError:
        valid = False
    if valid:
        metadata["created_at"] = confirmed_at
        metadata["updated_at"] = confirmed_at
    else:
        metadata.pop("created_at", None)
        metadata.pop("updated_at", None)


def _preflight(project_dir: Path, project: dict[str, Any]) -> _Plan:
    """Read-only: compute all script rewrites, conversions and project.json rewrites without writing."""

    migrated = copy.deepcopy(project)
    plan = _Plan(project=migrated)
    kind = script_plan_kind(migrated)
    raw_episodes = migrated.get("episodes")
    episodes: list[Any] = raw_episodes if isinstance(raw_episodes, list) else []
    seen_episodes: set[int] = set()
    for entry in episodes:
        if not isinstance(entry, dict):
            continue
        entry_episode = entry.get("episode")
        if not is_episode_number(entry_episode):
            continue
        if entry_episode in seen_episodes:
            # When the same episode number appears twice, the ledger can't tell which entry is this episode. Legacy shape
            # normalization already de-duplicated earlier on the chain; here only shapes that slipped through are caught: refuse
            # in the read-only pre-check, with the verdict naming the episode number and binding.
            raise ProjectMigrationError(
                "ledger has more than one entry for this episode",
                episode=entry_episode,
                file=entry.get("script_file") if isinstance(entry.get("script_file"), str) else "project.json",
            )
        seen_episodes.add(entry_episode)
        raw_binding = entry.get("script_file")
        if isinstance(raw_binding, str) and raw_binding and not _is_canonical_binding(raw_binding, entry_episode):
            # Non-canonical bindings were already changed to canonical paths by legacy shape normalization; any that slipped
            # through are rejected, with the episode number and binding written into the verdict.
            raise ProjectMigrationError(
                "script binding is not this episode's canonical script", episode=entry_episode, file=raw_binding
            )
    confirmed_at = datetime.now(UTC).isoformat()
    for entry in episodes:
        if not isinstance(entry, dict):
            continue
        episode = entry.get("episode")
        if not is_episode_number(episode):
            continue
        canonical = episode_script_relpath(episode)
        binding_path = try_safe_join(project_dir, canonical)
        plan_path = script_plan_path(project_dir, migrated, episode) if kind is not None else None
        plan_document = _load_object(plan_path) if plan_path is not None else None
        # A plan file that can't be read as an object has no entries to convert or back-fill, and no confirmation baseline is
        # recorded from it.
        plan_fingerprint = (
            content_fingerprint(plan_path) if plan_path is not None and plan_document is not None else None
        )

        if binding_path is not None and binding_path.is_file():
            script = _load_object(binding_path)
            if script is None:
                continue
            original = copy.deepcopy(script)
            _strip_revisions(script)
            if migrated.get("content_mode") != "ad":
                _fill_from_plan(kind, script, plan_document, episode)
            work = _EpisodeWork(episode=episode, script_rel=canonical, script=script if script != original else None)
            plan.works.append(work)
            plan.registrations[episode] = (canonical, plan_document)
            if (
                plan_fingerprint is not None
                and entry.get("ledger_status") != "stale"
                and stored_review(migrated, episode).get("fingerprint") is None
            ):
                entry[REVIEW_FIELD] = {"fingerprint": plan_fingerprint, "confirmed_at": confirmed_at}
            continue

        if kind is None or plan_document is None or plan_fingerprint is None:
            continue
        if stored_review(migrated, episode).get("fingerprint") != plan_fingerprint:
            continue
        script, reason = _materialize(migrated, kind, plan_document, episode)
        if script is None:
            _skip_script(plan, episode, canonical, reason or "confirmed script_plan could not be materialized")
            continue
        entry["title"] = script.get("title", "")
        entry["script_file"] = canonical
        plan.works.append(_EpisodeWork(episode=episode, script_rel=canonical, script=script, materialized=True))
        plan.registrations[episode] = (canonical, plan_document)
    return plan


def _skip_script(plan: _Plan, episode: int, artifact_path: str, reason: str) -> None:
    """A confirmed episode couldn't be converted to a final script: record it in the migration report."""

    plan.skipped.append(
        MigrationSkippedArtifact(
            kind=ArtifactKey.episode_script(episode).kind.value,
            episode=episode,
            resource_id=str(episode),
            artifact_path=artifact_path,
            reason=reason,
        )
    )


def _legacy_script_bases(project: Mapping[str, Any], episode: int, plan_document: object | None) -> list[str]:
    """The two possible current digests of a pre-rewrite script registration: v2 (from the current plan) and without plan
    basis.
    """

    digests = [
        ArtifactBasis.build(
            _LEGACY_PLANLESS_SCRIPT_BASIS_KIND,
            kind_version=1,
            inputs={"episode": episode},
        ).digest
    ]
    if plan_document is not None:
        with contextlib.suppress(TypeError, ValueError):
            digests.append(
                ArtifactBasis.build(
                    _LEGACY_SCRIPT_BASIS_KIND,
                    kind_version=2,
                    inputs={
                        "content_mode": project.get("content_mode"),
                        "generation_mode": project.get("generation_mode"),
                        SCRIPT_PLAN_BASIS_INPUT_KEY: plan_document,
                        "prompt_context": project_episode_script_prompt_inputs(project),
                    },
                ).digest
            )
    return digests


def _rewrite_manifest_entries(
    project_dir: Path,
    before_project: Mapping[str, Any],
    target: ArtifactTargetStatePlan,
    plan: _Plan,
) -> int:
    """Rewrite script registrations to v3.

    Those current before the rewrite or unregistered are rewritten; already stale ones are kept as-is. The target
    registration comes from the whole target-state plan (without checking that the project is on the current schema, so
    it works as usual when later versions exist on the chain). Returns the number of rewrites.
    """

    adapter = ProjectArtifactManifestAdapter(project_dir)
    snapshot = adapter.snapshot_entries()
    expected: dict[ArtifactKey, ArtifactManifestEntry | None] = {}
    replacements: dict[ArtifactKey, ArtifactManifestEntry | None] = {}
    rebase_scripts = before_project.get("content_mode") != "ad"
    for episode, (_script_rel, plan_document) in sorted(plan.registrations.items()) if rebase_scripts else []:
        key = ArtifactKey.episode_script(episode)
        entry = target.entries.get(key)
        if entry is None:
            continue
        stored = snapshot.get(key)
        if stored == entry:
            continue
        if stored is not None and (
            stored.artifact_path != entry.artifact_path
            or stored.basis_digest not in _legacy_script_bases(before_project, episode, plan_document)
        ):
            continue
        expected[key] = stored
        replacements[key] = entry
    if replacements:
        ensure_versioned_backup(project_dir / MANIFEST_FILENAME, TARGET_SCHEMA_VERSION - 1)
        if not adapter.replace_entries_if_matches_atomically(expected=expected, replacements=replacements):
            raise RuntimeError("artifact manifest changed while rewriting episode script entries")
    return len(replacements)


def migrate_v14_to_v15(project_dir: Path) -> ArtifactBackfillOutcome | None:
    """v14->v15 file-level migration."""

    project_dir = Path(project_dir)
    project_file = project_dir / "project.json"
    if not project_file.is_file():
        return None
    project_bytes = project_file.read_bytes()
    project = json.loads(project_bytes)
    if not isinstance(project, dict):
        raise ValueError("project.json 必须是对象")
    if parse_project_schema_version(project) >= TARGET_SCHEMA_VERSION:
        return None

    plan = _preflight(project_dir, project)
    plan.project["schema_version"] = TARGET_SCHEMA_VERSION

    ensure_versioned_backup(project_file, TARGET_SCHEMA_VERSION - 1)
    for work in plan.works:
        if work.script is not None and not work.materialized:
            ensure_versioned_backup(project_dir / work.script_rel, TARGET_SCHEMA_VERSION - 1)
    for work in plan.works:
        if work.script is not None:
            path = try_safe_join(project_dir, work.script_rel)
            if path is None:
                raise ValueError(f"第 {work.episode} 集剧本路径越界: {work.script_rel}")
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(path, work.script)

    after_bytes = json.dumps(plan.project, ensure_ascii=False).encode("utf-8")
    reported = bool(plan.skipped)
    if not plan.registrations or project.get("content_mode") == "ad":
        outcome = _outcome(project_dir, _target_plan(project_dir, after_bytes), plan) if reported else None
        atomic_write_json(project_file, plan.project)
        return outcome
    with project_metadata_lock(project_dir):
        target = _target_plan(project_dir, after_bytes)
        rewritten = _rewrite_manifest_entries(project_dir, project, target, plan)
        outcome = _outcome(project_dir, target, plan) if rewritten or reported else None
        atomic_write_json(project_file, plan.project)
    return outcome


def _target_plan(project_dir: Path, after_bytes: bytes) -> ArtifactTargetStatePlan:
    return TargetStatePlanner(
        project_dir, duration_override=legacy_narrated_duration, audio_rules=V1_AUDIO_RULES, project_bytes=after_bytes
    ).plan()


def _outcome(project_dir: Path, target: ArtifactTargetStatePlan, plan: _Plan) -> ArtifactBackfillOutcome:
    """This step's migration report: the runner keeps only the last full manifest on the chain, so the skipped items of the
    whole target-state plan are merged in.
    """

    return ArtifactBackfillOutcome.from_entries(
        ProjectArtifactManifestAdapter(project_dir).snapshot_entries(),
        plan.skipped,
        target.skipped,
    )


__all__ = ["TARGET_SCHEMA_VERSION", "migrate_v14_to_v15"]
