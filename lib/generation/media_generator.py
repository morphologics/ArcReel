"""
MediaGenerator middle layer

Wraps GeminiClient + VersionManager, providing version management that is "transparent to callers".
Callers only pass project_path and resource_id, and version management happens automatically.

Covered resource types:
- storyboards: storyboard images (scene_E1S01.png)
- videos: videos (scene_E1S01.mp4)
- grids: grid images (grid_xxx.png)
"""

import asyncio
import hashlib
import logging
import os
import tempfile
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, cast

from PIL import Image

if TYPE_CHECKING:
    from arcreel_market_core.video_backend_contract import (
        VideoAudioMode,
        VideoGenerationResult,
    )
    from lib.asset_library.generation_inputs import ReferenceAssetChoice, ReferenceImageSource
    from lib.backends.audio_backends.base import AudioBackend
    from lib.backends.image_backends.base import ImageBackend
    from lib.capabilities.kernel import CapabilitySnapshot
    from lib.config.resolver import ConfigResolver
    from lib.references.reference_compression import CompressedRef, PayloadLimits, ReferenceSpec

from lib.artifacts.version_manager import (
    GENERATION_CALL_VERSION_FIELD,
    GENERATION_TASK_VERSION_FIELD,
    PaidVersionCommit,
    VersionManager,
)
from lib.backends.gemini_shared import RateLimiter
from lib.backends.providers import CallPurpose, CallType, require_provider_pair
from lib.backends.video_capabilities import billed_audio_for_request
from lib.billing.ledger import Ledger
from lib.config.service import DEFAULT_VIDEO_POLL_TIMEOUT_SECONDS
from lib.db.base import DEFAULT_USER_ID
from lib.generation.deleted_target import trash_result_if_target_deleted
from lib.generation.video_request_facts import DEFAULT_PLANNED_DURATION_SECONDS
from lib.infra.async_thread import run_noninterruptible_sync, run_sync_transaction
from lib.infra.path_safety import PathTraversalError, safe_join
from lib.project.resource_paths import resource_relative_path
from lib.speech.audio_utils import probe_reference_audio_total_seconds

logger = logging.getLogger(__name__)


def task_media_staging_path(output_path: Path, task_id: str) -> Path:
    """Return the bounded, deterministic formal-output path owned by one task."""

    if not task_id:
        raise ValueError("formal media output requires a task_id")
    token = hashlib.sha256(task_id.encode("utf-8")).hexdigest()
    return output_path.with_name(f".{token}.task-output{output_path.suffix}")


def _is_junction(path: Path) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction is not None and isjunction(path))


def task_video_staging_path(output_path: Path, task_id: str) -> Path:
    """Compatibility name for video task staging."""

    return task_media_staging_path(output_path, task_id)


def task_image_staging_path(output_path: Path, task_id: str) -> Path:
    """Return the bounded staging path for one formal image task."""

    return task_media_staging_path(output_path, task_id)


def _remove_task_staging_path(path: Path) -> None:
    """Remove a task-owned staging entry without traversing links or arbitrary directories."""

    if path.is_symlink():
        path.unlink(missing_ok=True)  # hard-delete: temp -- 生成任务的暂存输出
    elif _is_junction(path):
        path.rmdir()  # hard-delete: temp -- 生成任务的暂存目录
    elif os.path.lexists(path):
        if not path.is_file():
            raise ValueError("formal media staging path is not a regular file")
        path.unlink()  # hard-delete: temp -- 生成任务的暂存输出


_remove_task_video_staging_path = _remove_task_staging_path


def cleanup_staged_video_output(
    project_path: Path,
    resource_type: str,
    resource_id: str,
    task_id: str,
) -> None:
    """Remove the deterministic interrupted output owned by one video task."""

    output_path = safe_join(project_path, resource_relative_path(resource_type, resource_id))
    _remove_task_video_staging_path(task_video_staging_path(output_path, task_id))


async def _discard_staged_output(path: Path | None) -> None:
    """Delete the staging file in a worker thread, returning only after the deletion settles.

    Only used on wrap-up and failure paths: it introduces no new cancellation point; the success path returns its result as
    usual and the failure path propagates the original exception as usual.
    """

    if path is not None:
        await run_noninterruptible_sync(path.unlink, missing_ok=True)  # hard-delete: temp -- 生成任务的暂存输出


@asynccontextmanager
async def _remove_staged_output_on_error(path: Path | None):
    """Remove a formal-output staging file whenever the guarded operation aborts."""

    try:
        yield
    except BaseException:
        await _discard_staged_output(path)
        raise


def _is_413(exc: BaseException) -> bool:
    """Recognise request body too large (HTTP 413).

    First extract the status code from common exception attributes: ``status_code`` (OpenAI/xai SDK + normalised
    vidu/dashscope) / ``response.status_code`` (httpx.HTTPStatusError) / ``code`` (google-genai APIError) -- covering the
    default provider gemini and the various SDK backends, not just httpx (consistent with the status code extraction in
    lib/backends/video_backends/ark.py). When the status code is missing fall back to phrase matching, but not the bare
    "413" substring -- to avoid false hits on byte counts / request IDs (like "41300 bytes").
    """
    if getattr(getattr(exc, "request", None), "method", None) in {"GET", "HEAD"}:
        return False
    status = (
        getattr(exc, "status_code", None)
        or getattr(getattr(exc, "response", None), "status_code", None)
        or getattr(exc, "code", None)
    )
    # Defensive int conversion: some SDKs / mocks may give the status code as the string "413",
    # and a direct ``== 413`` would always be False; non-numeric status codes fall back to the phrase matching below.
    try:
        if status is not None and int(status) == 413:
            return True
    except (ValueError, TypeError):
        pass
    msg = str(exc).lower()
    return "request entity too large" in msg or "payload too large" in msg


# Accounting segment_id decision: whether resource_id may serve as segment_id is decided at this single point by an
# allowlist of resource_types per call_type; all three accounting paths image/video/audio go through it.
# `SEGMENT_RESOURCE_TYPES` in the frontend's `frontend/src/components/usage/usage-record-view.ts` holds the same allowlist,
# used to decide shot labels on in-progress task rows; when adding or removing resource types here, change that one too,
# otherwise the target labels while the task is running and after it is persisted won't match.
_SEGMENT_ID_ALLOWED_RESOURCE_TYPES: dict[CallType, frozenset[str]] = {
    "image": frozenset({"storyboards", "videos", "grids"}),
    "video": frozenset({"storyboards", "videos", "reference_videos"}),
}


def segment_id_for(call_type: CallType, resource_type: str, resource_id: str) -> str | None:
    """Decide segment_id from the accounting call type and resource type; audio has no allowlist and is passed through unconditionally."""
    if call_type == "audio":
        return resource_id
    allowed = _SEGMENT_ID_ALLOWED_RESOURCE_TYPES.get(call_type)
    if allowed is None:
        raise ValueError(f"unknown ledger channel: {call_type!r}")
    return resource_id if resource_type in allowed else None


def _project_relative_path(
    project_path: Path,
    value: object,
    reference_sources: Mapping[str, Path] | None = None,
    *,
    external_name_only: bool = False,
) -> str | None:
    """把调用记录里的一个文件路径（输入素材或产物）归一为项目内相对路径（POSIX 分隔符）。

    读侧要拿它在项目里定位文件，且数据根挪位后记录仍须有效，故一律相对项目根；
    冻结副本先按 reference_sources 还原来源。项目外路径默认保留原样，external_name_only 为 True 时只保留文件名。
    非路径值（PIL Image 等）返回 None。
    """
    if not isinstance(value, (str, Path)):
        return None
    path = (reference_sources or {}).get(str(value), Path(value))
    try:
        # Take absolute paths on both sides before computing the relative path: normalisation works even when the project root or material path is relative (local debugging, CLI).
        return path.absolute().relative_to(project_path.absolute()).as_posix()
    except ValueError:
        return path.name if external_name_only else path.as_posix()


def _ledger_inputs(**sections: object) -> dict[str, Any] | None:
    """The ``inputs`` value with empty groups dropped; None when all are empty, so the accounting column stays empty instead of holding an empty object."""
    kept = {key: value for key, value in sections.items() if value not in (None, [], {})}
    return kept or None


def _aligned_reference_asset_uris(
    backend: object,
    reference_images: list[Path] | None,
    asset_uris: list[str | None] | None,
    *,
    model: str,
) -> list[str | None] | None:
    """校验与参考图对齐的素材引用；没有任何一项时返回 None，请求照常只发图片内容。

    素材引用只能交给对参考图槽位声明了素材引用的 backend：其余 backend 不读这个字段，会悄悄改发图片内容。
    """
    from lib.backends.provider_assets import REFERENCE_IMAGE_ROLE, provider_asset_roles

    if asset_uris is None or not any(asset_uris):
        return None
    if len(asset_uris) != len(reference_images or []):
        raise ValueError("reference_image_asset_uris must align with reference_images")
    if REFERENCE_IMAGE_ROLE not in provider_asset_roles(backend):
        raise ValueError(f"video backend model {model} does not accept provider asset references")
    return list(asset_uris)


def _merge_result_provenance(version_metadata: dict[str, Any], result: "VideoGenerationResult") -> None:
    """Merge facts only known after generating once into the version metadata, before saving.

    The rest of the metadata is finalised before submission (it is part of the request), while the seed actually sent and
    the fingerprint of the workflow actually sent only exist after the backend finishes -- ComfyUI's ``policy: "random"`` is
    randomised at the moment of submission, and if not written down this version can never be reproduced.

    ``seed`` is only overwritten when the backend reports the value actually sent: most channels echo the one from the
    request, so overwriting is an identity; for those reporting a value different from the request (the provider decides the
    seed itself), what is written down is the one really used for generation.
    """
    if result.seed is not None:
        version_metadata["seed"] = result.seed
    version_metadata.update(result.provenance or {})


def _collect_result_warnings(warnings: list[dict[str, Any]] | None, result: "VideoGenerationResult") -> None:
    """Merge notes produced by the backend during execution into the caller's collector, which puts them into the task's ``result.warnings``.

    The collector is passed in by the caller rather than returned from here: both video paths return a fixed four-tuple,
    and adding a slot would ripple to every call site and a batch of test cases, while the callers already each hold a
    warning list to be put into the result.
    """
    if warnings is None or not result.warnings:
        return
    warnings.extend(dict(warning) for warning in result.warnings)


def _generation_link(task_id: str | None, call_id: int | None) -> dict[str, Any]:
    """Version metadata linking a version to the queue task and the ledger call that produced it (API G16); empty for
    direct calls without a task, which keep the time-based match.

    把版本与产出它的队列任务和账本调用关联起来的版本元数据（API G16）；无任务的直接调用为空，仍按时间匹配。"""
    if task_id is None:
        return {}
    link: dict[str, Any] = {GENERATION_TASK_VERSION_FIELD: task_id}
    if call_id is not None:
        link[GENERATION_CALL_VERSION_FIELD] = call_id
    return link


def _commit_formal_image_output(
    commit_formal_output: Callable[[Path, Path, Mapping[str, Any]], int],
    staged_output_path: Path,
    output_path: Path,
    metadata: Mapping[str, Any],
) -> int:
    """Validate the staging artifact and commit the final image in a worker thread; delete staging after a successful commit."""

    if not staged_output_path.is_file():
        raise RuntimeError("image backend completed without a regular staged output file")
    new_version = commit_formal_output(staged_output_path, output_path, metadata)
    if type(new_version) is not int or new_version < 1:
        raise RuntimeError("formal image commit did not return a positive version")
    staged_output_path.unlink(missing_ok=True)  # hard-delete: temp -- 提交后的暂存输出
    return new_version


class MediaGenerator:
    """
    Media generator middle layer

    Wraps GeminiClient + VersionManager, providing automatic version management.
    """

    def __init__(
        self,
        project_path: Path,
        rate_limiter: RateLimiter | None = None,
        image_backend: Optional["ImageBackend"] = None,
        video_backend=None,
        audio_backend: Optional["AudioBackend"] = None,
        *,
        config_resolver: Optional["ConfigResolver"] = None,
        user_id: str = DEFAULT_USER_ID,
        image_provider_id: str | None = None,
        video_provider_id: str | None = None,
        audio_provider_id: str | None = None,
        image_snapshot: "CapabilitySnapshot | None" = None,
        video_snapshot: "CapabilitySnapshot | None" = None,
        video_limits: tuple[int, int] | None = None,
    ):
        """
        Initialise MediaGenerator

        Args:
            project_path: project root directory path
            rate_limiter: optional rate limiter instance
            image_backend: optional ImageBackend instance (for image generation)
            video_backend: optional VideoBackend instance (for video generation)
            audio_backend: optional AudioBackend instance (for speech synthesis)
            config_resolver: ConfigResolver instance, for reading config at runtime
            user_id: user ID
            image_provider_id: image registry provider_id. Both the basis for resolving the per-provider limit of
                reference image compression and the single source of truth for the accounting provider of this lane.
                Must be a registry id (e.g. "gemini-aistudio"), not backend.name; provided as a pair with
                image_backend, raises if either is missing
            video_provider_id: video registry provider_id (same as above, for I2V/R2V and video accounting)
            audio_provider_id: audio registry provider_id (for narration voiceover accounting), paired with audio_backend


        Args:
        """
        require_provider_pair("image", image_backend, image_provider_id)
        require_provider_pair("video", video_backend, video_provider_id)
        require_provider_pair("audio", audio_backend, audio_provider_id)

        self.project_path = Path(project_path)
        self.project_name = self.project_path.name
        self._rate_limiter = rate_limiter
        self._image_backend = image_backend
        self._image_snapshot = image_snapshot
        self._video_backend = video_backend
        self._audio_backend = audio_backend
        self._config = config_resolver
        self._user_id = user_id
        self._image_provider_id = image_provider_id
        self._video_snapshot = video_snapshot
        self._video_limits = video_limits
        self._video_provider_id = video_provider_id
        self._audio_provider_id = audio_provider_id
        self.versions = VersionManager(project_path)

        self.ledger = Ledger()

    @staticmethod
    def _prepare_video_output(
        output_path: Path,
        *,
        formal_output: bool,
        task_id: str | None,
    ) -> tuple[Path | None, Path]:
        """Return an optional same-directory staging path and the path the backend must write."""

        if not formal_output:
            return None, output_path
        if task_id is None:
            raise ValueError("formal video output requires a task_id")
        staged_output_path = task_video_staging_path(output_path, task_id)
        # A process can die after the backend starts writing. Reusing one task-addressable path bounds crash residue
        # and removes the prior attempt before normal generation or resume writes the same provider result again.
        _remove_task_video_staging_path(staged_output_path)
        return staged_output_path, staged_output_path

    @staticmethod
    def _prepare_image_output(
        output_path: Path,
        *,
        formal_output: bool,
        task_id: str | None,
    ) -> tuple[Path | None, Path]:
        """Return the task staging path that the image backend may write."""

        if not formal_output:
            return None, output_path
        # Direct calls (not queue tasks) have no queue identity: give a one-off staging identity, without faking a task_id
        # -- the task_id written by accounting must be findable in tasks, and if one can't be produced leave it empty.
        staging_token = task_id or f"inline-{uuid.uuid4().hex}"
        staged_output_path = task_image_staging_path(output_path, staging_token)
        _remove_task_staging_path(staged_output_path)
        return staged_output_path, staged_output_path

    def _prepare_image_target_sync(
        self,
        *,
        resource_type: str,
        resource_id: str,
        formal_output: bool,
        task_id: str | None,
        prompt: str,
        tracked_metadata: Mapping[str, Any],
    ) -> tuple[Path, Path | None, Path]:
        """Locate the image output in a worker thread: create directories, clean up this task's staging, register untracked old files."""

        output_path = self._get_output_path(resource_type, resource_id)
        self._ensure_parent_dir(output_path)
        staged_output_path, backend_output_path = self._prepare_image_output(
            output_path,
            formal_output=formal_output,
            task_id=task_id,
        )
        if staged_output_path is None and output_path.exists():
            self.versions.ensure_current_tracked(
                resource_type=resource_type,
                resource_id=resource_id,
                current_file=output_path,
                prompt=prompt,
                **tracked_metadata,
            )
        return output_path, staged_output_path, backend_output_path

    def _prepare_video_target_sync(self, resource_type: str, resource_id: str, *, track_existing: bool) -> Path:
        """Locate the video output and create directories in a worker thread; with ``track_existing``, register untracked old files.

        The prompt / duration / provider options here all belong to the new request about to be made, and must not be written
        onto a legacy current of unknown origin; otherwise after the new artifact is rejected and rolled back, the old video
        would pose as the new request's tier and later be wrongly treated as a reusable final video. Unknown facts stay
        unknown; the new artifact registers the full request metadata at add_version.
        """

        output_path = self._get_output_path(resource_type, resource_id)
        self._ensure_parent_dir(output_path)
        if track_existing and output_path.exists():
            self.versions.ensure_current_tracked(
                resource_type=resource_type,
                resource_id=resource_id,
                current_file=output_path,
                prompt="",
            )
        return output_path

    def _prepare_audio_staging_sync(self, resource_id: str) -> tuple[Path, Path]:
        """Locate the audio output in a worker thread, and reserve a unique staging filename in the same directory (leaving no placeholder file)."""

        output_path = self._get_output_path("audio", resource_id)
        self._ensure_parent_dir(output_path)
        fd, staged_name = tempfile.mkstemp(
            prefix=f".{output_path.stem}.",
            suffix=output_path.suffix,
            dir=output_path.parent,
        )
        os.close(fd)
        staged_path = Path(staged_name)
        staged_path.unlink()  # hard-delete: temp -- mkstemp 占位文件
        return output_path, staged_path

    def _commit_video_output_version_sync(
        self,
        *,
        resource_type: str,
        resource_id: str,
        prompt: str,
        output_path: Path,
        staged_output_path: Path | None,
        duration_seconds: int,
        version_metadata: Mapping[str, Any],
        commit_formal_output: Callable[[Path, Path, int, Mapping[str, Any]], PaidVersionCommit] | None = None,
    ) -> PaidVersionCommit:
        """Register a normal or resumed video through one identical formal-output commit path."""

        if staged_output_path is None:
            return PaidVersionCommit(
                version=self.versions.add_version(
                    resource_type=resource_type,
                    resource_id=resource_id,
                    prompt=prompt,
                    source_file=output_path,
                    duration_seconds=duration_seconds,
                    **version_metadata,
                ),
                selected=True,
            )
        try:
            if commit_formal_output is not None:
                return commit_formal_output(
                    staged_output_path,
                    output_path,
                    duration_seconds,
                    version_metadata,
                )
            self.versions.commit_staged_paid_version(
                resource_type=resource_type,
                resource_id=resource_id,
                prompt=prompt,
                staged_file=staged_output_path,
                current_file=output_path,
                select_current=False,
                duration_seconds=duration_seconds,
                **version_metadata,
            )
            raise RuntimeError("formal video output requires an artifact commit callback")
        finally:
            staged_output_path.unlink(missing_ok=True)  # hard-delete: temp -- 提交后的暂存输出

    @staticmethod
    def _attach_formal_video_metadata(
        version_metadata: dict[str, Any],
        *,
        formal_output: bool,
        task_id: str | None,
        video_uri: str | None,
        warnings: list[dict[str, Any]] | None,
    ) -> None:
        if formal_output and task_id is not None:
            version_metadata.update(task_id=task_id, video_uri=video_uri)
            if warnings:
                version_metadata["warnings"] = list(warnings)

    async def _commit_video_output_version(
        self,
        *,
        resource_type: str,
        resource_id: str,
        prompt: str,
        output_path: Path,
        staged_output_path: Path | None,
        duration_seconds: int,
        version_metadata: Mapping[str, Any],
        commit_formal_output: Callable[[Path, Path, int, Mapping[str, Any]], PaidVersionCommit] | None = None,
    ) -> PaidVersionCommit:
        """Run the shared normal/resume disk transaction without blocking the event loop.

        The sync transaction cannot be interrupted safely: if a process-level
        shutdown cancels this coroutine, wait for its thread before propagating so
        the committed selection is never left half-written.
        """

        return await run_noninterruptible_sync(
            self._commit_video_output_version_sync,
            resource_type=resource_type,
            resource_id=resource_id,
            prompt=prompt,
            output_path=output_path,
            staged_output_path=staged_output_path,
            duration_seconds=duration_seconds,
            version_metadata=version_metadata,
            commit_formal_output=commit_formal_output,
        )

    async def _prepare_formal_video_commit(
        self,
        *,
        resource_type: str,
        resource_id: str,
        prompt: str,
        output_path: Path,
        staged_output_path: Path | None,
        duration_seconds: int,
        version_metadata: Mapping[str, Any],
        before_formal_commit: Callable[[Path, int, Mapping[str, Any]], Awaitable[None]] | None,
    ) -> None:
        """Run paid-output validation without losing history when validation aborts."""

        if before_formal_commit is None:
            return
        if staged_output_path is None:
            raise ValueError("before_formal_commit requires formal video output")
        try:
            await before_formal_commit(staged_output_path, duration_seconds, version_metadata)
        except (Exception, asyncio.CancelledError) as failure:
            try:
                await run_noninterruptible_sync(
                    self.versions.commit_staged_paid_version,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    prompt=prompt,
                    staged_file=staged_output_path,
                    current_file=output_path,
                    select_current=False,
                    duration_seconds=duration_seconds,
                    **version_metadata,
                )
            except (Exception, asyncio.CancelledError) as archive_failure:
                failure.add_note(f"paid video history archival also failed: {archive_failure}")
            raise

    async def _trash_if_target_deleted(
        self,
        *,
        resource_type: str,
        resource_id: str,
        staged_file: Path | None,
        task_id: str | None,
        target: tuple[str, str] | None = None,
    ) -> None:
        """After cost settlement and before the final commit, recheck that a queue task's target is still in the project; if
        deleted, move the artifact to the trash and raise.

        See :mod:`lib.generation.deleted_target`. Direct calls without a task identity or staged file are not rechecked.
        """
        if task_id is None or staged_file is None:
            return
        await run_noninterruptible_sync(
            trash_result_if_target_deleted,
            self.project_path,
            resource_type=resource_type,
            resource_id=resource_id,
            staged_file=staged_file,
            target=target,
        )

    def _get_output_path(self, resource_type: str, resource_id: str) -> Path:
        """
        Infer the output path from the resource type and ID

        Args:
            resource_type: resource type (storyboards, videos, characters, clues)

        Returns:
            absolute path of the output file


        Args:

        Returns:
        """
        relative_path = resource_relative_path(resource_type, resource_id)
        try:
            return safe_join(self.project_path, relative_path)
        except PathTraversalError as exc:
            raise ValueError(f"Invalid resource ID: '{resource_id}'") from exc

    def _ensure_parent_dir(self, output_path: Path) -> None:
        """Ensure the output directory exists"""
        output_path.parent.mkdir(parents=True, exist_ok=True)

    async def _reference_limits(self, provider_id: str | None) -> "PayloadLimits":
        """Resolve the PayloadLimits for reference upload copies.

        Without config_resolver (zero-config scenario) -> conservative generic defaults, no DB access. All other cases go to
        ConfigResolver.reference_payload_limits: when provider_id is None it short-circuits internally to the service-layer
        defaults (also without touching the DB), avoiding a second default source in this layer that could drift from the config layer.
        """
        from lib.references.reference_compression import PayloadLimits

        if provider_id == self._video_provider_id and self._video_limits is not None:
            return PayloadLimits(total_max_bytes=self._video_limits[0], single_max_bytes=self._video_limits[1])
        if self._config is None:
            return PayloadLimits()
        total, single = await self._config.reference_payload_limits(provider_id)
        return PayloadLimits(total_max_bytes=total, single_max_bytes=single)

    async def _run_with_reference_compression(
        self,
        *,
        specs: "list[ReferenceSpec]",
        provider_id: str | None,
        build_and_call: "Callable[[list[CompressedRef]], Awaitable[Any]]",
        before_submit: Callable[[], Awaitable[None]] | None = None,
        provider_resubmit_is_unsafe: Callable[[], bool] | None = None,
        reference_sources: Mapping[str, Path] | None = None,
    ) -> Any:
        """Apply proactive compression + precheck downgrade + passive 413 fallback to reference upload copies, then call the backend.

        build_and_call receives the CompressedRef list merged in original order (1:1, count preserved, including pass-through
        items), builds the provider request and returns the backend.generate coroutine. Without reference images it calls once
        directly with no downgrade (a 413 on T2I/T2V has nothing to do with reference images and should not be turned into a floor error).
        """
        from lib.backends.input_limits import reference_image_sources
        from lib.references.reference_compression import (
            LADDER_STEPS,
            ReferencePayloadFloorError,
            compressed_reference_payload,
        )

        submit_boundary_crossed = False

        async def _call_once(compressed: "list[CompressedRef]") -> Any:
            nonlocal submit_boundary_crossed
            if not submit_boundary_crossed:
                # Mark before awaiting so cancellation/failure cannot cause a later retry to rewrite an immutable
                # checkpoint. The caller must abort the whole request when this hook fails.
                submit_boundary_crossed = True
                if before_submit is not None:
                    await before_submit()
            names = {
                item.path: (reference_sources or {}).get(str(spec.source), spec.source)
                for spec, item in zip(specs, compressed, strict=True)
            }
            with reference_image_sources(names):
                return await build_and_call(compressed)

        if not specs:
            return await _call_once([])

        limits = await self._reference_limits(provider_id)
        step = 0
        while True:
            # Compression is CPU-heavy PIL decode/encode + disk writes, and cleaning the temporary directory walks and deletes, so both
            # run in threads, avoiding blocking the worker event loop (heartbeat / SSE / other concurrent channels). The context manager
            # is driven manually: register as soon as __enter__ finishes in the thread, since if a cancel lands during compression the
            # return value is lost, and finally cleans up by the registration. Cleanup is non-interruptible: once the provider has
            # returned, a cancel arriving during cleanup must not lose the paid result. The precheck floor is raised inside __enter__,
            # when the temporary directory has not been created yet (select_ladder_step precedes disk writes), so nothing is registered and it bubbles up directly.
            cm = compressed_reference_payload(specs, limits=limits, start_step=step)
            entered: list[tuple[int, list[CompressedRef]]] = []

            def _enter(cm=cm, entered=entered) -> None:
                entered.append(cm.__enter__())

            try:
                await run_sync_transaction(_enter)
                landed, compressed = entered[0]
                try:
                    return await _call_once(compressed)
                except Exception as e:
                    if not _is_413(e) or (provider_resubmit_is_unsafe is not None and provider_resubmit_is_unsafe()):
                        raise
                    # Continue the ladder from the "actually landed step landed", not the requested step -- the proactive precheck may already
                    # have downgraded to landed>step because of the byte limit, and landed+1 is needed to be strictly smaller, keeping downgrades monotonic.
                    if landed < LADDER_STEPS:
                        step = landed + 1
                        continue
                    # Still 413 at the floor -> exhausted -> user-visible hard error (keeping the 413 cause)
                    raise ReferencePayloadFloorError() from e
            finally:
                if entered:
                    await run_noninterruptible_sync(cm.__exit__, None, None, None)

    async def generate_image_async(
        self,
        prompt: str,
        resource_type: str,
        resource_id: str,
        reference_images=None,
        aspect_ratio: str = "9:16",
        image_size: str | None = None,
        formal_output: bool = False,
        task_id: str | None = None,
        commit_formal_output: Callable[[Path, Path, Mapping[str, Any]], int] | None = None,
        before_submit: Callable[[], Awaitable[None]] | None = None,
        quality: str | None = None,
        reference_sources: Mapping[str, Path] | None = None,
        **version_metadata,
    ) -> tuple[Path, int]:
        """
        异步生成图片（带自动版本管理）

        Args:
            prompt: 图片生成提示词
            resource_type: 资源类型 (storyboards, characters, clues)
            resource_id: 资源 ID (E1S01, 姜月茴, 玉佩)
            reference_images: 参考图片列表
            reference_sources: 冻结图片路径到来源路径的映射，用于使用记录与错误提示
            aspect_ratio: 宽高比，默认 9:16（竖屏）
            image_size: 图片尺寸，默认不传（由 backend/SDK 决定）
            quality: 生效的画质（见 ``ImageGenerationRequest.quality``），默认不传，调用通道按分辨率档位推出
            **version_metadata: 额外元数据

        Returns:
            (output_path, version_number) 元组
        """
        from lib.backends.image_backends.base import ImageGenerationRequest, ReferenceImage

        if formal_output and commit_formal_output is None:
            raise ValueError("formal image output requires an artifact commit callback")
        # 1. Locate the output and clean up this task's leftover staging; for non-final output, if it already exists, make sure the old file is recorded.
        output_path, staged_output_path, backend_output_path = await run_sync_transaction(
            self._prepare_image_target_sync,
            resource_type=resource_type,
            resource_id=resource_id,
            formal_output=formal_output,
            task_id=task_id,
            prompt=prompt,
            tracked_metadata={"aspect_ratio": aspect_ratio, **version_metadata},
        )

        if self._image_backend is None:
            raise RuntimeError("image_backend not configured")

        ref_images: list[ReferenceImage] = []
        for ref in reference_images or ():
            source = ref.get("image") if isinstance(ref, dict) else ref
            path = os.fspath(source) if isinstance(source, (str, os.PathLike)) else ""
            ref_images.append(ReferenceImage(path=path))

        from lib.backends.image_capabilities import gate_image_request

        await gate_image_request(
            self._image_backend,
            provider_id=cast(str, self._image_provider_id),
            reference_count=len(ref_images),
            reference_paths=((reference_sources or {}).get(str(ref.path), ref.path) for ref in ref_images),
            snapshot=self._image_snapshot,
        )

        # 2. Accounting bracket: entering writes pending, success hands the backend result object via call.success(result),
        #    Exception is flipped to failed automatically and re-raised, CancelledError is settled as cancelled and re-raised.
        async with _remove_staged_output_on_error(staged_output_path):
            async with self.ledger.record(
                project_name=self.project_name,
                call_type="image",
                model=self._image_backend.model,
                prompt=prompt,
                resolution=image_size,
                aspect_ratio=aspect_ratio,
                # The accounting provider is the resolution layer's provider_id; the pairing invariant guarantees provider_id is not None when backend is not None.
                provider=cast(str, self._image_provider_id),
                user_id=self._user_id,
                segment_id=segment_id_for("image", resource_type, resource_id),
                output_path=_project_relative_path(self.project_path, output_path),
                task_id=task_id,
                purpose=CallPurpose.GENERATION_TASK,
                inputs=_ledger_inputs(
                    reference_images=[
                        {"path": rel, "label": None, "role": "array"}
                        for ref in ref_images
                        if (rel := _project_relative_path(self.project_path, ref.path, reference_sources)) is not None
                    ]
                ),
            ) as call:
                from lib.references.reference_compression import ReferenceSpec, RefRole

                image_backend = self._image_backend
                # All image reference images take the array role (full baseline + downgrade ladder + byte budget).
                specs = [ReferenceSpec(source=Path(r.path), role=RefRole.ARRAY) for r in ref_images]

                def _call_image(compressed: "list[CompressedRef]"):
                    return image_backend.generate(
                        ImageGenerationRequest(
                            prompt=prompt,
                            output_path=backend_output_path,
                            reference_images=[ReferenceImage(path=str(c.path)) for c in compressed],
                            aspect_ratio=aspect_ratio,
                            image_size=image_size,
                            quality=quality,
                            project_name=self.project_name,
                        )
                    )

                result = await self._run_with_reference_compression(
                    specs=specs,
                    provider_id=self._image_provider_id,
                    build_and_call=_call_image,
                    reference_sources=reference_sources,
                    before_submit=before_submit,
                )
                call.success(result)

            await self._trash_if_target_deleted(
                resource_type=resource_type,
                resource_id=resource_id,
                staged_file=staged_output_path,
                task_id=task_id,
            )
            metadata: dict[str, Any] = {
                "aspect_ratio": aspect_ratio,
                **version_metadata,
                **_generation_link(task_id, call.call_id),
            }
            if result.provider_cost_usd is not None:
                # the provider's own figure, kept as a fact; billing above used the price list
                metadata["provider_cost_usd"] = result.provider_cost_usd
            if staged_output_path is None:
                new_version = await run_noninterruptible_sync(
                    self.versions.add_version,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    prompt=prompt,
                    source_file=output_path,
                    **metadata,
                )
            else:
                assert commit_formal_output is not None
                new_version = await run_noninterruptible_sync(
                    _commit_formal_image_output,
                    commit_formal_output,
                    staged_output_path,
                    output_path,
                    metadata,
                )

        return output_path, new_version

    async def generate_audio_async(
        self,
        text: str,
        resource_id: str,
        voice: str,
        language_type: str = "Chinese",
        speed: float | None = None,
        task_id: str | None = None,
        before_submit: Callable[[], Awaitable[None]] | None = None,
        before_commit: Callable[[Path], Awaitable[None]] | None = None,
        commit_staged: Callable[[Path, Path], int | PaidVersionCommit] | None = None,
        target_resource: tuple[str, str] | None = None,
        **version_metadata,
    ) -> tuple[Path, int]:
        """
        Synthesise speech asynchronously (with automatic version management)

        Unlike images/video, the TTS backend is a synchronous call (no submit-poll-resume), so the logic is simplest.

        Args:
            text: text to synthesise (narration source text)
            resource_id: resource ID (segment, e.g. E1S01)
            voice: voice (e.g. Cherry)
            language_type: language, default Chinese
            speed: reserved speech rate (ignored by synchronous models)
            task_id: the generation task this synthesis belongs to; accounting points back to the task with it, empty for direct calls (no queue task)
            before_submit: async admission hook run once right before the first provider submission
            target_resource: the resource the artifact belongs to (resource type, resource ID), defaulting to the artifact itself; if it has been deleted the artifact goes to the trash
            **version_metadata: extra metadata

        Returns:
            (output_path, version_number) tuple



        Args:

        Returns:
        """
        from lib.backends.audio_backends.base import AudioSynthesisRequest

        resource_type = "audio"
        if self._audio_backend is None:
            raise RuntimeError("audio_backend not configured")

        # The backend only writes a unique staging file in the same directory. Only after synchronous synthesis fully succeeds and
        # really produces a regular file is it promoted to canonical with an atomic replace; failure or cancellation never touches the old paid audio.
        output_path, staged_path = await run_sync_transaction(self._prepare_audio_staging_sync, resource_id)

        # The semantic conversion of audio synthesis character count -> billed tokens has moved into the ledger union dispatch (_settlement_from_result);
        # here the backend result object is only handed to call.success.
        try:
            async with self.ledger.record(
                project_name=self.project_name,
                call_type="audio",
                model=self._audio_backend.model,
                prompt=text,
                # The accounting provider is the resolution layer's provider_id; the pairing invariant guarantees provider_id is not None when backend is not None.
                provider=cast(str, self._audio_provider_id),
                user_id=self._user_id,
                segment_id=segment_id_for("audio", resource_type, resource_id),
                output_path=_project_relative_path(self.project_path, output_path),
                task_id=task_id,
                purpose=CallPurpose.GENERATION_TASK,
                inputs=_ledger_inputs(
                    voice=voice,
                    parameters=_ledger_inputs(language_type=language_type, speed=speed),
                ),
            ) as call:
                request = AudioSynthesisRequest(
                    text=text,
                    output_path=staged_path,
                    voice=voice,
                    language_type=language_type,
                    speed=speed,
                )
                if before_submit is not None:
                    await before_submit()
                result = await self._audio_backend.synthesize(request)
                # The provider has returned: checking the artifact introduces no new cancellation point, so the paid result isn't left unrecorded as success.
                if not await run_noninterruptible_sync(staged_path.is_file):
                    raise RuntimeError("audio backend completed without a regular output file")
                call.success(result)

            await self._trash_if_target_deleted(
                resource_type=resource_type,
                resource_id=resource_id,
                staged_file=staged_path,
                task_id=task_id,
                target=target_resource,
            )
            if before_commit is not None:
                await before_commit(staged_path)
            commit = commit_staged
            selected_current = True
            if commit is None:
                version = await run_noninterruptible_sync(
                    self.versions.commit_staged_version,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    prompt=text,
                    staged_file=staged_path,
                    current_file=output_path,
                    **version_metadata,
                    **_generation_link(task_id, call.call_id),
                )
            else:
                committed = await run_noninterruptible_sync(commit, staged_path, output_path)
                if isinstance(committed, PaidVersionCommit):
                    version = committed.version
                    selected_current = committed.selected
                else:
                    version = committed
            if selected_current and not await run_noninterruptible_sync(output_path.is_file):
                raise RuntimeError("audio commit completed without a regular formal output file")
            return output_path, version
        finally:
            await _discard_staged_output(staged_path)

    async def choose_reference_image_assets(
        self, sources: "Sequence[ReferenceImageSource]"
    ) -> "tuple[ReferenceAssetChoice | None, ...]":
        """按视频 backend 实际使用的推理凭证，为将要发出的参考图选用供应商素材关联。

        与 ``sources`` 等长同序；可用关联给出素材引用，没有适用关联为 None。适用关联尚未可用或入库失败时抛
        :class:`~lib.asset_library.generation_inputs.ProviderAssetLinkUnavailableError`，不改发图片内容。
        """
        from lib.asset_library.generation_inputs import choose_reference_image_assets
        from lib.db import async_session_factory

        if self._video_backend is None:
            raise RuntimeError("video_backend not configured")
        return await choose_reference_image_assets(
            async_session_factory,
            backend=self._video_backend,
            project_name=self.project_name,
            project_path=self.project_path,
            sources=sources,
        )

    async def generate_video_async(
        self,
        prompt: str,
        resource_type: str,
        resource_id: str,
        start_image: str | Path | Image.Image | None = None,
        end_image: Path | None = None,
        reference_images: list[Path] | None = None,
        reference_image_asset_uris: list[str | None] | None = None,
        reference_audio_files: list[Path] | None = None,
        reference_audio_targets: list[int] | None = None,
        aspect_ratio: str = "9:16",
        duration_seconds: str | int = "8",
        resolution: str | None = None,
        poll_timeout_seconds: int = DEFAULT_VIDEO_POLL_TIMEOUT_SECONDS,
        task_id: str | None = None,
        before_submit: Callable[[], Awaitable[Mapping[str, object] | None]] | None = None,
        formal_output: bool = False,
        before_formal_commit: Callable[[Path, int, Mapping[str, Any]], Awaitable[None]] | None = None,
        commit_formal_output: Callable[[Path, Path, int, Mapping[str, Any]], PaidVersionCommit] | None = None,
        warnings: list[dict[str, Any]] | None = None,
        reference_sources: Mapping[str, Path] | None = None,
        billed_audio: bool | None = None,
        input_video: str | None = None,
        **version_metadata,
    ) -> tuple[Path, int, Any, str | None]:
        """
        异步生成视频（带自动版本管理）

        Args:
            prompt: 视频生成提示词（含统一文本化的反向提示词，由 prompt_builders 在上游拼好）
            resource_type: 资源类型 (videos)
            resource_id: 资源 ID (E1S01)
            start_image: 起始帧图片（image-to-video 模式）
            end_image: 结束帧图片（first_last 模式）
            reference_images: 参考图片列表（multi-reference 模式）
            reference_image_asset_uris: 与 reference_images 等长同序；第 i 项非 None 时第 i 张参考图以该供应商
                素材引用发出，不上传图片内容，也不进压缩与字节预检。只能交给对参考图槽位声明了素材引用的 backend
            reference_audio_files: 参考音频列表（音色复刻），顺序即 prompt 中「音频N」的指认顺序
            reference_audio_targets: 与 reference_audio_files 等长同序，第 i 项是该段音频对应
                reference_images 的下标（0-based）；仅 backend 声明 reference_audio_per_image
                时读取，见 VideoGenerationRequest.reference_audio_targets
            aspect_ratio: 宽高比，默认 9:16（竖屏）
            duration_seconds: 视频时长，可选 "4", "6", "8"
            resolution: 分辨率，默认不传（由 backend/SDK 决定）
            before_submit: 首次 provider 提交紧前执行一次的异步持久化钩子；
                返回值并入当次版本元数据
            formal_output: 将 provider 产物先写入同目录临时文件，成功后再与版本历史一起提交
            warnings: 调用方持有的 warning 收集器；backend 执行期产生的提示就地追加进去，
                随后由调用方落进任务 ``result.warnings``
            reference_sources: 暂存素材路径到来源路径的映射，用于使用记录与错误提示
            input_video: a video edit's clip as a provider-side media reference (media UUID or https URL), passed to
                the backend as is (only declarative definitions declaring the ``input_video`` source use it)
            **version_metadata: 额外元数据

        Returns:
            (output_path, version_number, video_ref, video_uri) 四元组
        """
        # Normalise duration to int first: upstream may pass a float string like "8.0", and a direct int("8.0") raises ValueError,
        # taking the fallback branch and silently dropping the real value ("10.0" would be swallowed into 8). float() then int() keeps the meaning.
        # Moved before all ensure_current_tracked / add_version / VideoGenerationRequest,
        # so duration_seconds has the same type (int) in version metadata and the provider request,
        # avoiding type drift where versions.json stores a string and ApiCall stores an int.
        try:
            duration_int = int(float(duration_seconds)) if duration_seconds else DEFAULT_PLANNED_DURATION_SECONDS
        except (ValueError, TypeError):
            duration_int = DEFAULT_PLANNED_DURATION_SECONDS

        # 1. If it already exists, make sure the old file is recorded (only old files of unknown origin are registered, see _prepare_video_target_sync).
        output_path = await run_sync_transaction(
            self._prepare_video_target_sync,
            resource_type,
            resource_id,
            track_existing=not formal_output,
        )

        if self._video_backend is None:
            raise RuntimeError("video_backend not configured")

        # Normalise an empty-string end_image to None: legacy/direct Python callers may use "" to mean no end frame
        # (kling _build_payload's truthiness check locks this compatibility semantic, see
        # tests/integration/lib/backends/video_backends/test_kling_video_backend.py::test_image2video_empty_end_frame_is_omitted).
        # The gating below checks emptiness with is not None, so "" left unnormalised would be misjudged as a real end frame.
        if not end_image:
            end_image = None

        model_name = self._video_backend.model

        from lib.backends.backend_assembly.specs import builtin_request_video_capabilities
        from lib.backends.video_frame_slots import (
            gate_video_request,
            plan_frame_slots,
            resolve_first_frame_aspect_ratio,
            resolve_video_capabilities,
            snapshot_request_capabilities,
            video_request_conditions,
        )
        from lib.capabilities.kernel import IncompatibleInputsError
        from lib.custom_provider import is_custom_provider

        service_tier = version_metadata.get("service_tier", "default")
        slot_plan = plan_frame_slots(
            start_image=start_image,
            end_image=end_image,
            reference_images=reference_images,
        )
        conditions = video_request_conditions(
            resolution=resolution,
            service_tier=service_tier,
            has_first_frame=slot_plan.start_index is not None,
            has_last_frame=bool(end_image),
            has_reference_images=bool(reference_images),
            has_reference_audio=bool(reference_audio_files),
        )
        if self._video_snapshot is not None:
            video_caps = snapshot_request_capabilities(self._video_snapshot, conditions, model=model_name)
        else:
            try:
                if self._video_provider_id is not None and not is_custom_provider(self._video_provider_id):
                    video_caps = builtin_request_video_capabilities(
                        self._video_backend, self._video_provider_id, model_name, conditions
                    )
                else:
                    # The prompt length check applies to every request (unlike end frame/reference images/reference audio, which are optional),
                    # so the capability query is not triggered lazily on optional paths. The query is a synchronous pure read of the backend's declaration, with no I/O cost.
                    video_caps = resolve_video_capabilities(
                        self._video_backend,
                        service_tier=service_tier,
                        resolution=resolution,
                        bucket=conditions.bucket,
                        inputs=conditions.inputs,
                    )
            except IncompatibleInputsError as exc:
                from arcreel_market_core.video_backend_contract import VideoCapabilityError

                raise VideoCapabilityError("video_reference_images_with_frames_unsupported", model=model_name) from exc
        # The total duration check needs to read audio metadata, which can only be probed at this layer (which has the file paths)
        # and then passed to the pure function gate_video_request; if probing fails (bundled ffmpeg unavailable etc.) None is
        # passed, and it skips the check by its existing degradation rule without blocking the request. Only probe when caps
        # declares a total duration constraint -- backends that don't declare it (e.g. wan2.7) need not pay an extra probe subprocess per request.
        reference_audio_total_seconds = (
            await probe_reference_audio_total_seconds(reference_audio_files)
            if reference_audio_files and video_caps.max_reference_audio_total_seconds is not None
            else None
        )
        asset_uris = _aligned_reference_asset_uris(
            self._video_backend, reference_images, reference_image_asset_uris, model=model_name
        )
        if asset_uris is not None and slot_plan.reference_start_index is not None:
            for offset, uri in enumerate(asset_uris):
                if uri is not None:
                    slot_plan.specs[slot_plan.reference_start_index + offset].provider_asset = True
        gate_video_request(
            caps=video_caps,
            provider=self._video_backend.name,
            model=model_name,
            prompt=prompt,
            has_image=bool(slot_plan.specs),
            has_first_frame=slot_plan.start_index is not None,
            end_image=end_image,
            reference_images=reference_images,
            reference_audio_files=reference_audio_files,
            reference_audio_total_seconds=reference_audio_total_seconds,
        )
        # Only backends declaring first_frame_ratio_adaptive_only are affected; the sent value is separate from the caller's
        # original aspect_ratio (still used by accounting and storyboard image generation), and the upstream variable is not overwritten.
        request_aspect_ratio = resolve_first_frame_aspect_ratio(
            caps=video_caps,
            aspect_ratio=aspect_ratio,
            has_first_frame=slot_plan.start_index is not None,
        )

        if "generate_audio" in version_metadata:
            effective_generate_audio = version_metadata["generate_audio"]
        elif self._config is not None:
            from lib.project.project_manager import get_project_manager

            project: dict | None = None
            if self.project_name:
                try:
                    project = await asyncio.to_thread(lambda: get_project_manager().load_project(self.project_name))
                except FileNotFoundError:
                    project = None
            effective_generate_audio = await self._config.video_generate_audio_for_project(project)
        else:
            from lib.config.resolver import ConfigResolver

            effective_generate_audio = ConfigResolver._DEFAULT_VIDEO_GENERATE_AUDIO

        staged_output_path, backend_output_path = await run_sync_transaction(
            self._prepare_video_output,
            output_path,
            formal_output=formal_output,
            task_id=task_id,
        )
        if before_formal_commit is not None and staged_output_path is None:
            raise ValueError("before_formal_commit requires formal video output")

        if billed_audio is None:
            billed_audio = billed_audio_for_request(
                self._video_provider_id, video_caps, conditions.bucket, effective_generate_audio
            )
        # The semantic conversion of overriding the requested duration with the actual billed video duration (result.duration_seconds)
        # has moved into the ledger union dispatch (_settlement_from_result); here only the backend result object is handed over.
        video_ref = None
        video_uri: str | None = None
        async with (
            _remove_staged_output_on_error(staged_output_path),
            self.ledger.record(
                project_name=self.project_name,
                call_type="video",
                model=model_name,
                prompt=prompt,
                resolution=resolution,
                duration_seconds=duration_int,
                aspect_ratio=aspect_ratio,
                generate_audio=effective_generate_audio if billed_audio is None else billed_audio,
                # The accounting provider is the resolution layer's provider_id; the pairing invariant guarantees provider_id is not None when backend is not None.
                provider=cast(str, self._video_provider_id),
                user_id=self._user_id,
                segment_id=segment_id_for("video", resource_type, resource_id),
                output_path=_project_relative_path(self.project_path, output_path),
                task_id=task_id,
                purpose=CallPurpose.GENERATION_TASK,
                inputs=_ledger_inputs(
                    reference_images=[
                        {"path": rel, "label": None, "role": "array"}
                        | ({"provider_asset": uri} if uri is not None else {})
                        for ref, uri in zip(
                            reference_images or [], asset_uris or [None] * len(reference_images or []), strict=True
                        )
                        if (rel := _project_relative_path(self.project_path, ref, reference_sources)) is not None
                    ],
                    start_image=_project_relative_path(self.project_path, start_image, reference_sources),
                    end_image=_project_relative_path(self.project_path, end_image, reference_sources),
                    reference_audio=[
                        rel
                        for audio in (reference_audio_files or [])
                        if (
                            rel := _project_relative_path(
                                self.project_path, audio, reference_sources, external_name_only=True
                            )
                        )
                        is not None
                    ],
                    parameters=_ledger_inputs(service_tier=version_metadata.get("service_tier")),
                ),
            ) as call,
        ):
            from arcreel_market_core.video_backend_contract import VideoGenerationRequest
            from lib.backends.video_backends.registry import backend_metered_usage

            video_backend = self._video_backend
            # FRAME (start/end frames, never downsized) + ARRAY (reference array, full ladder) are organised into specs by known
            # position (see lib/backends/video_frame_slots.py), and after compression restored by index into the three request fields.
            specs = slot_plan.specs
            start_spec_idx = slot_plan.start_index
            end_spec_idx = slot_plan.end_index
            ref_start_idx = slot_plan.reference_start_index
            provider_resubmit_unsafe = False
            # The last request actually sent: compression downgrade retries rebuild the request, and metering takes the one finally sent.
            sent_request: list[VideoGenerationRequest] = []

            def _mark_provider_resubmit_unsafe() -> None:
                nonlocal provider_resubmit_unsafe
                provider_resubmit_unsafe = True

            def _call_video(compressed: "list[CompressedRef]"):
                start_arg = compressed[start_spec_idx].path if start_spec_idx is not None else None
                end_arg = compressed[end_spec_idx].path if end_spec_idx is not None else None
                # Array reference images are always at the tail of specs (appended after start/end), so [ref_start_idx:] takes them exactly;
                # with no compressible array items fall back to the original reference_images (keeping None / [] semantics).
                ref_arg = (
                    [c.path for c in compressed[ref_start_idx:]] if ref_start_idx is not None else reference_images
                )
                request = VideoGenerationRequest(
                    prompt=prompt,
                    output_path=backend_output_path,
                    aspect_ratio=request_aspect_ratio,
                    duration_seconds=duration_int,
                    resolution=resolution,
                    start_image=start_arg,
                    end_image=end_arg,
                    reference_images=ref_arg,
                    reference_image_asset_uris=asset_uris,
                    # Audio doesn't go into the compressor (specs only take images), so the original list is passed through directly: order
                    # is the order "audio N" is referred to in the prompt, and any reordering would put character A's voice onto character B.
                    reference_audio_files=reference_audio_files,
                    # Array reference image compression preserves order (count unchanged, no reordering), so targets computed by the caller
                    # from indexes of the uncompressed reference_images are equally valid for the compressed ref_arg.
                    reference_audio_targets=reference_audio_targets,
                    input_video=input_video,
                    generate_audio=effective_generate_audio,
                    poll_timeout_seconds=poll_timeout_seconds,
                    project_name=self.project_name,
                    task_id=task_id,
                    on_provider_resubmit_unsafe=_mark_provider_resubmit_unsafe,
                    on_provider_response=lambda _stage, body: self.ledger.record_provider_response(
                        call_id=call.call_id, body=body
                    ),
                    service_tier=version_metadata.get("service_tier", "default"),
                    seed=version_metadata.get("seed"),
                    video_capabilities=video_caps,
                    billed_audio=billed_audio,
                )
                sent_request[:] = [request]
                return video_backend.generate(request)

            async def _before_first_submit() -> None:
                if before_submit is not None:
                    checkpoint_metadata = await before_submit()
                    if checkpoint_metadata is not None:
                        version_metadata.update(checkpoint_metadata)

            try:
                result = await self._run_with_reference_compression(
                    specs=specs,
                    provider_id=self._video_provider_id,
                    build_and_call=_call_video,
                    reference_sources=reference_sources,
                    before_submit=_before_first_submit if before_submit is not None else None,
                    provider_resubmit_is_unsafe=lambda: provider_resubmit_unsafe,
                )
            except BaseException:
                await _discard_staged_output(staged_output_path)
                raise
            video_uri = result.video_uri
            _merge_result_provenance(version_metadata, result)
            _collect_result_warnings(warnings, result)
            call.success(result, usage=backend_metered_usage(video_backend, sent_request[0], result))
            version_metadata.update(_generation_link(task_id, call.call_id))

        await self._trash_if_target_deleted(
            resource_type=resource_type,
            resource_id=resource_id,
            staged_file=staged_output_path,
            task_id=task_id,
        )
        await self._prepare_formal_video_commit(
            resource_type=resource_type,
            resource_id=resource_id,
            prompt=prompt,
            output_path=output_path,
            staged_output_path=staged_output_path,
            duration_seconds=duration_int,
            version_metadata=version_metadata,
            before_formal_commit=before_formal_commit,
        )

        self._attach_formal_video_metadata(
            version_metadata,
            formal_output=formal_output,
            task_id=task_id,
            video_uri=video_uri,
            warnings=warnings,
        )
        committed = await self._commit_video_output_version(
            resource_type=resource_type,
            resource_id=resource_id,
            prompt=prompt,
            output_path=output_path,
            staged_output_path=staged_output_path,
            duration_seconds=duration_int,
            version_metadata=version_metadata,
            commit_formal_output=commit_formal_output,
        )

        return output_path, committed.version, video_ref, video_uri

    async def resume_video_async(
        self,
        *,
        job_id: str,
        resource_type: str,
        resource_id: str,
        prompt: str = "",
        aspect_ratio: str = "9:16",
        duration_seconds: str | int = "8",
        resolution: str | None = None,
        task_id: str | None = None,
        submitted_base_url: str | None = None,
        audio_track: "VideoAudioMode | None" = None,
        poll_timeout_seconds: int = DEFAULT_VIDEO_POLL_TIMEOUT_SECONDS,
        formal_output: bool = False,
        before_formal_commit: Callable[[Path, int, Mapping[str, Any]], Awaitable[None]] | None = None,
        commit_formal_output: Callable[[Path, Path, int, Mapping[str, Any]], PaidVersionCommit] | None = None,
        warnings: list[dict[str, Any]] | None = None,
        **version_metadata,
    ) -> tuple[Path, int, Any, str | None]:
        """接续 provider 上已发起的 video job：调 backend.resume_video 而非 generate。

        与 generate_video_async 的差异：
        - 不开记账括号（不落新 pending 行）—— 首次 submit 已记账；ResumeExpired / crash window
          都不应再写 ApiCall（防双重扣费）。待结算的调用行按 ``api_calls.task_id`` 反查，
          经 ledger.resume_success / resume_failed 精准翻 pending → success/failed；
          反查不到（无任务身份或该调用已结算）则 logger.warning 不阻断。
        - resume 成功后总是记录新版本；``formal_output=True`` 时先下载到
          同目录临时文件，再与版本历史一起提交，不提前覆盖 current。
        - prompt / start_image / reference_images 仅用于日志/版本元数据，不影响 provider 端结果。
        - ``submitted_base_url`` 是具名参数而非 version_metadata：它是提交时域名的回放值、
          只喂给 backend 轮询，落进版本元数据会污染 versions.json。

        ``audio_track`` 是检查点冻结的提交路线音轨，续跑不按当前模型覆盖或缺席的参考图重算。

        Returns: (output_path, version_number, video_ref, video_uri) 四元组。
        """
        output_path = await run_sync_transaction(
            self._prepare_video_target_sync,
            resource_type,
            resource_id,
            track_existing=False,
        )

        # Normalise duration to int first: upstream may pass a float string like "8.0", and a direct int("8.0") raises ValueError,
        # taking the fallback branch and silently dropping the real value ("10.0" would be swallowed into 8). float() then int() keeps the meaning.
        # Moved before VideoGenerationRequest / add_version, so duration_seconds has the same type in version metadata
        # and the provider request (both int, avoiding versions.json storing a string).
        try:
            duration_int = int(float(duration_seconds)) if duration_seconds else DEFAULT_PLANNED_DURATION_SECONDS
        except (ValueError, TypeError):
            duration_int = DEFAULT_PLANNED_DURATION_SECONDS

        if self._video_backend is None:
            raise RuntimeError("video_backend not configured")

        # The call row awaiting settlement is looked up by task identity -- the only source of truth linking tasks and calls is ``api_calls.task_id``.
        api_call_id = await self.ledger.pending_call_id_for_task(task_id) if task_id is not None else None

        effective_generate_audio = version_metadata.get("generate_audio", True)

        staged_output_path, backend_output_path = await run_sync_transaction(
            self._prepare_video_output,
            output_path,
            formal_output=formal_output,
            task_id=task_id,
        )
        if before_formal_commit is not None and staged_output_path is None:
            raise ValueError("before_formal_commit requires formal video output")

        from arcreel_market_core.video_backend_contract import (
            ResumeExpiredError,
            VideoCapabilities,
            VideoGenerationRequest,
        )
        from lib.backends.video_backends.registry import backend_metered_usage

        checkpoint_caps = VideoCapabilities(audio_track=audio_track) if audio_track is not None else None
        request = VideoGenerationRequest(
            prompt=prompt,
            output_path=backend_output_path,
            aspect_ratio=aspect_ratio,
            duration_seconds=duration_int,
            resolution=resolution,
            generate_audio=effective_generate_audio,
            poll_timeout_seconds=poll_timeout_seconds,
            project_name=self.project_name,
            task_id=task_id,
            on_provider_response=(
                (lambda _stage, body: self.ledger.record_provider_response(call_id=api_call_id, body=body))
                if api_call_id is not None
                else None
            ),
            service_tier=version_metadata.get("service_tier", "default"),
            seed=version_metadata.get("seed"),
            submitted_base_url=submitted_base_url,
            billed_audio=billed_audio_for_request(
                self._video_provider_id, checkpoint_caps, "i2v", effective_generate_audio
            ),
            video_capabilities=checkpoint_caps,
        )

        try:
            result = await self._video_backend.resume_video(job_id, request)
        except ResumeExpiredError as exc:
            # Flip the pending ApiCall to failed rather than leaving it pending: keeps /api/v1/usage reports from piling up rows with
            # no terminal state; cost_amount=0 adds no charge (resume doesn't charge again, per the "never actively charge" red line).
            # The expiry exception is passed to back-accounting too: the failure text for this row is only available here, and without it only a bare "failed" would remain.
            # When finalize fails the exception is not swallowed, letting the worker's finally take the mark_failed fallback, so the
            # ApiCall isn't stuck in pending forever, leaving gaps in usage reports/back-accounting.
            async with _remove_staged_output_on_error(staged_output_path):
                if api_call_id is not None:
                    await self.ledger.resume_failed(call_id=api_call_id, failure=exc)
                raise
        except asyncio.CancelledError:
            await _discard_staged_output(staged_output_path)
            raise
        except Exception:
            logger.exception("resume failed (video) task_id=%s job_id=%s", task_id, job_id)
            await _discard_staged_output(staged_output_path)
            raise

        video_ref = None
        video_uri = result.video_uri
        # Same handling as the first run: the version metadata written by the same task before and after a restart must be the
        # same, otherwise "which seed did this version use" would differ depending on when the process happened to restart.
        _merge_result_provenance(version_metadata, result)
        _collect_result_warnings(warnings, result)

        # Resume succeeded: flip precisely pending -> success. ledger.resume_success takes the backend result object, doing the
        # union dispatch from the same source as the video channel's success branch (usage_tokens / generate_audio / actual billed
        # duration); cost is priced by the repo from the metering the call channel reports for the resume request -- equivalent to
        # generate-path accounting, so a generated video is never permanently missing from the ledger. Exceptions from finalize
        # itself are not swallowed, left to the worker's finally fallback; WHERE status='pending' guards idempotency.
        if api_call_id is not None:
            async with _remove_staged_output_on_error(staged_output_path):
                await self.ledger.resume_success(
                    call_id=api_call_id,
                    result=result,
                    usage=backend_metered_usage(self._video_backend, request, result),
                )
        else:
            logger.warning(
                "resume found no pending settlement call row task_id=%s job_id=%s",
                task_id,
                job_id,
            )

        # Same link as a first run: the resumed version belongs to the same task and the same ledger call.
        version_metadata.update(_generation_link(task_id, api_call_id))

        # backend.resume_video has already downloaded the paid result to the requested path. Final media requests write to staging,
        # and the commit callback then saves history and decides whether to select it within one controlled transaction; non-final requests append a version directly.
        await self._trash_if_target_deleted(
            resource_type=resource_type,
            resource_id=resource_id,
            staged_file=staged_output_path,
            task_id=task_id,
        )
        await self._prepare_formal_video_commit(
            resource_type=resource_type,
            resource_id=resource_id,
            prompt=prompt,
            output_path=output_path,
            staged_output_path=staged_output_path,
            duration_seconds=duration_int,
            version_metadata=version_metadata,
            before_formal_commit=before_formal_commit,
        )

        self._attach_formal_video_metadata(
            version_metadata,
            formal_output=formal_output,
            task_id=task_id,
            video_uri=video_uri,
            warnings=warnings,
        )
        committed = await self._commit_video_output_version(
            resource_type=resource_type,
            resource_id=resource_id,
            prompt=prompt,
            output_path=output_path,
            staged_output_path=staged_output_path,
            duration_seconds=duration_int,
            version_metadata=version_metadata,
            commit_formal_output=commit_formal_output,
        )

        return output_path, committed.version, video_ref, video_uri
