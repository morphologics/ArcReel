"""v15->v16 migration: edit decisions move out of script entries.

This step consists of independent sub-steps called in order by ``migrate_v15_to_v16``; changes merged into this
step within the same release add a sub-step.

**Transitions move into the edit timeline (ADR 0090)**

- All entries of bound scripts have ``transition_to_next`` deleted; non-hard-cut values are simply dropped, not
  migrated anywhere.
- The current presentation model's basis no longer records transitions. Persisted presentation model files
  (``presentations/``) drop transitions and take the current basis; manifest registrations that are exactly the old
  basis recorded in the file are rewritten to the current basis. The old basis itself includes the transitions in
  the script, so registrations stale only because transitions differed from the file become current; registrations
  stale because of other inputs differ from the file's record and are kept as-is. Subtitle bases never recorded
  transitions and are untouched. Presentation models whose file doesn't match its own recorded old basis were already
  unclaimed before, and this step doesn't change them.

Commit order is scripts -> manifest -> presentation model files -> ``project.json``: after a mid-way crash the whole
step reruns, and already changed scripts and files are skipped as "no transitions left"; the manifest rewrite
precedes the files, so on rerun the old basis can still be computed from the unchanged files, and already rewritten
registrations no longer match and are skipped. Presentation model files are derived from the selected media and can
be re-materialized at read time, so no separate backup is made.

**Narration delivery method becomes project config (ADR 0089)**

- Projects whose artifact manifest registers narration voiceover and where at least one registration's selected
  audio version record carries complete TTS settings are judged TTS voiceover; ``project.json`` gets, as the TTS
  snapshot, the model, voice and speech rate used by the record with the latest ``created_at`` among them.
- All other projects are judged post-production voiceover; existing audio backend, voice and speech rate fields are
  kept as-is.
- Only writes ``project.json``, written with this step's last write; backups are the runner's job. Old audio whose
  selected version record has no TTS settings was never registered anyway, and the judgment doesn't change how it's
  handled.

**Video currency no longer takes narration duration as input**

- Plan the target state once under the old basis and once under the new, and rewrite only video registrations that
  were current before and whose target changed; already stale registrations are kept. The pre-change target state
  is planned before any write in this step and doubles as the read-only pre-check; video bases don't include
  transitions, so planning before the transition sub-step doesn't change the result.
- The selected version additionally records the new currency duration baseline; the actual paid option and the
  execution request digest are unchanged. Version records are written before the manifest, the manifest before the
  project version; a rerun after interruption still recognizes old registrations and already rewritten version
  records.

**Uploaded storyboard images and videos are registered by uploaded bytes (ADR 0062 revision)**

- Where the selected version is a manually uploaded storyboard image or video matching the artifact bytes, register
  per the post-change target state with a basis determined only by the uploaded bytes: previously unregistered
  uploaded videos and uploaded storyboard images whose registration was deleted are registered again; uploaded
  storyboard images registered by generation inputs are rewritten.
- Only writes the manifest, before the project version; on rerun already registered entries match the target and are
  skipped.

**Episode IDs separated from episode order (ADR 0096)**

- ``project.json`` gets the project's historical highest number (``lib.episode.episode_ids``), the maximum of: the
  ledger's largest episode ID, names in the project directory still carrying an episode ID (scripts, draft
  directories, source archives, the ``E{N}`` prefix in media names, presentation and subtitle directories), episode
  IDs in the artifact manifest, and the query result of task and call records injected by the runner. The ledger's
  existing order is already ascending by episode ID, which is the episode order, so it isn't reordered.
- The next-episode outline now takes the episode immediately following in episode order, and gives the title when
  there's no planning data (``episode_outline_context``). It's an input to the script plan basis: same method as
  video currency, plan once before and once after, rewriting only script plan registrations current before whose
  target changed. Script plans have no version records, so only the manifest changes.

**Episode source text and whole-source files are registered explicitly by the project (ADR 0031, 0097)**

- Ledger entries get their episode source recorded: those with a source range are split-out episodes; those without
  a source range but with ``source/episode_N.txt`` are recorded as split-out episodes per the old split flow when
  ``source/`` has other source text, or as carrying their own source text when there's only the episode file; those
  with neither are recorded as having no source text.
- Episodes with only ``source/episode_N.txt`` and no ledger entry are registered as episodes with their own source
  text, with the episode ID taken from N in the file name, appended to the end of the episode order in ascending N.
- Whole-source files are recorded in the list by the old candidate rule (.txt / .md directly under ``source/``,
  without dot / underscore prefix, episode files excluded) in file-name order; the planning start is now derived
  from the ledger, and ``planning_cursor`` is deleted.
- Files that registered split-out episodes get a normalized text snapshot recorded; when the file content doesn't
  match the recorded source fingerprint it isn't recorded, and the fingerprint mismatch is still stopped by the
  planning entry point. Snapshots are written before ``project.json`` and overwritten as-is on rerun.

**Source file type is recorded with the source file (ADR 0036)**

- Drama projects record a type for each item in the whole-source list and for episodes with their own source text,
  from the old project-level ``source_kind`` (novel when missing or invalid); existing valid records are untouched.
  Other content modes simply delete the project-level field.
- The project-level type previously only fed the script plan basis of drama storyboard-to-video; the pre-change
  target state is planned with the recorded types, so those bases don't change. Reference-to-video script plans
  previously ignored type and drafted as novel, so such registrations of screenplay projects read as stale after
  the change. Frozen output sources aren't rewritten.

**Asset inventory retired (ADR 0092)**

- Delete the ``workflow.asset_inventory`` marker from ``project.json``; when ``workflow`` becomes empty as a result,
  delete it entirely.

**"Completed" in the project list uses the same basis as workflow status**

- ``project.json`` gets ``source_remaining``: from the recorded whole-source list and the ledger, whether the whole
  source still has unplanned source text. From then on it's maintained by the commands that write the ledger and
  source registration (``ProjectManager``), and the project list uses it to decide whether a project is complete,
  without reading the source.

Apart from registering uploaded artifacts, this step only rewrites existing registrations without adding or removing
any; the migration result is generated from the skipped items of the full rewritten target state and the actual
manifest counts. It doesn't resolve earlier skip reasons; the runner merges skipped items from earlier steps on the
chain or from an existing migration report.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lib.artifacts.artifact_activation import assert_artifact_target_state_plan_unchanged
from lib.artifacts.artifact_manifest import (
    MANIFEST_FILENAME,
    ArtifactBasisDescriptor,
    ArtifactKey,
    ArtifactKind,
    ArtifactManifestEntry,
    ProjectArtifactManifestAdapter,
    compose_video_artifact_basis,
)
from lib.artifacts.artifact_planner import ArtifactTargetStatePlan, TargetStatePlanner
from lib.artifacts.artifact_version_provenance import (
    VIDEO_CURRENCY_DURATION_FIELD,
    parse_typed_media_version_target,
)
from lib.artifacts.formal_write import project_metadata_lock
from lib.artifacts.version_manager import selected_manual_upload_snapshot
from lib.artifacts.video_artifact_facts import VideoArtifactCurrencyFacts
from lib.artifacts.visual_artifact_provenance import (
    build_uploaded_storyboard_basis,
    build_uploaded_video_basis,
    visual_file_digest,
)
from lib.episode.episode_ids import episode_ids_on_disk, raise_episode_id_high_water
from lib.episode.episode_ledger import (
    SOURCE_FINGERPRINTS_KEY,
    SOURCE_TEXT_SUFFIXES,
    discover_episode_files,
    has_downstream_products,
    is_derived_episode_name,
    normalize_source_text,
    parse_positive_episode_num,
    parse_source_range,
)
from lib.episode.episode_paths import episode_script_relpath
from lib.episode.episode_sources import (
    SOURCE_ORIGIN_FIELD,
    SOURCE_ORIGINS,
    WHOLE_SOURCE_FILES_KEY,
    SourceOrigin,
    cut_episode_source_files,
    episode_source_origin,
    record_source_remaining,
    sync_source_snapshots,
)
from lib.episode.source_kinds import DEFAULT_SOURCE_KIND, SOURCE_KIND_FIELD, is_source_kind, source_kind_applies
from lib.infra.json_io import atomic_write_json
from lib.infra.path_safety import try_safe_join
from lib.project.project_migration_report import ArtifactBackfillOutcome
from lib.project.project_migrations.backups import ensure_versioned_backup
from lib.project.project_migrations.legacy_audio import V1_AUDIO_RULES, legacy_narrated_duration, read_v1_audio_target
from lib.project.project_schema import parse_project_schema_version
from lib.script.script_skeleton import SKELETONS
from lib.speech.narration_config import (
    NARRATION_DELIVERY_FIELD,
    POST_PRODUCTION,
    TTS_SPEED_FIELD,
    USE_TTS,
    TtsSynthesisSettings,
    tts_group_fields,
)
from lib.speech.speech_artifact_provenance import (
    RenditionVariant,
    SelectedMediaEvidence,
    build_legacy_transition_presentation_basis,
    build_presentation_basis,
    build_video_duration_basis,
)
from lib.speech.speech_presentation import presentation_artifact_paths

TARGET_SCHEMA_VERSION = 16

#: Look up, by project name, the largest episode ID that appeared in task and call records (0 when none). The database
#: is outside the project directory and is injected at application assembly.
RecordedEpisodeIds = Callable[[str], int]

_TRANSITION_FIELD = "transition_to_next"


def _load_object(path: Path) -> dict[str, Any] | None:
    """Read a JSON object; missing, corrupt or non-object all return None (not repaired in this step)."""

    try:
        parsed = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _plan_before_rewrite(project_dir: Path, view: Mapping[str, Any]) -> ArtifactTargetStatePlan:
    """The pre-change target state. Planned before any write in this step, doubling as the read-only pre-check: on corrupt
    input the project directory isn't changed.

    ``view`` is the old project projected onto the new field positions: episode source, whole-source list and source
    file types are read by the current code from the new positions.
    """

    project_bytes = (project_dir / "project.json").read_bytes()
    plan = TargetStatePlanner(
        project_dir,
        duration_override=legacy_narrated_duration,
        audio_rules=V1_AUDIO_RULES,
        project_bytes=json.dumps(view).encode(),
        allow_stale_formal_targets=True,
        legacy_audio_entries=ProjectArtifactManifestAdapter(project_dir).snapshot_entries(),
    ).plan()
    assert_artifact_target_state_plan_unchanged(project_dir, plan, expected_project_bytes=project_bytes)
    return plan


def _plan_after_rewrite(project_dir: Path, migrated: Mapping[str, Any]) -> ArtifactTargetStatePlan:
    project_bytes = (project_dir / "project.json").read_bytes()
    after = TargetStatePlanner(
        project_dir,
        duration_override=legacy_narrated_duration,
        audio_rules=V1_AUDIO_RULES,
        project_bytes=json.dumps(migrated).encode(),
        allow_stale_formal_targets=True,
    ).plan()
    assert_artifact_target_state_plan_unchanged(project_dir, after, expected_project_bytes=project_bytes)
    return after


def _rebase_video_duration_entries(
    project_dir: Path, before: ArtifactTargetStatePlan, after: ArtifactTargetStatePlan
) -> None:
    adapter = ProjectArtifactManifestAdapter(project_dir)
    stored = adapter.snapshot_entries()
    versions_path = project_dir / "versions" / "versions.json"
    versions = _load_object(versions_path) or {}
    replacements: dict[ArtifactKey, ArtifactManifestEntry] = {}
    changed = False
    for key, target in after.entries.items():
        if (
            key.kind is not ArtifactKind.EPISODE_VIDEO
            or key not in before.entries
            or stored.get(key) != before.entries[key]
            or before.entries[key] == target
        ):
            continue
        resource_id = str(key.components[-1])
        resource_type = "reference_videos" if target.artifact_path.startswith("reference_videos/") else "videos"
        record = _selected_version_record(versions, resource_type, resource_id)
        if record is None:
            continue
        try:
            frozen = parse_typed_media_version_target(resource_type, record)
            facts = VideoArtifactCurrencyFacts.from_dict(record.get("artifact_video_currency"))
        except (TypeError, ValueError):
            continue
        if frozen.basis.digest == target.basis_digest:
            replacements[key] = target
            continue
        if frozen.basis.digest != stored[key].basis_digest:
            continue
        for tier in facts.duration_tiers:
            basis = compose_video_artifact_basis(
                visual=facts.visual_basis, speech=facts.speech_basis, duration=build_video_duration_basis(tier)
            )
            if basis.digest == target.basis_digest:
                record[VIDEO_CURRENCY_DURATION_FIELD] = tier
                replacements[key] = target
                changed = True
                break
    if not replacements:
        return
    if changed:
        ensure_versioned_backup(versions_path, TARGET_SCHEMA_VERSION - 1)
        atomic_write_json(versions_path, versions)
    ensure_versioned_backup(project_dir / MANIFEST_FILENAME, TARGET_SCHEMA_VERSION - 1)
    if not adapter.replace_entries_if_matches_atomically(
        expected={key: stored[key] for key in replacements}, replacements=replacements
    ):
        raise RuntimeError("artifact manifest changed while rebasing video duration entries")


#: Artifact kinds that can be uploaded and whose basis is determined by the selected upload version, with their version
#: resource types.
_UPLOAD_RESOURCE_TYPES: Mapping[ArtifactKind, tuple[str, ...]] = {
    ArtifactKind.EPISODE_STORYBOARD: ("storyboards",),
    ArtifactKind.EPISODE_VIDEO: ("videos", "reference_videos"),
}


def _uploaded_basis_digest(project_dir: Path, kind: ArtifactKind, artifact_path: str) -> str | None:
    path = try_safe_join(project_dir, artifact_path)
    if path is None or not path.is_file():
        return None
    content_digest = visual_file_digest(path)
    if kind is ArtifactKind.EPISODE_STORYBOARD:
        return build_uploaded_storyboard_basis(content_digest=content_digest).digest
    return build_uploaded_video_basis(content_digest=content_digest).digest


def _register_uploaded_media(project_dir: Path, migrated: Mapping[str, Any]) -> None:
    project_bytes = (project_dir / "project.json").read_bytes()
    target = TargetStatePlanner(
        project_dir,
        duration_override=legacy_narrated_duration,
        audio_rules=V1_AUDIO_RULES,
        project_bytes=json.dumps(migrated).encode(),
    ).plan()
    assert_artifact_target_state_plan_unchanged(project_dir, target, expected_project_bytes=project_bytes)
    versions = _load_object(project_dir / "versions" / "versions.json") or {}
    adapter = ProjectArtifactManifestAdapter(project_dir)
    stored = adapter.snapshot_entries()
    replacements: dict[ArtifactKey, ArtifactManifestEntry] = {}
    for key, entry in target.entries.items():
        resource_types = _UPLOAD_RESOURCE_TYPES.get(key.kind)
        if resource_types is None or stored.get(key) == entry:
            continue
        resource_id = str(key.components[-1])
        if not any(
            selected_manual_upload_snapshot(_history(versions, resource_type, resource_id), resource_type)
            for resource_type in resource_types
        ):
            continue
        if _uploaded_basis_digest(project_dir, key.kind, entry.artifact_path) == entry.basis_digest:
            replacements[key] = entry
    if not replacements:
        return
    ensure_versioned_backup(project_dir / MANIFEST_FILENAME, TARGET_SCHEMA_VERSION - 1)
    if not adapter.replace_entries_if_matches_atomically(
        expected={key: stored.get(key) for key in replacements}, replacements=replacements
    ):
        raise RuntimeError("artifact manifest changed while registering uploaded media")


def _history(versions: Mapping[str, Any], resource_type: str, resource_id: str) -> object:
    bucket = versions.get(resource_type)
    return bucket.get(resource_id) if isinstance(bucket, Mapping) else None


def _with_episode_id_high_water(
    project_dir: Path, project: Mapping[str, Any], recorded_episode_ids: RecordedEpisodeIds | None
) -> dict[str, Any]:
    migrated = dict(project)
    manifest_ids = [
        key.episode_number
        for key in ProjectArtifactManifestAdapter(project_dir).snapshot_entries()
        if key.episode_number is not None
    ]
    recorded = recorded_episode_ids(project_dir.name) if recorded_episode_ids is not None else 0
    raise_episode_id_high_water(migrated, *episode_ids_on_disk(project_dir), *manifest_ids, recorded)
    return migrated


def _rebase_script_plan_entries(
    project_dir: Path, before: ArtifactTargetStatePlan, after: ArtifactTargetStatePlan
) -> None:
    adapter = ProjectArtifactManifestAdapter(project_dir)
    stored = adapter.snapshot_entries()
    replacements = {
        key: target
        for key, target in after.entries.items()
        if key.kind is ArtifactKind.EPISODE_SCRIPT_PLAN
        and key in before.entries
        and stored.get(key) == before.entries[key]
        and before.entries[key] != target
    }
    if not replacements:
        return
    ensure_versioned_backup(project_dir / MANIFEST_FILENAME, TARGET_SCHEMA_VERSION - 1)
    if not adapter.replace_entries_if_matches_atomically(
        expected={key: stored[key] for key in replacements}, replacements=replacements
    ):
        raise RuntimeError("artifact manifest changed while rebasing script plan entries")


def _legacy_whole_source_paths(project_dir: Path) -> list[Path]:
    """Whole source under the old basis: regular .txt / .md files directly under ``source/`` without dot / underscore
    prefix, episode files excluded, sorted by file name.
    """
    source_dir = project_dir / "source"
    if source_dir.is_symlink() or source_dir.is_junction() or not source_dir.is_dir():
        return []
    return [
        path
        for path in sorted(source_dir.iterdir())
        if not path.is_symlink()
        and path.is_file()
        and not path.name.startswith((".", "_"))
        and path.suffix.lower() in SOURCE_TEXT_SUFFIXES
        and not is_derived_episode_name(path.name)
    ]


def _legacy_origin(entry: Mapping[str, Any], episode_files: Mapping[int, Path], has_whole_source: bool) -> str:
    if parse_source_range(entry) is not None:
        return SourceOrigin.WHOLE_SOURCE.value
    episode = parse_positive_episode_num(entry.get("episode"))
    if episode is None or episode not in episode_files:
        return SourceOrigin.NONE.value
    return SourceOrigin.WHOLE_SOURCE.value if has_whole_source else SourceOrigin.OWN.value


def _with_explicit_episode_sources(
    project_dir: Path, project: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Record episode sources and the whole-source list, delete the planning cursor; return the migrated project and the
    normalized full texts of the snapshots to write.
    """
    migrated = dict(project)
    whole_source = _legacy_whole_source_paths(project_dir)
    episode_files = discover_episode_files(project_dir)

    raw_episodes = project.get("episodes")
    if isinstance(raw_episodes, list):
        episodes: list[Any] = []
        known: set[int] = set()
        for raw in raw_episodes:
            if not isinstance(raw, Mapping):
                episodes.append(raw)
                continue
            entry = dict(raw)
            if entry.get(SOURCE_ORIGIN_FIELD) not in SOURCE_ORIGINS:
                entry[SOURCE_ORIGIN_FIELD] = _legacy_origin(entry, episode_files, bool(whole_source))
            episode = parse_positive_episode_num(entry.get("episode"))
            if episode is not None:
                known.add(episode)
            episodes.append(entry)
        for episode in sorted(set(episode_files) - known):
            orphan: dict[str, Any] = {
                "episode": episode,
                "title": "",
                "script_file": episode_script_relpath(episode),
                SOURCE_ORIGIN_FIELD: SourceOrigin.OWN.value,
            }
            orphan["ledger_status"] = "consumed" if has_downstream_products(project_dir, episode, orphan) else "planned"
            episodes.append(orphan)
        migrated["episodes"] = episodes

    if not isinstance(migrated.get(WHOLE_SOURCE_FILES_KEY), list):
        migrated[WHOLE_SOURCE_FILES_KEY] = [{"source_file": f"source/{path.name}"} for path in whole_source]
    migrated.pop("planning_cursor", None)

    recorded = project.get(SOURCE_FINGERPRINTS_KEY)
    recorded_fingerprints = recorded if isinstance(recorded, Mapping) else {}
    snapshot_texts: dict[str, str] = {}
    for rel in cut_episode_source_files(migrated):
        path = project_dir / rel
        if path.is_symlink() or not path.is_file():
            continue
        try:
            text = normalize_source_text(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        fingerprint = recorded_fingerprints.get(rel)
        if isinstance(fingerprint, str) and fingerprint != hashlib.sha256(text.encode("utf-8")).hexdigest():
            continue
        snapshot_texts[rel] = text
    return migrated, snapshot_texts


def _with_source_kinds(project: Mapping[str, Any]) -> dict[str, Any]:
    """Drama projects record the project-level type for whole-source files and episodes with their own source text; delete
    the project-level field.
    """
    migrated = dict(project)
    legacy = migrated.pop(SOURCE_KIND_FIELD, None)
    if not source_kind_applies(migrated):
        return migrated
    kind = legacy if is_source_kind(legacy) else DEFAULT_SOURCE_KIND

    def _with_kind(item: Mapping[str, Any]) -> dict[str, Any]:
        updated = dict(item)
        if not is_source_kind(updated.get(SOURCE_KIND_FIELD)):
            updated[SOURCE_KIND_FIELD] = kind
        return updated

    raw_files = migrated.get(WHOLE_SOURCE_FILES_KEY)
    if isinstance(raw_files, list):
        migrated[WHOLE_SOURCE_FILES_KEY] = [
            _with_kind(item) if isinstance(item, Mapping) else item for item in raw_files
        ]
    raw_episodes = migrated.get("episodes")
    if isinstance(raw_episodes, list):
        migrated["episodes"] = [
            _with_kind(entry)
            if isinstance(entry, Mapping) and episode_source_origin(entry) is SourceOrigin.OWN
            else entry
            for entry in raw_episodes
        ]
    return migrated


def _bound_scripts(project_dir: Path, project: Mapping[str, Any]) -> list[Path]:
    raw_episodes = project.get("episodes")
    scripts: list[Path] = []
    for entry in raw_episodes if isinstance(raw_episodes, list) else []:
        script_file = entry.get("script_file") if isinstance(entry, Mapping) else None
        if not isinstance(script_file, str) or not script_file:
            continue
        path = try_safe_join(project_dir, script_file)
        if path is not None and path.is_file() and path not in scripts:
            scripts.append(path)
    return scripts


def _drop_script_transitions(project_dir: Path, project: Mapping[str, Any]) -> None:
    for path in _bound_scripts(project_dir, project):
        script = _load_object(path)
        if script is None:
            continue
        changed = False
        for skeleton in SKELETONS:
            items = script.get(skeleton)
            for item in items if isinstance(items, list) else []:
                if isinstance(item, dict) and _TRANSITION_FIELD in item:
                    del item[_TRANSITION_FIELD]
                    changed = True
        if changed:
            ensure_versioned_backup(path, TARGET_SCHEMA_VERSION - 1)
            atomic_write_json(path, script)


@dataclass(frozen=True, slots=True)
class _PresentationRewrite:
    path: Path
    key: ArtifactKey
    legacy: ArtifactManifestEntry
    current: ArtifactManifestEntry
    content: dict[str, Any]


def _media_evidence(raw: object) -> SelectedMediaEvidence:
    if not isinstance(raw, Mapping):
        raise ValueError("presentation media must be an object")
    content_digest = raw.get("content_digest")
    duration = raw.get("actual_duration_seconds")
    if not isinstance(content_digest, str) or not isinstance(duration, int | float):
        raise ValueError("presentation media evidence is malformed")
    return SelectedMediaEvidence(
        basis=ArtifactBasisDescriptor.from_dict(raw.get("basis")),
        content_digest=content_digest,
        actual_duration_seconds=duration,
    )


def _rendition_variant(raw: object) -> RenditionVariant | None:
    if raw == "post_production":
        return "post_production"
    if raw == "use_tts":
        return "use_tts"
    return None


def _legacy_presentation(project_dir: Path, path: Path) -> _PresentationRewrite | None:
    """Compute the rewrite of a presentation model file with transitions; return None when it has no transitions left or
    doesn't match its own recorded old basis.
    """

    presentation = _load_object(path)
    if presentation is None or _TRANSITION_FIELD not in presentation:
        return None
    transition = presentation[_TRANSITION_FIELD]
    episode = presentation.get("episode")
    unit_id = presentation.get("unit_id")
    variant = _rendition_variant(presentation.get("variant"))
    video = presentation.get("video")
    raw_audio = presentation.get("narration_audio")
    if type(episode) is not int or not isinstance(unit_id, str) or variant is None or not isinstance(video, Mapping):
        return None
    provider_audio_enabled = video.get("audio_enabled")
    if not isinstance(provider_audio_enabled, bool):
        return None
    try:
        artifact_path = path.relative_to(project_dir).as_posix()
        if presentation_artifact_paths(episode, unit_id, variant)[1] != artifact_path:
            return None
        current = build_presentation_basis(
            variant=variant,
            video=_media_evidence(video),
            subtitle=ArtifactBasisDescriptor.from_dict(presentation.get("subtitle_basis")),
            narration_audio=_media_evidence(raw_audio) if raw_audio is not None else None,
            provider_audio_enabled=provider_audio_enabled,
        )
        legacy = build_legacy_transition_presentation_basis(current, transition)
    except (TypeError, ValueError):
        return None
    if presentation.get("presentation_basis") != ArtifactBasisDescriptor.from_basis(legacy).to_dict():
        return None
    content = {key: value for key, value in presentation.items() if key != _TRANSITION_FIELD}
    content["presentation_basis"] = ArtifactBasisDescriptor.from_basis(current).to_dict()
    return _PresentationRewrite(
        path=path,
        key=ArtifactKey.episode_presentation(episode, unit_id, variant),
        legacy=ArtifactManifestEntry(artifact_path=artifact_path, basis_digest=legacy.digest),
        current=ArtifactManifestEntry(artifact_path=artifact_path, basis_digest=current.digest),
        content=content,
    )


def _rebase_presentations(project_dir: Path) -> None:
    rewrites = [
        rewrite
        for path in sorted((project_dir / "presentations").glob("episode_*/*.json"))
        if path.is_file() and (rewrite := _legacy_presentation(project_dir, path)) is not None
    ]
    if not rewrites:
        return
    adapter = ProjectArtifactManifestAdapter(project_dir)
    stored = adapter.snapshot_entries()
    expected = {rewrite.key: rewrite.legacy for rewrite in rewrites if stored.get(rewrite.key) == rewrite.legacy}
    if expected:
        ensure_versioned_backup(project_dir / MANIFEST_FILENAME, TARGET_SCHEMA_VERSION - 1)
        replacements = {rewrite.key: rewrite.current for rewrite in rewrites if rewrite.key in expected}
        if not adapter.replace_entries_if_matches_atomically(expected=expected, replacements=replacements):
            raise RuntimeError("artifact manifest changed while rebasing presentation entries")
    for rewrite in rewrites:
        atomic_write_json(rewrite.path, rewrite.content)


def _move_transitions_out_of_scripts(project_dir: Path, project: Mapping[str, Any]) -> None:
    _drop_script_transitions(project_dir, project)
    _rebase_presentations(project_dir)


def _selected_version_record(
    versions: Mapping[str, Any], resource_type: str, resource_id: str
) -> dict[str, Any] | None:
    bucket = versions.get(resource_type)
    resource = bucket.get(resource_id) if isinstance(bucket, Mapping) else None
    if not isinstance(resource, Mapping):
        return None
    selected_version = resource.get("current_version")
    records = resource.get("versions")
    if type(selected_version) is not int or not isinstance(records, list):
        return None
    selected = [record for record in records if isinstance(record, dict) and record.get("version") == selected_version]
    return selected[0] if len(selected) == 1 else None


def _latest_registered_tts_settings(project_dir: Path) -> TtsSynthesisSettings | None:
    """Among narration voiceovers registered in the manifest, the TTS settings used by the selected version record with the
    latest ``created_at``.
    """

    audio_keys = [
        key
        for key in ProjectArtifactManifestAdapter(project_dir).snapshot_entries()
        if key.kind is ArtifactKind.EPISODE_AUDIO
    ]
    if not audio_keys:
        return None
    versions = _load_object(project_dir / "versions" / "versions.json") or {}
    candidates: list[tuple[str, int, str, TtsSynthesisSettings]] = []
    for key in audio_keys:
        episode, resource_id = key.components
        if type(episode) is not int or not isinstance(resource_id, str):
            continue
        record = _selected_version_record(versions, "audio", resource_id)
        if record is None:
            continue
        try:
            target = read_v1_audio_target(record)
        except (TypeError, ValueError):
            continue
        if target.episode == episode:
            candidates.append((target.created_at or "", episode, resource_id, target.settings))
    if not candidates:
        return None
    return max(candidates, key=lambda candidate: candidate[:3])[3]


def _narration_delivery_fields(project_dir: Path, project: Mapping[str, Any]) -> dict[str, Any]:
    """The migrated ``project.json``: write the narration delivery method; TTS voiceover projects get the TTS snapshot."""

    settings = _latest_registered_tts_settings(project_dir)
    if settings is None:
        return {**project, NARRATION_DELIVERY_FIELD: POST_PRODUCTION}
    migrated = {**project, NARRATION_DELIVERY_FIELD: USE_TTS, **tts_group_fields(settings)}
    if settings.speed is None:
        del migrated[TTS_SPEED_FIELD]
    return migrated


def _without_asset_inventory_marker(project: Mapping[str, Any]) -> dict[str, Any]:
    """Delete the retired asset inventory marker; when ``workflow`` becomes empty, delete it entirely; other shapes are kept
    as-is.
    """

    migrated = dict(project)
    workflow = migrated.get("workflow")
    if isinstance(workflow, Mapping) and "asset_inventory" in workflow:
        remaining = {key: value for key, value in workflow.items() if key != "asset_inventory"}
        if remaining:
            migrated["workflow"] = remaining
        else:
            migrated.pop("workflow")
    return migrated


def _with_source_remaining(project_dir: Path, project: Mapping[str, Any]) -> dict[str, Any]:
    """Record from the on-disk whole source whether source text remains unplanned; must be called after the whole-source
    list and episode sources are recorded.
    """

    migrated = dict(project)
    record_source_remaining(project_dir, migrated)
    return migrated


def migrate_v15_to_v16(
    project_dir: Path, *, recorded_episode_ids: RecordedEpisodeIds | None = None
) -> ArtifactBackfillOutcome | None:
    """v15->v16 file-level migration."""

    project_dir = Path(project_dir)
    project_file = project_dir / "project.json"
    if not project_file.is_file():
        return None
    project = json.loads(project_file.read_bytes())
    if not isinstance(project, dict):
        raise ValueError("project.json 必须是对象")
    if parse_project_schema_version(project) >= TARGET_SCHEMA_VERSION:
        return None

    with project_metadata_lock(project_dir):
        before = _plan_before_rewrite(
            project_dir, _with_source_kinds(_with_explicit_episode_sources(project_dir, project)[0])
        )
        _move_transitions_out_of_scripts(project_dir, project)
        with_sources, snapshot_texts = _with_explicit_episode_sources(
            project_dir, _narration_delivery_fields(project_dir, project)
        )
        migrated_project = {
            **_with_source_remaining(
                project_dir,
                _without_asset_inventory_marker(
                    _with_episode_id_high_water(project_dir, _with_source_kinds(with_sources), recorded_episode_ids)
                ),
            ),
            "schema_version": TARGET_SCHEMA_VERSION,
        }
        after = _plan_after_rewrite(project_dir, migrated_project)
        _rebase_video_duration_entries(project_dir, before, after)
        _rebase_script_plan_entries(project_dir, before, after)
        _register_uploaded_media(project_dir, migrated_project)
        target = TargetStatePlanner(
            project_dir,
            duration_override=legacy_narrated_duration,
            audio_rules=V1_AUDIO_RULES,
            project_bytes=json.dumps(migrated_project).encode(),
        ).plan()
        sync_source_snapshots(project_dir, migrated_project, snapshot_texts)
        atomic_write_json(project_file, migrated_project)
        return ArtifactBackfillOutcome.from_entries(
            ProjectArtifactManifestAdapter(project_dir).snapshot_entries(),
            target.skipped,
            preserve_previous_skips=True,
        )


__all__ = ["TARGET_SCHEMA_VERSION", "RecordedEpisodeIds", "migrate_v15_to_v16"]
