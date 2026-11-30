"""Restore entries (shots, reference video units) that left the final script: back into their original episode,
inserted after their original predecessor (``docs/adr/0107``).

For deletion see :mod:`lib.project.script_entry_cleanup`. The predecessor is taken from the pre-rewrite script in
the snapshot: if the predecessor still exists, insert after it; if the entry was originally first, insert back at
the front; if the predecessor is gone, append to the end of the episode.

Numbers are only issued, never reused (``docs/adr/0090``): a restored entry always gets a new number after the
largest number used in the episode; the original number is not kept even if free, so edit clips that still
reference the original number don't attach to the restored entry. Media and version history are added back under
the new number; artifact-manifest registrations for storyboard images, videos and voiceover are taken from the
migrated temporary project, moved to the new number, and judged by artifact currency as usual; the entry no
longer belongs to its original grid and is planned as an ordinary shot; subtitles and presentations are derived
artifacts and are not added back. If the owning episode is also in the project trash, it can only be restored
together with the episode.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from lib.artifacts.artifact_manifest import ArtifactKey, ArtifactManifestEntry, ProjectArtifactManifestAdapter
from lib.artifacts.artifact_registration import register_artifact_entries_atomically
from lib.artifacts.formal_write import formal_write_transaction
from lib.artifacts.version_manager import VersionManager
from lib.episode.episode_trash import require_live_episode
from lib.infra.api_errors import ConflictError
from lib.project.project_change_hints import emit_project_change_hint
from lib.project.project_manager import ProjectManager
from lib.project.script_entry_cleanup import (
    ENTRY_MEDIA_RESOURCE_TYPES,
    SCRIPT_ENTRY_KIND,
    entry_derived_paths,
    entry_files,
    entry_media_paths,
)
from lib.project.trash_restore import Landing, Restoration
from lib.script.script_editor import ScriptEditError, new_item_id, resolve_items

__all__ = ["SCRIPT_ENTRY_KIND", "take_script_entry"]

#: The first three items of ``ArtifactKey.episode_resource_artifacts`` added back with the media: storyboard image,
#: video, voiceover.
_MEDIA_ARTIFACT_COUNT = 3


def take_script_entry(project_dir: Path, staged: Path, obj: Mapping[str, Any]) -> Restoration:
    """Take the entry, predecessor, files, version records and artifact-manifest registrations by entry number from the
    migrated temporary project.
    """
    entry_id, script_file, episode = str(obj.get("id")), str(obj.get("script_file")), obj.get("episode")
    try:
        staged_script = json.loads((staged / "scripts" / script_file).read_text(encoding="utf-8"))
        items, id_field, kind = resolve_items(staged_script)
    except (OSError, ValueError, ScriptEditError) as exc:
        raise _failed(entry_id) from exc
    index = next((i for i, item in enumerate(items) if isinstance(item, dict) and item.get(id_field) == entry_id), None)
    if index is None or not isinstance(episode, int):
        raise _failed(entry_id)
    entry: dict[str, Any] = items[index]
    previous = items[index - 1].get(id_field) if index > 0 and isinstance(items[index - 1], dict) else None
    files, _history = entry_files(staged, episode, entry_id)
    # Registrations of artifacts added back with the media (storyboard image, video, voiceover); subtitles and
    # presentations are not added back, nor their registrations.
    media_keys = ArtifactKey.episode_resource_artifacts(episode, entry_id)[:_MEDIA_ARTIFACT_COUNT]
    staged_claims = ProjectArtifactManifestAdapter(staged).snapshot_entries()
    claims = {key: staged_claims[key] for key in media_keys if key in staged_claims}
    projects = ProjectManager.for_project_dir(project_dir)
    versions = VersionManager(project_dir)
    # Here an object that can't be taken degrades (episode fully deleted) or is refused (episode is in the trash);
    # it is re-checked under the lock at write time.
    require_live_episode(project_dir, episode, entry_id)
    landed: dict[str, str] = {}
    restored_position = 0
    landed_paths: dict[str, str] = {}

    def land(landing: Landing) -> Mapping[str, Any]:
        require_live_episode(project_dir, episode, entry_id)

        def insert(script: dict) -> None:
            nonlocal restored_position
            current, current_id_field, current_kind = resolve_items(script)
            if current_kind != kind or current_id_field != id_field:
                raise _failed(entry_id)
            taken = {item.get(id_field) for item in current if isinstance(item, dict)}

            def free(candidate: str) -> bool:
                return (
                    candidate not in taken
                    and all(
                        landing.free(rel)
                        for rel in (*entry_media_paths(candidate), *entry_derived_paths(episode, candidate))
                    )
                    and not versions.resource_records((t, candidate) for t in ENTRY_MEDIA_RESOURCE_TYPES)
                )

            floor = projects.item_id_floor(projects.load_project(project_dir.name), script, episode)
            new_id = _new_id(script, kind, id_field, free, floor)
            placed, relink = _rename(staged, episode, entry_id, new_id, files)
            landed_paths.update(relink)
            for source, rel in placed.items():
                landing.place(staged / source, rel, original=source)
            history = VersionManager(staged).resource_records((t, new_id) for t in ENTRY_MEDIA_RESOURCE_TYPES)
            versions.attach_resources(history)
            restored = _relinked(entry, relink) | {id_field: new_id}
            ids = [item.get(id_field) if isinstance(item, dict) else None for item in current]
            position = ids.index(previous) + 1 if previous in ids else (0 if previous is None else len(current))
            script[kind] = [*current[:position], restored, *current[position:]]
            restored_position = position + 1
            landed["id"] = new_id

        script_path = project_dir / "scripts" / script_file
        with formal_write_transaction(script_path, project_dir / ProjectManager.PROJECT_FILE, versions.versions_file):
            projects.update_script_locked(project_dir.name, script_file, insert)
            if claims:
                # Registrations are back-filled under the new number: the basis digests come from the pre-deletion (migrated)
                # manifest and are judged by artifact currency as usual; inputs that differ under the new number from before
                # deletion read as stale.
                renamed_keys = dict(
                    zip(media_keys, ArtifactKey.episode_resource_artifacts(episode, landed["id"]), strict=False)
                )
                register_artifact_entries_atomically(
                    project_dir,
                    {
                        renamed_keys[key]: ArtifactManifestEntry(
                            landed_paths.get(claim.artifact_path, claim.artifact_path), claim.basis_digest
                        )
                        for key, claim in claims.items()
                    },
                )
        return {**obj, "id": landed["id"], "item_id": landed["id"], "position": restored_position}

    return Restoration(
        land=land,
        locks=lambda: projects.script_lock(project_dir.name, script_file),
        after=lambda: emit_project_change_hint(
            project_dir.name, changed_paths=[f"scripts/{script_file}", ProjectManager.PROJECT_FILE]
        ),
    )


def _new_id(script: dict, kind: str, id_field: str, free: Callable[[str], bool], floor: int) -> str:
    """Issue a new number by the rule for new entries: take after the largest number used in the episode, skipping
    numbers still occupied by media or version history.
    """
    probe = {**script, kind: list(script.get(kind) or [])}
    while not free(candidate := new_item_id(probe, floor=floor)):
        probe[kind].append({id_field: candidate})
    return candidate


def _rename(
    staged: Path, episode: int, old_id: str, new_id: str, files: list[str]
) -> tuple[dict[str, str], dict[str, str]]:
    """Return ``(files to add back: temporary-project path -> destination, paths in entry fields to repoint)``.

    Media and version snapshots switch to the new number; subtitles and presentations are not added back; paths in
    entry fields named by the old number are all repointed to the new number, even when the file is absent, so they
    don't point at the old number.
    """
    staged_versions = VersionManager(staged)
    # The snapshot is the whole project at deletion: the new number may have belonged to another entry then, and its
    # history does not come back with this record, so remove it from the temporary project first.
    staged_versions.detach_resources((resource_type, new_id) for resource_type in ENTRY_MEDIA_RESOURCE_TYPES)
    for resource_type in ENTRY_MEDIA_RESOURCE_TYPES:
        # Rename within the temporary project: snapshot files and version records switch to the new number together, then
        # are added back as a whole.
        staged_versions.rename_resource(resource_type, old_id, new_id)
    renamed = dict(zip(entry_media_paths(old_id), entry_media_paths(new_id), strict=True))
    new_files, _history = entry_files(staged, episode, new_id)
    snapshots = {rel: rel for rel in new_files if rel.startswith("versions/")}
    return {rel: renamed[rel] for rel in files if rel in renamed} | snapshots, renamed


def _relinked(entry: Mapping[str, Any], relink: Mapping[str, str]) -> dict[str, Any]:
    """Path fields in the entry pointing at old-number files (artifacts and end frame) are repointed to the new number;
    an entry with a changed number is no longer a member of its original grid.
    """
    restored = json.loads(json.dumps(entry))
    assets = restored.get("generated_assets")
    if relink and isinstance(assets, dict):
        # The grid record's members are still old numbers: keep the grid field; artifact planning will skip this storyboard
        # image because it can't find the grid target.
        assets.update(grid_id=None, grid_cell_index=None)
    for holder in (restored, assets if isinstance(assets, dict) else {}):
        for key, value in holder.items():
            if isinstance(value, str) and value in relink:
                holder[key] = relink[value]
    return restored


def _failed(identity: str) -> ConflictError:
    return ConflictError("trash_restore_failed", id=identity)
