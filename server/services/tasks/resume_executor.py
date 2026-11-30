"""Resume executor: the entry point called directly by `VideoResumeRunner.run`.

Does not go through the `execute_video_task` / `execute_reference_video_task` pipeline: the provider-side job is
already running, and whether the local storyboard images / reference images exist should not affect resumed polling.
Only reuses the service layer's finalize helpers to write back scene/unit assets.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from arcreel_market_core.video_backend_contract import ResumeEndpointChangedError
from lib.backends.resume_guard import resume_guard_accepts
from lib.config.resolver import ProviderModel
from lib.config.service import DEFAULT_VIDEO_POLL_TIMEOUT_SECONDS
from lib.generation.deleted_target import GenerationTargetDeletedError
from lib.project.project_change_hints import project_change_source
from lib.script.reference_video.execution_checkpoint import (
    ReferenceExecutionIdentityError,
    VideoSubmissionCheckpoint,
    checkpoint_version_metadata,
    cleanup_staged_provider_media,
    load_task_video_checkpoint,
)
from server.services.currency.video_artifact_currency import (
    VideoArtifactCommitter,
    complete_video_artifact_commit,
)
from server.services.tasks.generation_context import SubmittedVideoLaneRequest, resolve_generation_context
from server.services.tasks.generation_tasks import (
    DEFAULT_USER_ID,
    emit_generation_success_batch,
    finalize_video_task,
    get_project_manager,
)
from server.services.tasks.reference_video_tasks import finalize_reference_video_unit

logger = logging.getLogger(__name__)


def _ensure_checkpoint_endpoint_unchanged(
    checkpoint: VideoSubmissionCheckpoint,
    current_endpoint: str | None,
    *,
    job_id: str,
) -> None:
    """提交时冻结的协议守卫与当下的比对：同一端点或退役端点的协议等价后继才放行（见 lib.backends.resume_guard）。

    内置与自定义之间的切换、换了端点或路径覆盖都拒绝续跑。
    """

    if resume_guard_accepts(checkpoint.endpoint_guard, current_endpoint):
        return
    raise ResumeEndpointChangedError(
        job_id=job_id,
        provider=checkpoint.provider_id,
        submitted_endpoint=checkpoint.endpoint_guard or "<builtin>",
        current_endpoint=current_endpoint or "<builtin>",
    )


def _validate_resolved_checkpoint_identity(checkpoint: VideoSubmissionCheckpoint, video: Any) -> None:
    actual = (
        video.provider_model.provider_id,
        video.provider_model.model_id,
        video.backend_model,
    )
    frozen = (
        checkpoint.provider_id,
        checkpoint.provider_model_id,
        checkpoint.backend_model_id,
    )
    if actual != frozen:
        raise ReferenceExecutionIdentityError(
            "resolved provider/model/backend identity does not match the submitted video checkpoint"
        )


def _submitted_base_url(task: dict[str, Any]) -> str | None:
    """Request domain used when this provider task was submitted, for the backend to replay polling; None when not
    recorded.

    The domain does not depend on provider type and always goes into ``submitted_base_url`` (``provider_endpoint``
    only carries the protocol identifier). The call site is after ``_ensure_checkpoint_endpoint_unchanged``: the
    protocol identifier and the built-in/custom ownership are already literally equal to those at submission, so the
    stored domain necessarily belongs to the current set of credentials and can be replayed directly. When the
    column is empty (existing tasks that never stored this value, providers whose submit domain does not vary with
    config) fall back to None, and the backend polls the currently configured domain.

    The http(s) form check is a fallback assertion on the stored value: the write side only puts request domains in
    this column, so any other form means the row has an unknown origin (manual DB edit, a malformed row with both
    columns set before migration); rather fall back to the currently configured domain than build a polling URL from
    it.
    """
    submitted = task.get("submitted_base_url")
    if isinstance(submitted, str) and submitted.lower().startswith(("http://", "https://")):
        return submitted
    return None


async def execute_resume_video_task(
    task: dict[str, Any],
    *,
    job_id: str,
) -> dict[str, Any]:
    """重启自愈入口：`VideoResumeRunner.run` 直接调。

    1. 按检查点的供应商、模型与协议守卫构造 MediaGenerator
    2. 调 `generator.resume_video_async(job_id=..., ...)`——内部走 backend.resume_video
    3. finalize：写 scene asset / unit assets、抽缩略图、返回 result dict

    不读 storyboard / reference 本地图片，不调 assert_duration_supported——这些前置
    校验若失败会让本地资产缺失"卡死"已经提交给 provider 的 job（变幽灵任务）。
    """
    task_type = task["task_type"]
    project_name = task["project_name"]
    resource_id = str(task["resource_id"])
    task_id = task["task_id"]
    poll_timeout_seconds = int(task.get("video_poll_timeout_seconds", DEFAULT_VIDEO_POLL_TIMEOUT_SECONDS))
    user_id = task.get("user_id", DEFAULT_USER_ID)

    if task_type not in ("video", "reference_video"):
        raise NotImplementedError(f"resume not supported for task_type={task_type}")

    checkpoint = load_task_video_checkpoint(task)
    video_request = SubmittedVideoLaneRequest(
        ProviderModel(checkpoint.provider_id, checkpoint.provider_model_id), checkpoint.endpoint_guard, job_id
    )
    project_path = await asyncio.to_thread(get_project_manager().get_project_path, project_name)

    artifact_committer: VideoArtifactCommitter | None = None
    try:
        # Only the project snapshot remains live here, and solely to resolve credentials/backend construction.
        # A submitted reference job's prompt, duration, script locator, endpoint and model all come from checkpoint.
        ctx = await resolve_generation_context(
            project_name,
            None,
            project={},
            project_path=project_path,
            user_id=user_id,
            video=video_request,
        )
        generator = ctx.generator

        _validate_resolved_checkpoint_identity(checkpoint, ctx.video)
        _ensure_checkpoint_endpoint_unchanged(checkpoint, ctx.video.endpoint, job_id=job_id)
        aspect_ratio = checkpoint.aspect_ratio
        duration_seconds = checkpoint.duration_seconds
        seed = checkpoint.seed
        service_tier = checkpoint.service_tier
        prompt_text = checkpoint.prompt
        resolution = checkpoint.resolution
        optional_kwargs: dict[str, Any] = {
            "generate_audio": checkpoint.generate_audio,
            "audio_track": checkpoint.audio_track,
            "formal_output": True,
            "visual_basis_digest": checkpoint.visual_basis_digest,
            **checkpoint_version_metadata(checkpoint),
        }
        resource_type = "reference_videos" if task_type == "reference_video" else "videos"
        script_file = checkpoint.script_file
        event_payload: dict[str, Any] = {"script_file": checkpoint.script_file}
        artifact_committer = VideoArtifactCommitter(
            project_manager=get_project_manager(),
            project_name=project_name,
            project_path=project_path,
            versions=generator.versions,
            resource_type=resource_type,
            resource_id=resource_id,
            prompt=prompt_text,
        )

        #: Non-blocking notices produced by the backend during resume go into the task result through the same channel
        #: as the first run.
        warnings: list[dict[str, Any]] = []
        with project_change_source("worker"):
            try:
                resumed = await generator.resume_video_async(
                    job_id=job_id,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    prompt=prompt_text,
                    aspect_ratio=aspect_ratio,
                    duration_seconds=duration_seconds,
                    resolution=resolution,
                    task_id=task_id,
                    submitted_base_url=_submitted_base_url(task),
                    seed=seed,
                    service_tier=service_tier,
                    poll_timeout_seconds=poll_timeout_seconds,
                    before_formal_commit=artifact_committer.prepare_selection,
                    commit_formal_output=artifact_committer,
                    warnings=warnings,
                    **optional_kwargs,
                )
            except GenerationTargetDeletedError as deleted:
                # The result went into the project trash and the task succeeds as usual; no resource was written back,
                # so no generation success event is emitted.
                return deleted.result
            output_path, version, _, video_uri = resumed

            def _emit_success() -> None:
                emit_generation_success_batch(
                    task_type=task_type,
                    project_name=project_name,
                    resource_id=resource_id,
                    payload=event_payload,
                )

            async def _finalize() -> dict[str, Any]:
                if task_type == "reference_video":
                    selected_result = await finalize_reference_video_unit(
                        project_name=project_name,
                        script_file=script_file,
                        project_path=project_path,
                        resource_id=resource_id,
                        output_path=output_path,
                        version=version,
                        video_uri=video_uri,
                        versions=generator.versions,
                        warnings=warnings,
                    )
                else:
                    selected_result = await finalize_video_task(
                        project_name=project_name,
                        script_file=script_file,
                        project_path=project_path,
                        resource_id=resource_id,
                        version=version,
                        video_uri=video_uri,
                        generator=generator,
                        warnings=warnings,
                    )
                return selected_result

            return await complete_video_artifact_commit(
                committer=artifact_committer,
                versions=generator.versions,
                resource_type=resource_type,
                resource_id=resource_id,
                version=version,
                video_uri=video_uri,
                finalize=_finalize,
                warnings=warnings,
                on_completed=_emit_success,
            )
    finally:
        try:
            if artifact_committer is not None:
                await artifact_committer.release_admission_guard()
        finally:
            await asyncio.to_thread(cleanup_staged_provider_media, project_path, checkpoint.task_id)
