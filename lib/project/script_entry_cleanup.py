"""脚本条目离开正式脚本时，名下的媒体与版本历史移进项目回收站（``docs/adr/0107``）。

主动移除时按条目留存可恢复的结构快照。确认整份新剧本时，只归档被替换剧本、旧条目的文件及版本记录。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterable, Mapping
from pathlib import Path
from typing import Any

from lib.artifacts.formal_write import formal_write_transaction
from lib.artifacts.version_manager import VersionManager
from lib.infra.path_safety import try_safe_join
from lib.project import project_trash
from lib.project.project_trash import SCRIPT_ENTRY_KIND, SCRIPT_OVERWRITE_KIND
from lib.project.resource_paths import END_FRAME_RESOURCE_TYPE, resource_relative_path
from lib.script.item_excerpt import position_snapshot
from lib.speech.narration_config import POST_PRODUCTION, USE_TTS
from lib.speech.speech_presentation import presentation_artifact_paths

#: Media resource types named by entry number: storyboard image, end-frame snapshot, shot video, reference-to-video
#: unit video, narration voiceover.
ENTRY_MEDIA_RESOURCE_TYPES: tuple[str, ...] = (
    "storyboards",
    END_FRAME_RESOURCE_TYPE,
    "videos",
    "reference_videos",
    "audio",
)


def entry_media_paths(entry_id: str) -> list[str]:
    """Media and video thumbnails named by entry number (project-relative POSIX paths), whether or not they exist."""
    return [
        *(resource_relative_path(resource_type, entry_id) for resource_type in ENTRY_MEDIA_RESOURCE_TYPES),
        f"thumbnails/scene_{entry_id}.jpg",
        f"reference_videos/thumbnails/{entry_id}.jpg",
    ]


def entry_derived_paths(episode: int, entry_id: str) -> list[str]:
    """The entry's subtitle draft and presentations (one per voiceover method), whether or not they exist; none when the
    episode number or entry number is invalid.
    """
    try:
        return [
            rel
            for variant in (POST_PRODUCTION, USE_TTS)
            for rel in presentation_artifact_paths(episode, entry_id, variant)
        ]
    except ValueError:
        return []


def _existing_project_files(project_dir: Path, candidates: Iterable[str]) -> list[str]:
    return [
        rel
        for rel in dict.fromkeys(candidates)
        if (path := try_safe_join(project_dir, rel)) is not None and path.is_file() and not path.is_symlink()
    ]


def entry_files(project_dir: Path, episode: int, entry_id: str) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Regular files and version records in ``project_dir`` belonging to this entry; on deletion use the current
    project, on restore the migrated temporary project.

    Numbers come from the on-disk script and are untrusted: a number that doesn't resolve to a path within the
    project has no files.
    """
    versions = VersionManager(project_dir)
    history = versions.resource_records((resource_type, entry_id) for resource_type in ENTRY_MEDIA_RESOURCE_TYPES)
    candidates = [
        *entry_media_paths(entry_id),
        *entry_derived_paths(episode, entry_id),
        *versions.snapshot_files(history),
    ]
    return _existing_project_files(project_dir, candidates), history


def archive_script_overwrite(
    project_dir: Path,
    episode: int,
    filename: str,
    removed_ids: Collection[str],
    before: Mapping[str, bytes],
    then: Callable[[], None] | None,
) -> None:
    versions = VersionManager(project_dir)
    resources = [(kind, uid) for uid in removed_ids for kind in ENTRY_MEDIA_RESOURCE_TYPES]
    with formal_write_transaction(versions.versions_file):
        history = versions.resource_records(resources)
        candidates = [
            path for uid in removed_ids for path in (*entry_media_paths(uid), *entry_derived_paths(episode, uid))
        ]
        candidates.extend(versions.snapshot_files(history))
        files = _existing_project_files(project_dir, candidates)
        from lib.material.work_files import archived_remote_files

        remote = archived_remote_files(history)
        script = f"scripts/{filename}"
        archived = {script: before[script]}
        if history:
            archived["versions/versions.json"] = json.dumps(history, ensure_ascii=False).encode()
        record = project_trash.record_deletion(
            project_dir,
            {"kind": SCRIPT_OVERWRITE_KIND, "episode": episode, "path": script},
            files,
            archived_bytes=archived,
            remote_files=tuple(rel for rel in remote if rel in candidates),
            download_only=True,
        )
        try:
            if history:
                versions.detach_resources(_resources(history))
            if then is not None:
                then()
        except BaseException:
            project_trash.withdraw(project_dir, record.id, moved_files=files)
            raise


def trash_entries(
    project_dir: Path,
    *,
    episode: int,
    script_file: str,
    entries: Mapping[str, str],
    before: Mapping[str, bytes],
    removed: Collection[str] = (),
    then: Callable[[], None] | None = None,
) -> list[project_trash.TrashRecord]:
    """Move the files under these entries (number -> entry array key) into the project trash, one deletion record per
    entry, then run ``then``.

    The caller holds the script's lock and the project lock, and calls this in the same critical section as the
    script write, before the artifact manifest is unregistered (pass the unregistration as ``then``), so the manifest
    and version history in the snapshot still carry the entries' registrations; ``before`` is the pre-change content
    of the structure files already rewritten in the same critical section (script, ``project.json``). ``removed`` are
    the entries among them that were structurally removed; they get records even without files. If any step fails,
    the records created so far are withdrawn and version history returns to its pre-call state; the exception is
    raised as usual and the caller's write transaction rolls back the script.
    """
    versions = VersionManager(project_dir)
    records: list[project_trash.TrashRecord] = []
    script_before = _script_before(before, script_file)
    detached = []
    shared_snapshot: dict[str, Path] | None = {} if versions.sqlite.path.is_file() else None
    with formal_write_transaction(versions.versions_file):
        try:
            for entry_id, item_kind in entries.items():
                files, history = entry_files(project_dir, episode, entry_id)
                if not files and entry_id not in removed:
                    continue
                obj = {
                    "kind": SCRIPT_ENTRY_KIND,
                    "id": entry_id,
                    "episode": episode,
                    "script_file": script_file,
                    "item_kind": item_kind,
                    **position_snapshot(script_before, entry_id),
                }
                records.append(
                    project_trash.record_deletion(
                        project_dir,
                        obj,
                        files,
                        snapshot=True,
                        before=before,
                        histories=history,
                        shared_snapshot=shared_snapshot,
                    )
                )
                if shared_snapshot is not None:
                    detached.extend(_resources(history))
                else:
                    versions.detach_resources(_resources(history))
            if detached:
                versions.detach_resources(detached)
            if then is not None:
                then()
        except BaseException:
            for record in reversed(records):
                project_trash.withdraw(project_dir, record.id)
            raise
    return records


def _script_before(before: Mapping[str, bytes], script_file: str) -> Mapping[str, Any]:
    """The pre-rewrite script; empty when unreadable, and the record carries no naming snapshot."""
    try:
        script = json.loads(before.get(f"scripts/{script_file}", b"{}"))
    except ValueError:
        return {}
    return script if isinstance(script, Mapping) else {}


def _resources(history: Mapping[str, Mapping[str, Any]]) -> Iterable[tuple[str, str]]:
    return ((resource_type, resource_id) for resource_type, bucket in history.items() for resource_id in bucket)
