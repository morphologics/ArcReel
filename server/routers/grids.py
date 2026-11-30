"""
Grid image generation API routes

Handles generation, list queries, single-item queries and regeneration requests for grid images (grid-image). All
generation requests are enqueued to GenerationQueue and executed asynchronously by GenerationWorker.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from pydantic import BaseModel

from lib.artifacts.artifact_activation import (
    register_current_resource_artifact,
    resolve_artifact_episode,
    resolve_current_resource_artifact_basis,
)
from lib.artifacts.artifact_version_provenance import IMAGE_ARTIFACT_BASIS_FIELD
from lib.artifacts.version_manager import VersionManager
from lib.backends.image_errors import ImageCapabilityError
from lib.generation.generation_queue import get_generation_queue
from lib.generation.generation_result import GenerationProblemCode
from lib.infra.api_errors import BadRequestError, ConflictError, NotFoundError
from lib.infra.async_thread import run_noninterruptible_sync, run_sync_transaction
from lib.infra.image_utils import MAX_UPLOAD_PIXELS, ImagePixelLimitError, normalize_storyboard_upload
from lib.infra.json_io import domain_error_on_value_error
from lib.material.formal_objects import formal_commit
from lib.material.work_files import material_file_present
from lib.project.project_change_hints import project_change_source
from lib.project.project_manager import get_project_manager
from lib.script.grid.grid_access import ensure_grid_writable
from lib.script.grid.grid_manager import GridManager
from lib.script.grid.grid_resolution import resolve_large_grid_allowed
from lib.script.grid.layout import grid_aspect_ratio_for, max_cell_count, plan_grid_chunks, video_aspect_ratio_of
from lib.script.grid.models import GridGeneration, build_grid_task_payload
from lib.script.grid.prompt_builder import pending_grid_prompt_ids
from lib.script.storyboard_sequence import get_storyboard_items, group_scenes_by_segment_break
from server.auth import CurrentUser
from server.client_identity import RequestClient
from server.i18n import Translator
from server.services.admission.image_references import check_grid_image_limit, reference_image_limit
from server.services.admission.reference_admission import require_admitted_storyboard_references
from server.services.currency.upload_finalize import (
    UPLOAD_VERSION_SOURCE,
    UploadTooLargeError,
    UploadValidationError,
    stage_uploaded_bytes,
    validate_upload,
)
from server.services.grid.grid_split import GridImageNotReadyError, apply_grid_split
from server.services.grid.grid_submission import (
    BlockedScene,
    GridSubmissionPlan,
    commit_grid_submission,
    ensure_grid_submittable,
    grid_is_in_flight,
    grid_submission_section,
    plan_grid_submission,
    queue_active_grid_tasks,
)
from server.services.project.episode_display import present_request_diagnostics

router = APIRouter(prefix="/projects/{project_name}", tags=["grids"])


class GenerateGridRequest(BaseModel):
    script_file: str
    scene_ids: list[str] | None = None


class GenerateGridResponse(BaseModel):
    blocked: list[dict[str, Any]]
    success: bool
    grid_ids: list[str]
    task_ids: list[str]
    # Give each grid its own task row: the caller's optimistic busy markers must each wait for their own; handing over
    # the whole batch list would make every grid wait until the whole batch is persisted. Groups that produced no grid
    # are not in the map, so the caller does not mark them.
    task_ids_by_grid: dict[str, str]
    unsplit_grid_ids: list[str]
    deduped: bool
    message: str


def _load_admitted_grid_script(
    project_name: str,
    project: dict,
    script_file: str,
    episode: int,
) -> dict:
    """Load a grid script and prove its active project/episode binding."""

    with domain_error_on_value_error(lambda _exc: BadRequestError("invalid_script_file", name=script_file)):
        script = get_project_manager().load_script(project_name, script_file)
        script_episode = resolve_artifact_episode(
            project=project,
            script=script,
            script_filename=script_file,
        )
        if script_episode != episode:
            raise ValueError(f"script episode {script_episode!r} does not match requested episode {episode}")
    return script


@router.post("/generate/grid/{episode}", response_model=GenerateGridResponse)
async def generate_grid(
    project_name: str,
    episode: int,
    req: GenerateGridRequest,
    user: CurrentUser,
    client: RequestClient,
    _t: Translator,
):
    """提交宫格联合图生成任务到队列，立即返回 grid_ids、task_ids 与两者的逐项映射。

    不传 scene_ids 时缺失即生成：只为仍缺分镜图的分组出图，联合图已就绪而未切分落格的宫格
    跳过（``unsplit_grid_ids``）；传 scene_ids 时重生成包含这些分镜的宫格。同一组分镜的宫格
    正在生成时沿用在途记录，入队去重、不重复计费。任务只产出联合图，切分落格由用户审阅后另行发起。

    规划与落地见 :mod:`server.services.grid.grid_submission`；准入是整批的，任一分镜受阻即
    不建任何任务。
    """

    def _prepare() -> tuple[dict, dict, Path]:
        # Ad/short projects and projects with the grid switch off are both rejected here: beyond the write boundary
        # (create/PATCH reject ad enabling grid_storyboard), the action endpoint adds another line of defense so
        # direct HTTP calls cannot bypass the switch and create billed tasks
        project = _load_project_for_grid_write(project_name)
        # Path traversal, unbinding and episode number mismatch are all bad requests: 400, not falling into the 500
        # fallback below; a corrupt script file (JSONDecodeError) must not be misjudged as an invalid script_file, and
        # is left to the app-level catch-all to close out as a generic 500.
        script = _load_admitted_grid_script(project_name, project, req.script_file, episode)
        return project, script, get_project_manager().get_project_path(project_name)

    project, script, project_path = await run_sync_transaction(_prepare)
    queue = get_generation_queue()

    grid_ids: list[str] = []
    task_ids: list[str] = []
    task_ids_by_grid: dict[str, str] = {}
    deduped_flags: list[bool] = []
    async with grid_submission_section(project_name) as section:
        plan = await plan_grid_submission(
            project=project,
            project_path=project_path,
            script=script,
            script_file=req.script_file,
            episode=episode,
            scene_ids=req.scene_ids or None,
            section=section,
            active_grid_tasks=queue_active_grid_tasks(
                queue, project_name=project_name, script_file=req.script_file, user_id=user.id
            ),
            large_grid_gate=resolve_large_grid_allowed,
        )
        _raise_for_refused_submission(project, plan)
        for submission in await run_sync_transaction(commit_grid_submission, plan, project_path):
            task = await queue.enqueue_task(
                project_name=project_name,
                task_type="grid",
                media_type="image",
                resource_id=submission.grid.id,
                payload=submission.payload,
                script_file=req.script_file,
                source=client,
                user_id=user.id,
            )
            grid_ids.append(submission.grid.id)
            task_ids.append(task["task_id"])
            task_ids_by_grid[submission.grid.id] = task["task_id"]
            deduped_flags.append(bool(task.get("deduped", False)))

    unsplit_grid_ids = [chunk.grid.id for chunk in plan.unsplit if chunk.grid is not None]
    blocked = [
        {
            "scene_id": item.scene_id,
            "code": item.problem.code,
            "params": item.problem.params,
            "message": _t(item.problem.code, **item.problem.params),
        }
        for item in plan.blocked
    ]
    messages = [f"{item['scene_id']} · {item['message']}" for item in blocked]
    if grid_ids or unsplit_grid_ids or not blocked:
        messages.insert(0, _submission_message(_t, submitted=len(grid_ids), unsplit=len(unsplit_grid_ids)))
    return GenerateGridResponse(
        blocked=blocked,
        success=bool(grid_ids) or not blocked,
        grid_ids=grid_ids,
        task_ids=task_ids,
        task_ids_by_grid=task_ids_by_grid,
        unsplit_grid_ids=unsplit_grid_ids,
        deduped=bool(task_ids) and all(deduped_flags),
        message="\n".join(messages),
    )


def _submission_message(_t: Callable[..., str], *, submitted: int, unsplit: int) -> str:
    if submitted and unsplit:
        return _t("grid_task_submitted_with_unsplit", count=submitted, unsplit=unsplit)
    if submitted:
        return _t("grid_task_submitted", count=submitted)
    if unsplit:
        return _t("grid_unsplit_awaiting_split", unsplit=unsplit)
    return _t("grid_nothing_to_generate")


def _raise_for_refused_submission(project: dict, plan: GridSubmissionPlan) -> None:
    """When the whole batch is blocked, report one error per category; all gaps of the same category are reported at
    once.
    """

    if not plan.refused:
        return
    by_code: dict[str, list[BlockedScene]] = {}
    for blocked in plan.blocked:
        by_code.setdefault(blocked.problem.code, []).append(blocked)
    if missing := by_code.get(GenerationProblemCode.UNIT_NOT_FOUND):
        raise BadRequestError("segment_not_found", id=", ".join(b.scene_id for b in missing))
    if by_code.get(GenerationProblemCode.ARTIFACT_STATE_UNAVAILABLE):
        raise ConflictError("generation_artifact_state_unavailable")
    if conflicts := by_code.get(GenerationProblemCode.ACTIVE_TASK_CONFLICT):
        grid_ids = dict.fromkeys(gid for b in conflicts for gid in b.problem.params.get("grid_ids", []))
        raise ConflictError("grid_generation_in_progress", grid_id=", ".join(grid_ids))
    require_admitted_storyboard_references(project, plan.admission_items)
    _require_grid_prompts_written(list(plan.admission_items), plan.id_field)
    raise RuntimeError(f"grid submission refused without a reportable reason: {sorted(by_code)}")


class GridReferenceCount(BaseModel):
    scene_ids: list[str]
    count: int
    limit: int | None
    message: str | None = None


class GridCapabilityResponse(BaseModel):
    reference_inputs: list[GridReferenceCount] | None = None
    large_grid_allowed: bool
    max_cell_count: int


@router.get("/grid-capability", response_model=GridCapabilityResponse, response_model_exclude_unset=True)
async def get_grid_capability(
    project_name: str, _t: Translator, episode: int | None = None, script_file: str | None = None
):
    """当前项目的宫格档位上限。

    前端批次预览据此镜像后端阶梯——预览与入队若各自判定 4K 门控，批次数会漂移。
    路径不挂在 ``/grids/`` 下，避免与 ``/grids/{grid_id}`` 抢匹配。
    """

    def _load() -> dict:
        with domain_error_on_value_error(lambda _exc: BadRequestError("invalid_project_name", name=project_name)):
            return get_project_manager().load_project(project_name)

    project = await asyncio.to_thread(_load)
    allowed = await resolve_large_grid_allowed(project)
    counts: dict[str, Any] = {}
    if episode is not None and script_file:
        path = await asyncio.to_thread(get_project_manager().get_project_path, project_name)
        limit = await reference_image_limit(project_name, project, path)

        def assemble():
            script = _load_admitted_grid_script(project_name, project, script_file, episode)
            items, field, *_ = get_storyboard_items(script)
            inputs = []
            for group in group_scenes_by_segment_break(items, field):
                for chunk, _layout in plan_grid_chunks(group, video_aspect_ratio_of(project), allow_large_grid=allowed):
                    ids = [str(item[field]) for item in chunk]
                    try:
                        count = check_grid_image_limit(project, script, path, ids, limit)
                    except ImageCapabilityError as exc:
                        inputs.append(
                            GridReferenceCount(
                                scene_ids=ids,
                                count=exc.params["count"],
                                limit=limit[0],
                                message=_t(exc.code, **exc.params),
                            )
                        )
                    else:
                        inputs.append(GridReferenceCount(scene_ids=ids, count=count, limit=limit[0]))
            return inputs

        counts["reference_inputs"] = await run_sync_transaction(assemble)
    return GridCapabilityResponse(
        **counts,
        large_grid_allowed=allowed,
        max_cell_count=max_cell_count(allow_large_grid=allowed),
    )


@router.get("/grids")
async def list_grids(project_name: str, request: Request, _t: Translator):
    """列出项目下所有宫格图记录。"""

    def _list() -> list[dict]:
        return [g.to_dict() for g in GridManager(_grid_project_path(project_name)).list_all()]

    return await present_request_diagnostics(await asyncio.to_thread(_list), request, _t)


def _grid_project_path(project_name: str) -> Path:
    try:
        return get_project_manager().get_project_path(project_name)
    except ValueError as exc:
        raise BadRequestError("invalid_project_name", name=project_name) from exc


def _load_grid_or_404(project_path: Path, grid_id: str) -> GridGeneration:
    """Get the grid record by ID; an invalid ID format and a missing record both close out as 404, without leaking
    format details.
    """
    try:
        grid = GridManager(project_path).get(grid_id)
    except ValueError as exc:
        raise NotFoundError("grid_not_found", grid_id=grid_id) from exc
    if grid is None:
        raise NotFoundError("grid_not_found", grid_id=grid_id)
    return grid


@router.get("/grids/{grid_id}")
async def get_grid(project_name: str, grid_id: str, request: Request, _t: Translator):
    """获取单个宫格图记录。"""
    grid = await asyncio.to_thread(lambda: _load_grid_or_404(_grid_project_path(project_name), grid_id))
    return await present_request_diagnostics(grid.to_dict(), request, _t)


def _require_grid_prompts_written(items: list[dict], id_field: str) -> None:
    """Refuse if any shot's ``image_prompt`` is pending generation: the composite's prompt is assembled from the cells,
    and with one cell missing the whole image cannot be produced.
    """
    pending_ids = pending_grid_prompt_ids(items, id_field)
    if pending_ids:
        raise ConflictError("script_prompt_pending", segment_id=", ".join(pending_ids))


def _load_project_for_grid_write(project_name: str) -> dict:
    """Load the project and check the grid write gate; the decision is shared with version restore via
    ``ensure_grid_writable``.
    """
    # A corrupt project.json (JSONDecodeError) must not be misjudged as an invalid project name; left to the app-level
    # catch-all to close out as a generic 500
    with domain_error_on_value_error(lambda _exc: BadRequestError("invalid_project_name", name=project_name)):
        project = get_project_manager().load_project(project_name)
    ensure_grid_writable(project)
    return project


def _grid_write_target(project_name: str) -> tuple[dict, Path]:
    """Project and project directory for grid write operations."""
    project = _load_project_for_grid_write(project_name)
    return project, get_project_manager().get_project_path(project_name)


async def _ensure_grid_idle(project_name: str, grid: GridGeneration, user_id: str) -> None:
    """A grid with generation in flight (pending/generating) refuses split/upload: the worker overwrites the composite
    when done, clashing with a just-uploaded image or a split based on the old image. It only counts as in flight if
    the queue still has an active task; after a task is cancelled, lost on restart or fails to enqueue, an orphan
    record stuck in an intermediate state can be taken over by a user action.
    """
    if await grid_is_in_flight(
        grid,
        queue=get_generation_queue(),
        project_name=project_name,
        user_id=user_id,
    ):
        raise ConflictError("grid_generation_in_progress", grid_id=grid.id)


@router.post("/grids/{grid_id}/regenerate")
async def regenerate_grid(project_name: str, grid_id: str, user: CurrentUser, client: RequestClient):
    """重置宫格图状态并重新入队联合图生成任务（不隐含落格，切分另行显式触发）。

    读记录、置 pending 与入队同在提交临界区内：另一提交既不会在其间清理掉这条记录，
    也不会看到它停在 pending 却还没有任务。
    """
    project, project_path = await asyncio.to_thread(_grid_write_target, project_name)
    queue = get_generation_queue()
    async with grid_submission_section(project_name):

        def _load_grid_and_script() -> tuple[GridGeneration, dict]:
            grid = _load_grid_or_404(project_path, grid_id)
            return grid, _load_admitted_grid_script(project_name, project, grid.script_file, grid.episode)

        grid, script = await run_sync_transaction(_load_grid_and_script)
        ensure_grid_submittable(project, script)
        items, id_field, _, _, _ = get_storyboard_items(script)
        # Regeneration is another paid image: admission uses the same decision as the first generation, evaluated on
        # the shot set frozen in the record. If the script was changed between the two generations, gaps follow the
        # current script -- the worker also rebuilds the request from the current script.
        scene_ids = set(grid.scene_ids)
        members = [item for item in items if str(item.get(id_field, "")) in scene_ids]
        missing = scene_ids.difference(str(item[id_field]) for item in members)
        if missing:
            raise BadRequestError("script_item_not_found", id=", ".join(sorted(missing)))
        require_admitted_storyboard_references(project, members)
        _require_grid_prompts_written(members, id_field)
        image_limit = await reference_image_limit(project_name, project, project_path)
        try:
            await asyncio.to_thread(check_grid_image_limit, project, script, project_path, grid.scene_ids, image_limit)
        except ImageCapabilityError as exc:
            raise BadRequestError(exc.code, **exc.params) from exc

        # Regeneration reuses the rows/cols and aspect ratio frozen on the record. At execution time the worker
        # rebuilds the provider prompt and provenance basis from the same current script, style and frozen layout; the
        # prompt in the queue is only a compatibility field and must not become a second source of truth detached from
        # the current basis. Legacy records without a frozen aspect ratio fall back to the project's current ratio and
        # are filled in place; users who want a new ratio layout must rerun generation planning.
        aspect_ratio = grid.video_aspect_ratio or video_aspect_ratio_of(project)
        grid_aspect_ratio = grid_aspect_ratio_for(grid.rows, grid.cols, aspect_ratio)

        grid.status = "pending"
        grid.error_message = None
        grid.provider = ""
        grid.model = ""
        # Frozen values of legacy records are filled in here; when frozen values already exist this is an identity
        # write
        grid.video_aspect_ratio = aspect_ratio
        await run_sync_transaction(lambda: GridManager(project_path).save(grid))
        task = await queue.enqueue_task(
            project_name=project_name,
            task_type="grid",
            media_type="image",
            resource_id=grid.id,
            payload=build_grid_task_payload(
                prompt=grid.prompt,
                script_file=grid.script_file,
                scene_ids=grid.scene_ids,
                grid_size=grid.grid_size,
                rows=grid.rows,
                cols=grid.cols,
                grid_aspect_ratio=grid_aspect_ratio,
                video_aspect_ratio=aspect_ratio,
            ),
            script_file=grid.script_file,
            source=client,
            user_id=user.id,
        )

    return {"success": True, "task_id": task["task_id"], "deduped": task.get("deduped", False)}


@router.post("/grids/{grid_id}/split")
async def split_grid(project_name: str, grid_id: str, user: CurrentUser):
    """按当前联合图切分并覆写各分镜格——唯一覆写分镜格的操作，直接执行不设确认。

    逐格覆写前旧文件补登版本、覆写后登记新版本；frame_chain 中已不在剧本内的
    scene id 跳过（missing_scene_ids 返回）。切坏可在分镜格的版本史逐格回滚。
    """
    _, project_path = await asyncio.to_thread(_grid_write_target, project_name)
    async with grid_submission_section(project_name):
        grid = await asyncio.to_thread(_load_grid_or_404, project_path, grid_id)
        await _ensure_grid_idle(project_name, grid, user.id)
        if not grid.grid_image_path or not await asyncio.to_thread(
            lambda: material_file_present(GridManager(project_path).image_path(grid_id))
        ):
            raise BadRequestError("grid_image_not_ready", grid_id=grid_id)

        try:
            with project_change_source("webui"):
                result = await apply_grid_split(project_name, grid)
        except GridImageNotReadyError as exc:
            # Service-side fallback (there is a window between the precheck above and here where the file can be
            # deleted concurrently)
            raise BadRequestError("grid_image_not_ready", grid_id=grid_id) from exc

    return {
        "success": True,
        "split_at": grid.split_at,
        "updated_scene_ids": result.updated_scene_ids,
        "missing_scene_ids": result.missing_scene_ids,
        "asset_fingerprints": result.asset_fingerprints,
    }


@router.post("/grids/{grid_id}/upload")
async def upload_grid_image(
    project_name: str,
    grid_id: str,
    user: CurrentUser,
    _t: Translator,
    file: UploadFile = File(...),
):
    """上传联合图替换当前宫格图。

    仅做格式归一化（转 PNG、EXIF 方向矫正，不缩放不校验 rows×cols 布局，
    布局正确性由用户自行负责），登记为一个新的 grids 版本；不触发切分、
    不触碰任何分镜格。
    """

    def _prepare() -> tuple[dict, Path, GridGeneration]:
        project, project_path = _grid_write_target(project_name)
        return project, project_path, _load_grid_or_404(project_path, grid_id)

    project, project_path, grid = await asyncio.to_thread(_prepare)
    await _ensure_grid_idle(project_name, grid, user.id)
    aspect_ratio = video_aspect_ratio_of(project)

    try:
        max_bytes = validate_upload(file.filename, file.size, kind="image")
        # Limit the number of bytes read into memory: no OOM when Content-Length is missing/bypassed
        content = await file.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise UploadTooLargeError(max_bytes)
    except UploadValidationError as e:
        raise HTTPException(status_code=e.status_code, detail=_t(e.key, **e.params)) from e
    try:
        png_bytes = await asyncio.to_thread(normalize_storyboard_upload, content, max_long_edge=None)
    except ImagePixelLimitError as exc:
        raise BadRequestError("image_pixels_too_large", max_megapixels=MAX_UPLOAD_PIXELS // 1_000_000) from exc
    except ValueError as exc:
        raise BadRequestError("invalid_image_file") from exc

    # Register the staging file as soon as it hits disk: if cancelled mid-staging the return value is lost, and
    # finally reclaims it from the registration.
    staged_files: list[Path] = []

    def _stage() -> Path:
        target = GridManager(project_path).image_path(grid_id)
        staged_files.append(stage_uploaded_bytes(png_bytes, target))
        return target

    try:
        with project_change_source("webui"):
            target = await run_sync_transaction(_stage)
        staged_file = staged_files[0]
        async with grid_submission_section(project_name):
            # Enqueue and record write happen in the same critical section. Here, after entering the critical section,
            # re-read and probe again to prevent a regeneration slipping in after the earlier orphan decision and
            # before commit.
            current_grid = await asyncio.to_thread(_load_grid_or_404, project_path, grid_id)
            await _ensure_grid_idle(project_name, current_grid, user.id)

            def _commit() -> int:
                grid_manager = GridManager(project_path)
                versions = VersionManager(project_path)
                version_box: list[int] = []

                def _replace_record(current_grid: GridGeneration) -> None:
                    # A manual image fill is equivalent to a successful composite output: a failed record returns to
                    # ready; the composite content changed, so clearing split_at means "awaiting explicit split".
                    current_grid.status = "completed"
                    current_grid.error_message = None
                    current_grid.mark_composite_replaced()
                    # Uploads are laid out with the project's current aspect ratio and the frozen values are rewritten
                    # accordingly; reusing the old values would center-crop the new image to the old ratio after the
                    # project ratio changed.
                    current_grid.video_aspect_ratio = aspect_ratio

                def _activate() -> None:
                    basis = resolve_current_resource_artifact_basis(
                        project_path,
                        resource_type="grids",
                        resource_id=grid_id,
                    )
                    metadata: dict[str, object] = {"source": UPLOAD_VERSION_SOURCE}
                    if file.filename:
                        metadata["original_filename"] = file.filename
                    if basis is not None:
                        metadata[IMAGE_ARTIFACT_BASIS_FIELD] = basis.to_evidence_dict()

                    def _register() -> None:
                        register_current_resource_artifact(
                            project_path,
                            resource_type="grids",
                            resource_id=grid_id,
                            basis=basis,
                        )

                    version_box.append(
                        versions.commit_staged_version(
                            resource_type="grids",
                            resource_id=grid_id,
                            prompt="",
                            staged_file=staged_file,
                            current_file=target,
                            on_commit=_register,
                            **metadata,
                        )
                    )

                with project_change_source("webui"):
                    committed = grid_manager.update_formal(grid_id, _replace_record, on_commit=_activate)
                    if committed is None or len(version_box) != 1:
                        raise RuntimeError("grid upload metadata commit skipped staged activation")
                    return version_box[0]

            async with formal_commit(project_name):
                version = await run_noninterruptible_sync(_commit)

        with project_change_source("webui"):
            from server.services.tasks.generation_tasks import emit_generation_success_batch

            fingerprints = await run_sync_transaction(
                emit_generation_success_batch,
                task_type="grid",
                project_name=project_name,
                resource_id=grid_id,
                payload={"script_file": grid.script_file},
            )
    finally:
        for path in staged_files:
            await asyncio.to_thread(path.unlink, missing_ok=True)  # hard-delete: temp -- 上传暂存文件

    return {
        "success": True,
        "path": f"grids/{grid_id}.png",
        "version": version,
        "asset_fingerprints": fingerprints,
    }
