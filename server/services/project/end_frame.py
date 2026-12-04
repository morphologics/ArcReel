"""Service layer for setting and clearing a shot's end frame snapshot.

The end frame is a persistent user-intent property of the shot (``end_frame_image``), not a runtime output, so it
does not go into ``generated_assets``. The two setting channels (upload any image / give the relative path of an
existing image in the project) converge on the same landing point here: normalized to PNG, then the snapshot is
copied to ``end_frames/scene_{id}.png``, and the script entry only stores that fixed relative path. Source image and
snapshot are thereby fully decoupled: regenerating, rolling back or deleting the source image cannot touch the set
end frame, and dangling references cannot exist structurally.

Setting writes the snapshot file + writes the field; clearing moves the snapshot file into the project trash +
empties the field; each completes entirely within the critical section of the same script lock
(`ProjectManager.locked_script`), mutually exclusive with the other, so there is no interleaving where one side
finishes writing the file and the other deletes it before the field is written back, structurally ruling out
dangling references. If it fails inside the critical section because the target shot was deleted mid-flight, the
whole write-back is skipped, leaving no half state.

`locked_script` completes script persistence inside the lock, and the lock is released before validation/save
exceptions propagate to the caller, so filesystem side effects (writing / deleting the snapshot) cannot be rolled
back directly with a try/except outside the lock; that rollback would itself clash with another concurrent request
that successfully saved in the same gap. Compensation instead re-acquires the lock and does a conditional rollback
based on "is this shot's operation generation still the one before the failure" (see
`_restore_after_persist_failure`), undoing only its own effects and not overwriting others' saved results.
Generation rather than file content: content comparison has a degenerate-value problem: another concurrent clear
also leaves the file "absent", indistinguishable from the expected content of "nobody took over" (None), so the
result of a concurrent clear would be misjudged as nobody taking over, and the rollback would produce an orphan file
that should not exist. The generation is incremented on every entry into the critical section, whether or not that
operation eventually succeeds; if anyone entered the critical section between this failure and the rollback
re-acquiring the lock, the generation must have advanced, which reliably decides whether to skip. Orphan snapshot
files (e.g. the process killed after the file is written but before the lock is released) may still remain; they are
harmless, consistent with the current state of storyboards, and no cleanup mechanism is added.

The generation key must normalize the script file name with `ProjectManager.normalize_script_filename`:
`episode_1.json` and `scripts/episode_1.json` are valid aliases of the same script; without normalization the two
aliases would each produce a generation key, and concurrent requests operating on the same shot via different
aliases could not see each other. Normalization calls the public entry of `ProjectManager` rather than replicating
its internal rules in this file, so upstream changes (e.g. supporting a new alias form) do not make the two places
drift silently and split the generation key again.

The rollback baseline (`old_bytes`) must be read after acquiring the script lock and before the mutation, not
pre-read outside the lock: if pre-read outside the lock and another concurrent write succeeded in saving before this
operation, it would read stale content older than "before the operation", and on failure would overwrite that
successful write with it, even though the generation check itself is fine.

The "compensable" mark (`entered`) must be set only *after the baseline read succeeds*, not before: if set before,
when reading the baseline itself fails (permission / transient IO error) `old_bytes` is still the initial `None`,
and compensation would misjudge "read failed" as "the target file did not exist", then unlink an existing snapshot
this operation never touched.

Advancing the operation generation (`_advance_shot_generation`) must happen after the shot is matched, right before
the first file mutation, not earlier: if advanced earlier, a request that exits empty-handed because the shot was
not found would also advance the generation, so another request in the same time window that genuinely failed to
persist and is waiting to re-acquire the lock for compensation would misjudge this empty-handed exit as "taken over,
own state consistent" and skip rollback, leaving its own half-done effects from before the failure on disk.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from pathlib import Path

from lib.infra.async_thread import run_sync_transaction
from lib.infra.image_utils import normalize_storyboard_upload
from lib.infra.json_io import domain_error_on_value_error
from lib.infra.path_safety import PathTraversalError, safe_join
from lib.material.work_files import local_work_files
from lib.project.media_trash import trash_end_frame
from lib.project.project_change_hints import ProjectChangeSource, project_change_source
from lib.project.project_manager import ProjectManager, get_project_manager, is_reference_video_project
from lib.project.resource_paths import END_FRAME_RESOURCE_TYPE, resource_relative_path
from lib.script.storyboard_sequence import find_storyboard_item, get_storyboard_items
from server.services.currency.upload_finalize import UPLOAD_IMAGE_MAX_BYTES, write_bytes_atomic

logger = logging.getLogger(__name__)

_ShotKey = tuple[str, str, str]
_generation_lock = threading.Lock()
_shot_generations: dict[_ShotKey, int] = {}


def _current_shot_generation(key: _ShotKey) -> int:
    with _generation_lock:
        return _shot_generations.get(key, 0)


def _advance_shot_generation(key: _ShotKey) -> int:
    """Advance this shot's operation generation and return the new value. Called inside the critical section, before
    the mutation; regardless of later failure, it represents "an operation entered the critical section", which the
    failing side's compensating rollback uses to decide whether it was taken over.
    """
    with _generation_lock:
        generation = _shot_generations.get(key, 0) + 1
        _shot_generations[key] = generation
        return generation


class EndFrameError(Exception):
    """Domain error of end frame operations. The router layer translates it into an HTTP response by (status_code, key,
    params).
    """

    def __init__(self, key: str, *, status_code: int = 400, **params: object):
        super().__init__(key)
        self.key = key
        self.status_code = status_code
        self.params = params


def _locate_shot(
    project_name: str,
    script_file: str,
    shot_id: str,
    *,
    projects: ProjectManager | None = None,
) -> Path:
    """Validate that this shot can have an end frame set and return the absolute project path; raise a domain error
    when it cannot.

    The reference-to-video path has no concept of first/last frames and always refuses. The check is made by the
    project.json generation mode (``is_reference_video_project``), not the script-level ``generation_mode`` stamp:
    script skeletons of the ad content mode do not carry that stamp (see ``script_generator``), and looking only at
    the script would let the "ad + reference-to-video" combination through, letting the user set an end frame that
    generation never consumes. All content modes share this rule.
    """
    manager = projects or get_project_manager()
    try:
        project_path = manager.get_project_path(project_name)
    except FileNotFoundError as exc:
        raise EndFrameError("project_not_found", status_code=404, name=project_name) from exc
    except ValueError as exc:
        raise EndFrameError("invalid_project_name", status_code=400, name=project_name) from exc

    # A corrupted script file (JSON syntax error or non-UTF-8 bytes) must not be misjudged as an "invalid
    # script_file"; it is handled as 500 by the fallback branch of _translated_errors
    with domain_error_on_value_error(
        lambda _exc: EndFrameError("invalid_script_file", status_code=400, name=script_file),
        extra_passthrough=(UnicodeDecodeError,),
    ):
        script = manager.load_script(project_name, script_file)

    try:
        project = manager.load_project(project_name)
    except FileNotFoundError as exc:
        raise EndFrameError("project_not_found", status_code=404, name=project_name) from exc
    if is_reference_video_project(project):
        raise EndFrameError("end_frame_reference_video_unsupported")

    items, id_field, _, _, _ = get_storyboard_items(script)
    if find_storyboard_item(items, id_field, shot_id) is None:
        raise EndFrameError("segment_not_found", status_code=404, id=shot_id)
    return project_path


def _snapshot_target(project_path: Path, shot_id: str) -> tuple[Path, str]:
    """Return the end frame snapshot's (absolute path, project-relative path); raise a domain error when the path built
    from shot_id goes out of bounds.
    """
    relative = resource_relative_path(END_FRAME_RESOURCE_TYPE, shot_id)
    try:
        target = safe_join(project_path, relative)
    except PathTraversalError as exc:
        raise EndFrameError("invalid_resource_id", resource_id=shot_id) from exc
    return target, relative


class _RollbackDone(Exception):
    """Sentinel: marks that the compensation branch has finished, used to skip the normal script write-back when
              `locked_script` exits.

    `locked_script` is based on `@contextmanager`: whether the `with` body falls out normally or `return`s, the
    generator continues to run `_write_script_unlocked` after `yield`. Compensation only changes the snapshot file
    and never reads or changes `script`; falling out normally would trigger a redundant save (also updating
    `metadata["updated_at"]`, triggering project sync and change events, and on failure being misrecorded as
    "rollback failed" by the `except Exception` here). Raising this sentinel exception makes the generator re-raise
    directly at `yield`, bypassing the write-back; the `except _RollbackDone: pass` below swallows it.
    """


def _restore_after_persist_failure(
    manager: ProjectManager,
    project_name: str,
    script_file: str,
    target: Path,
    old_bytes: bytes | None,
    key: _ShotKey,
    expected_generation: int,
) -> None:
    """Compensation after script persistence fails: conditionally roll back the snapshot file within a new script lock
    critical section.

    Compensation itself must re-acquire the lock: `locked_script` completes persistence inside the lock, and the
    lock is released before the exception propagates; writing back the caller's old bytes directly outside the lock
    would clash with another concurrent request that successfully saved in the same gap.
    Before rolling back, use `expected_generation` to recheck whether this shot's operation generation is still the
    one before this failure: if so, nobody entered the critical section in the meantime and rollback is safe; if it
    advanced, a concurrent operation has taken over (whether it succeeded or not), the current state may already be
    consistent, and rolling back would only overwrite its results with stale bytes, so skip it.
    """
    try:
        with manager.locked_script(project_name, script_file):
            if _current_shot_generation(key) != expected_generation:
                raise _RollbackDone
            if old_bytes is not None:
                write_bytes_atomic(old_bytes, target)
            else:
                target.unlink(missing_ok=True)  # hard-delete: rollback -- 设置尾帧失败时移除本次新建的快照
            raise _RollbackDone
    except _RollbackDone:
        pass
    except Exception:
        logger.exception(
            "End-frame snapshot rollback failed: project=%s script=%s target=%s (see the previous traceback for the original persistence error)",
            project_name,
            script_file,
            target,
        )


def _write_snapshot_and_field(
    project_name: str,
    script_file: str,
    shot_id: str,
    target: Path,
    png_bytes: bytes,
    relative: str,
    *,
    projects: ProjectManager | None = None,
    change_source: ProjectChangeSource = "webui",
) -> None:
    """Complete "write snapshot file + write field" within the script lock critical section, mutually exclusive with
    clearing.

    When script persistence fails (validation/save exception), restore the snapshot file to its pre-operation state;
    otherwise, although the field write is rolled back, the old content of the snapshot file has been silently
    replaced, and the caller gets a failure response without seeing that content was lost.
    Old bytes must be read after acquiring the script lock and before writing: if pre-read outside the lock and
    another concurrent write queued before this operation succeeded in saving first, the pre-read would be stale
    content older than "before the operation", and on failure it would overwrite that successful write.
    """
    manager = projects or get_project_manager()
    key = (project_name, ProjectManager.normalize_script_filename(script_file), shot_id)
    generation = 0
    old_bytes: bytes | None = None
    entered = False
    try:
        with project_change_source(change_source), manager.locked_script(project_name, script_file) as script:
            old_bytes = target.read_bytes() if target.exists() else None
            items, id_field, _, _, _ = get_storyboard_items(script)
            matched = find_storyboard_item(items, id_field, shot_id)
            if matched is None:
                raise EndFrameError("segment_not_found", status_code=404, id=shot_id)
            generation = _advance_shot_generation(key)
            entered = True
            write_bytes_atomic(png_bytes, target)
            matched[0]["end_frame_image"] = relative
    except EndFrameError:
        raise
    except BaseException:
        if entered:
            _restore_after_persist_failure(manager, project_name, script_file, target, old_bytes, key, generation)
        raise


def _clear_snapshot_and_field(
    project_name: str,
    script_file: str,
    shot_id: str,
    target: Path,
    *,
    projects: ProjectManager | None = None,
    change_source: ProjectChangeSource = "webui",
) -> None:
    """Complete "empty the field + move the snapshot file into the project trash" within the script lock critical
    section, mutually exclusive with setting.

    The snapshot file is moved into the trash only after the script is written back, so if script persistence fails
    it is still in place; compensation still writes back conditionally by generation, ensuring the field does not
    point to a missing file after rollback. Old bytes must be read after acquiring the script lock, for the same
    reason as `_write_snapshot_and_field`.
    """
    manager = projects or get_project_manager()
    key = (project_name, ProjectManager.normalize_script_filename(script_file), shot_id)
    generation = 0
    old_bytes: bytes | None = None
    entered = False
    trash = False

    def prepare_trash(script: dict) -> Callable[[Path], None] | None:
        # The deletion record is created after the script write-back, inside the same project lock: if any step fails,
        # the script is rolled back and the snapshot stays in place.
        if not trash:
            return None

        def record(_output: Path) -> None:
            trash_end_frame(manager.get_project_path(project_name), key[1], shot_id, script)

        return record

    try:
        with (
            project_change_source(change_source),
            manager.locked_script(project_name, script_file, prepare_on_commit=prepare_trash) as script,
        ):
            old_bytes = target.read_bytes() if target.exists() else None
            items, id_field, _, _, _ = get_storyboard_items(script)
            matched = find_storyboard_item(items, id_field, shot_id)
            if matched is None:
                raise EndFrameError("segment_not_found", status_code=404, id=shot_id)
            generation = _advance_shot_generation(key)
            entered = True
            matched[0]["end_frame_image"] = None
            trash = target.is_file() and not target.is_symlink()
    except EndFrameError:
        raise
    except BaseException:
        if entered:
            _restore_after_persist_failure(manager, project_name, script_file, target, old_bytes, key, generation)
        raise


def read_project_image(project_path: Path, source_path: str) -> bytes:
    """Read the bytes of an existing image in the project; raise a domain error when the path is out of bounds, the
    file is missing or over the limit.

    The source subdirectory is not restricted: storyboard images / characters / scenes / grid crops can all be
    chosen directly; out-of-bounds protection is handled uniformly by ``safe_join`` (same rule as data_validator's
    path field validation).

    Reading is bounded by the same limit as the upload channel (``UPLOAD_IMAGE_MAX_BYTES``) rather than reading
    everything into memory, so a legitimately existing large file in the project (e.g. a video) chosen as the image
    source does not cause unbounded memory use.
    """
    normalized = source_path.strip().replace("\\", "/")
    if not normalized:
        raise EndFrameError("invalid_end_frame_source", path=source_path)
    try:
        resolved = safe_join(project_path, normalized)
    except PathTraversalError as exc:
        raise EndFrameError("invalid_end_frame_source", path=source_path) from exc
    if not resolved.is_file():
        raise EndFrameError("end_frame_source_not_found", status_code=404, path=normalized)
    with resolved.open("rb") as f:
        content = f.read(UPLOAD_IMAGE_MAX_BYTES + 1)
    if len(content) > UPLOAD_IMAGE_MAX_BYTES:
        raise EndFrameError(
            "end_frame_source_too_large", max_mb=UPLOAD_IMAGE_MAX_BYTES // (1024 * 1024), path=normalized
        )
    return content


async def _apply_snapshot(
    *,
    project_path: Path,
    project_name: str,
    script_file: str,
    shot_id: str,
    content: bytes,
    projects: ProjectManager | None = None,
    change_source: ProjectChangeSource = "webui",
) -> str:
    """Shared landing point of the two setting channels: normalize to PNG -> write the fixed path -> write back the
    field; returns the relative path.

    Changing the image overwrites the same path in place: the field value is unchanged, and the frontend cache-busts
    by the asset fingerprint.
    """
    target, relative = _snapshot_target(project_path, shot_id)

    try:
        png_bytes = await asyncio.to_thread(normalize_storyboard_upload, content)
    except ValueError as exc:
        raise EndFrameError("invalid_image_file") from exc

    await run_sync_transaction(
        lambda: _write_snapshot_and_field(
            project_name,
            script_file,
            shot_id,
            target,
            png_bytes,
            relative,
            projects=projects,
            change_source=change_source,
        )
    )
    return relative


async def set_end_frame_from_bytes(
    *,
    project_name: str,
    script_file: str,
    shot_id: str,
    content: bytes,
    projects: ProjectManager | None = None,
    change_source: ProjectChangeSource = "webui",
) -> str:
    """Upload channel: save the uploaded image bytes as this shot's end frame snapshot."""
    project_path = await run_sync_transaction(
        lambda: _locate_shot(project_name, script_file, shot_id, projects=projects)
    )
    return await _apply_snapshot(
        project_path=project_path,
        project_name=project_name,
        script_file=script_file,
        shot_id=shot_id,
        content=content,
        projects=projects,
        change_source=change_source,
    )


async def set_end_frame_from_project_image(
    *,
    project_name: str,
    script_file: str,
    shot_id: str,
    source_path: str,
    projects: ProjectManager | None = None,
    change_source: ProjectChangeSource = "webui",
) -> str:
    """项目内选图通道：读源图字节后走与上传完全相同的归一 + 快照落点。

    源图是缓存已清理的远端内容版本时，读取前先从对象存储取回并校验摘要；尾帧快照本身始终保存在本地。
    """
    project_path = await run_sync_transaction(
        lambda: _locate_shot(project_name, script_file, shot_id, projects=projects)
    )
    async with local_work_files(project_path, [source_path.strip().replace("\\", "/")]):
        content = await asyncio.to_thread(read_project_image, project_path, source_path)
    return await _apply_snapshot(
        project_path=project_path,
        project_name=project_name,
        script_file=script_file,
        shot_id=shot_id,
        content=content,
        projects=projects,
        change_source=change_source,
    )


async def clear_end_frame(
    *,
    project_name: str,
    script_file: str,
    shot_id: str,
    projects: ProjectManager | None = None,
    change_source: ProjectChangeSource = "webui",
) -> None:
    """Clear a shot's end frame: within the same script lock critical section, empty the field and move the snapshot
    file into the project trash, mutually exclusive with setting.
    """
    project_path = await run_sync_transaction(
        lambda: _locate_shot(project_name, script_file, shot_id, projects=projects)
    )
    target, _ = _snapshot_target(project_path, shot_id)
    await run_sync_transaction(
        lambda: _clear_snapshot_and_field(
            project_name,
            script_file,
            shot_id,
            target,
            projects=projects,
            change_source=change_source,
        )
    )
