"""Host-independent ArcReel tool handlers and their typed call contract."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lib.agent.profile_manifest import ContentMode
from lib.artifacts.artifact_activation import ArtifactCurrencyResolver, active_artifact_currency_resolver
from lib.backends.http_status_errors import TextWaitTimeout
from lib.backends.text_backends.base import TextOutputTruncatedError
from lib.backends.text_backends.reasoning import UnsupportedReasoningEffortError
from lib.catalog.errors import ModelNotInCatalogError
from lib.config.resolver import (
    ConfigResolver,
    ImageBucketCapabilityError,
    NoAvailableProviderError,
)
from lib.db import async_session_factory
from lib.db.base import DEFAULT_USER_ID
from lib.db.repositories.task_repo import TaskNotCancellableError
from lib.episode.episode_ids import describe_episode_for_agent, episode_position
from lib.episode.episode_ledger import is_derived_episode_name, normalize_source_text
from lib.episode.episode_paths import (
    REFERENCE_VIDEO_SCRIPT_PLAN_FILENAME,
    REFERENCE_VIDEO_SCRIPT_PLAN_LEGACY_FILENAME,
    SCRIPT_PLAN_FILENAMES,
    SCRIPT_PLAN_LEGACY_FILENAMES,
    episode_source_path,
    episode_source_relpath,
)
from lib.episode.episode_planner import (
    CandidatePlanResult,
    EpisodePlanner,
    LedgerStats,
    NoCutPointError,
    PlanResult,
)
from lib.episode.episode_replan import (
    ReplanError,
    create_replan_candidate,
    discard_replan_candidate,
    record_replan_interruption,
    replan_candidate,
    replan_scope,
    resume_replan_candidate,
)
from lib.episode.episode_reset import (
    EpisodeResetError,
    ResetConfirmationRequired,
)
from lib.episode.episode_reset import (
    reset_episode_planning as reset_episode_planning_service,
)
from lib.episode.episode_source_commands import (
    EpisodeSourceError,
    add_own_source_episode,
    set_episode_source_text,
)
from lib.episode.episode_sources import first_cut_episode_id, whole_source_files
from lib.episode.source_file_changes import (
    SourceFileChangeError,
    SourceFileChangeOutcome,
    edit_whole_source_file,
    insert_whole_source_file,
    render_source_file_impact_text,
    replace_whole_source_file,
)
from lib.episode.source_kinds import SourceKind
from lib.episode.source_trash import trash_source_file
from lib.generation.asset_admission import AssetResourceBusy
from lib.generation.generation_batch import (
    GenerationBatchReadModel,
    GenerationBatchRequestedItem,
    GenerationBatchRequestSnapshot,
    build_generation_batch_admission,
)
from lib.generation.generation_queue import (
    ActiveTaskRequestConflict,
    GenerationBatchNotFound,
    GenerationQueue,
    cleanup_fresh_generation_batch,
    get_generation_queue,
    text_task_request_facts,
)
from lib.generation.generation_queue_client import (
    BatchTaskResult,
    TaskSpec,
    WorkerOfflineError,
    enqueue_task_only,
    save_generation_batch_enqueue_problems,
    submit_generation_batch,
    wait_for_task,
)
from lib.generation.generation_result import (
    GenerationAction,
    GenerationBatchResult,
    GenerationProblem,
    GenerationProblemCode,
    GenerationSelectionMode,
    GenerationTargetState,
    QueuedGenerationError,
    enqueue_problem,
    migration_problem,
    problem_from_task_failure,
)
from lib.generation.generation_worker import WorkerStoppingError
from lib.generation.task_failure import parse_failure
from lib.generation.task_failure_encoding import is_database_failure, is_provider_refusal
from lib.generation.video_request_facts import VideoRequestFactsError, VideoRequestFactsFailure
from lib.i18n import _ as i18n_message
from lib.infra.api_errors import ApiError, NotFoundError, UnprocessableError
from lib.infra.async_thread import EventLoopBridge, run_sync_transaction
from lib.infra.async_thread import run_sync_transaction as _run_sync_transaction
from lib.infra.content_digest import (
    OPTIONAL_PREFIXED_DIGEST_PATTERN,
    prefixed,
    prefixed_canonical_json_digest,
    unprefixed,
)
from lib.infra.data_root_layout import DataRootLayout
from lib.infra.path_safety import safe_join
from lib.infra.schema_guards import is_str
from lib.project.asset_derivatives import (
    derivative_artifact_id,
    derivative_table,
    resolve_derivative_target,
    split_derivative_artifact_id,
)
from lib.project.asset_merge import (
    MERGEABLE_ASSET_TYPES,
    AssetMergeEpisodeImpact,
    AssetMergeNotFoundError,
    AssetMergeRejectedError,
    AssetMergeReport,
)
from lib.project.asset_types import ASSET_SPECS, resolve_asset_key
from lib.project.project_manager import ProjectManager, get_project_manager, is_reference_video_project
from lib.project.project_migration_failure import (
    MigrationFailureRecord,
    ProjectMigrationError,
    load_migration_failure,
)
from lib.project.project_migration_guard import project_migration_failure
from lib.project.project_migrations import migrate_project_with_verdict
from lib.project.source_revision import SourceScope, compute_source_revision
from lib.script.patch_operations import (
    PatchInsertOperation,
    PatchMoveOperation,
    PatchRemoveOperation,
    PatchSplitOperation,
    PatchUpdateOperation,
)
from lib.script.script_batch_edit import (
    ScriptBatchEditCommand,
    ScriptBatchEditLocation,
    ScriptBatchEditor,
    ScriptBatchEditProblem,
    ScriptBatchEditResult,
    script_revision,
)
from lib.script.script_editor import (
    ScriptEditError,
    insert_segment,
    move_segment,
    patch_field,
    remove_segment,
    resolve_items,
    split_segment,
)
from lib.script.script_generator import ReferenceAuthoringFailed
from lib.script.script_plan_patch import PatchScriptPlanRequest, ScriptPlanPatchResult
from lib.script.script_review import (
    ScriptPlanRebuildCompletionError,
    complete_stale_script_plan_rebuild,
    script_plan_kind,
)
from lib.script.source_loader import (
    ConflictError,
    CorruptFileError,
    FileSizeExceededError,
    OnConflict,
    SourceDecodeError,
    SourceLoader,
    UnsupportedFormatError,
)
from lib.speech.narration_config import (
    POST_PRODUCTION,
    NarrationConfigError,
    NarrationDelivery,
)
from lib.speech.speech_composition import SpeechProblemCode
from lib.workflow.operation_admission import admit_plan_episodes, whole_source_present
from lib.workflow.workflow_plan import (
    EPISODE_PLANNING_NEXT_SLOT,
    EPISODE_PLANNING_SLOT,
    EPISODE_PLANNING_SLOTS,
    WorkflowPlan,
    WorkflowPlanRequest,
)
from lib.workflow.workflow_state import WorkflowRequestError, planning_docs
from server.episode_params import EPISODE_ID_DESCRIPTION, PositiveEpisode
from server.services.admission.asset_prompt_preview import render_asset_prompt
from server.services.admission.image_references import project_image_lane
from server.services.admission.prompt_preview import (
    ItemPromptPreview,
    RenderedPrompt,
    ScriptItemNotFound,
    preview_item_prompts,
)
from server.services.admission.video_batch_admission import generation_action_for
from server.services.project.asset_identity import merge_project_asset, rename_project_asset
from server.services.project.episode_id_records import recorded_episode_ids_on
from server.services.project.narration_settings import (
    NarrationSettingsInput,
    new_project_narration_fields,
)
from server.services.project.script_review import ScriptPlanContent, ScriptReviewError, ScriptReviewService
from server.services.project.workflow_planner import DEFAULT_WORKFLOW_CONFIG, WorkflowPlanner
from server.services.tasks.episode_activity import episode_has_active_tasks
from server.services.tasks.video_caps import resolve_agent_video_capabilities
from server.services.tasks.worker_runtime import ArtifactDownloadRetrier, get_active_generation_worker
from server.text_generation import (
    MAX_INSTRUCTIONS_LEN,
    SCOPE_REMOVED_MESSAGE,
    AdScriptRejectedError,
    OperationNotAdmittedError,
    PromptAuthoringInputError,
    PromptOverwriteRequiredError,
    ReferenceAuthoringResult,
    ScriptOverwriteRequiredError,
    TextGenerationError,
    TextGenerationRequest,
    TextGenerationResult,
    UnexpectedTextGenerationError,
    VideoRequestFactsUnavailableError,
    generate_drama_script_plan,
    generate_narration_script_plan,
    generate_reference_script_plan,
    prompt_authoring_preflight,
    require_admitted,
    script_plan_preflight,
)
from server.text_generation import (
    confirm_script_review as confirm_script_review_handler,
)
from server.text_generation import (
    generate_episode_script as generate_episode_script_handler,
)


@dataclass(frozen=True, slots=True)
class ToolRequest[RequestT]:
    value: RequestT


@dataclass(frozen=True, slots=True)
class ProjectScope:
    project_name: str
    data_root: Path


type BatchWaiter = Callable[..., Awaitable[tuple[list[BatchTaskResult], list[BatchTaskResult]]]]


@dataclass(frozen=True, slots=True)
class CallerContext:
    """Caller identity and host.

    ``source`` decides whether long tasks block or return immediately: ``embedded`` is enqueued by ``batch_waiter``
    and waits until the batch reaches a terminal state, while ``mcp`` and the Web's ``webui`` return a batch handle
    right after submitting and need no waiter.
    """

    user_id: str
    source: Literal["embedded", "mcp", "webui"]
    batch_waiter: BatchWaiter | None = None
    #: Client label recorded on the tasks and usage this call creates, when it differs from the host kind ``source``
    #: (an HTTP caller's ``X-Client``, see ``server/client_identity.py``). Labels only; ``source`` keeps deciding how
    #: the call is handled.
    client: str | None = None

    @property
    def task_source(self) -> str:
        """The label recorded as ``tasks.source`` and usage ``client``: ``client`` if set, else ``source``.

        记为 ``tasks.source`` 与用量 ``client`` 的标签：设了 ``client`` 用它，否则用 ``source``。"""
        return self.client or self.source

    def waiting_with(self, **options: Any) -> CallerContext:
        """Bind extra options to the waiter (such as ``on_enqueued`` / ``stop_on_failure``); returned unchanged when
        there is no waiter.
        """
        if self.batch_waiter is None:
            return self
        return replace(self, batch_waiter=functools.partial(self.batch_waiter, **options))


@dataclass(frozen=True, slots=True)
class Services:
    projects: ProjectManager
    workflow_planner: WorkflowPlanner
    capabilities: ConfigResolver
    queue: GenerationQueue = field(default_factory=get_generation_queue)
    sessions: async_sessionmaker[AsyncSession] = field(default_factory=lambda: async_session_factory)
    generation_worker: Callable[[], ArtifactDownloadRetrier | None] = field(default=get_active_generation_worker)

    @classmethod
    def defaults(cls, projects: ProjectManager) -> Services:
        """生产缺省协作者：该项目管理器的工作流规划器、读数据库的配置解析器、绑定该项目目录的生成队列与会话工厂。"""
        return cls(
            projects=projects,
            workflow_planner=WorkflowPlanner(projects),
            capabilities=DEFAULT_WORKFLOW_CONFIG,
            queue=get_generation_queue()
            if projects is get_project_manager()
            else GenerationQueue(project_manager=projects),
        )


@dataclass(frozen=True, slots=True)
class ToolProblem:
    code: str
    detail: str
    action: str | None = None
    params: dict[str, Any] | None = None

    def model_dump(self, *, mode: str = "python") -> dict[str, Any]:
        del mode
        payload: dict[str, Any] = {"code": self.code, "detail": self.detail}
        if self.action is not None:
            payload["action"] = self.action
        if self.params is not None:
            payload["params"] = self.params
        return payload


@dataclass(frozen=True, slots=True)
class ToolOutcome[ResultT]:
    value: ResultT | None = None
    problem: ToolProblem | None = None


class GenerationBatchToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    batch_id: str = Field(min_length=1, description="生成批次 id，取自生成工具返回的 generation_batch.batch_id")


@dataclass(frozen=True, slots=True)
class MediaGenerationSubmission:
    batch: GenerationBatchReadModel
    successes: list[BatchTaskResult] | None = None
    failures: list[BatchTaskResult] | None = None


async def submit_media_generation(
    *,
    scope: ProjectScope,
    caller: CallerContext,
    services: Services,
    operation: str,
    preflight: GenerationBatchResult,
    pending_ids: list[str],
    specs: list[TaskSpec],
    states: dict[str, GenerationTargetState] | None = None,
    admission: dict[str, dict[str, Any]] | None = None,
    dependencies: Mapping[str, str] | None = None,
) -> MediaGenerationSubmission:
    """Submit a batch of media generation: remote callers get a batch handle immediately, embedded callers wait for the
    batch's terminal state via ``caller.batch_waiter``.

    ``dependencies`` records order within the batch: a unit waits until the task of another unit in the same batch
    succeeds before running (its ``TaskSpec`` points to that unit via ``dependency_resource_id``), and when the
    prerequisite fails it is not submitted to the provider.
    """
    requested, blocked = build_generation_batch_admission(
        preflight=preflight,
        pending_ids=pending_ids,
        states=states,
        admission=admission,
        dependencies=dependencies,
    )
    if caller.source != "embedded":
        batch, _enqueued, _enqueue_failures = await submit_generation_batch(
            project_name=scope.project_name,
            operation=operation,
            requested=requested,
            blocked=blocked,
            specs=specs,
            source=caller.task_source,
            user_id=caller.user_id,
            queue=services.queue,
        )
        return MediaGenerationSubmission(batch=batch)
    batch_id = await services.queue.create_generation_batch(
        project_name=scope.project_name,
        operation=operation,
        requested=requested,
        blocked=blocked,
        source=caller.task_source,
        user_id=caller.user_id,
    )
    try:
        waiter = caller.batch_waiter
        if waiter is None:
            raise ValueError("embedded media generation requires a batch waiter")
        if specs:
            successes, failures = await waiter(
                project_name=scope.project_name,
                specs=specs,
                batch_id=batch_id,
                queue=services.queue,
                user_id=caller.user_id,
            )
        else:
            successes, failures = [], []
        await save_generation_batch_enqueue_problems(
            services.queue,
            project_name=scope.project_name,
            batch_id=batch_id,
            requested=requested,
            failures=failures,
            user_id=caller.user_id,
        )
        settled = await services.queue.get_generation_batch(
            project_name=scope.project_name,
            batch_id=batch_id,
            user_id=caller.user_id,
        )
        return MediaGenerationSubmission(batch=settled, successes=successes, failures=failures)
    except BaseException as failure:
        await cleanup_fresh_generation_batch(
            services.queue,
            project_name=scope.project_name,
            batch_id=batch_id,
            user_id=caller.user_id,
            failure=failure,
        )
        raise


def batch_currency_resolver(projects: ProjectManager, project_name: str) -> ArtifactCurrencyResolver | None:
    """Artifact currency resolver for reading a batch's results; ``None`` when the project's migration failed.

    读取批次结果所用的产物时效解析器；项目迁移失败时为 ``None``。"""
    try:
        project = projects.load_project(project_name)
        return active_artifact_currency_resolver(projects.get_project_path(project_name), project)
    except ProjectMigrationError:
        return None


async def get_generation_batch(
    request: ToolRequest[GenerationBatchToolRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[Any]:
    try:
        resolver = await asyncio.to_thread(batch_currency_resolver, services.projects, scope.project_name)
        result = await services.queue.get_generation_batch(
            project_name=scope.project_name,
            batch_id=request.value.batch_id,
            user_id=_caller.user_id,
            resolver=resolver,
        )
    except GenerationBatchNotFound as exc:
        return ToolOutcome(problem=ToolProblem("generation_batch_not_found", str(exc)))
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"get_generation_batch failed: {exc}"))
    return ToolOutcome(value=result)


async def cancel_generation_batch(
    request: ToolRequest[GenerationBatchToolRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[Any]:
    try:
        result = await services.queue.cancel_generation_batch(
            project_name=scope.project_name,
            batch_id=request.value.batch_id,
            user_id=_caller.user_id,
        )
    except GenerationBatchNotFound as exc:
        return ToolOutcome(problem=ToolProblem("generation_batch_not_found", str(exc)))
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"cancel_generation_batch failed: {exc}"))
    return ToolOutcome(value=result)


class RetryTaskDownloadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(
        min_length=1, description="下载中断的任务 ID（须属于当前项目且失败码为 artifact_download_failed）"
    )


class RetryTaskDownloadResult(BaseModel):
    task_id: str
    project_name: str
    status: str
    task_type: str | None = None
    resource_type: str | None = None
    resource_id: str | None = None
    provider_id: str | None = None
    provider_job_id: str | None = None
    batch_id: str | None = None


def _is_retry_download_eligible(task: Mapping[str, Any]) -> bool:
    """Eligibility pre-check using the same rules as TaskRepository.retry_artifact_download."""
    if str(task.get("status") or "") != "failed":
        return False
    parsed = parse_failure(str(task.get("error_message") or ""))
    return (
        parsed is not None
        and parsed[0] == "artifact_download_failed"
        and bool(task.get("provider_job_id"))
        and bool(task.get("provider_id"))
    )


def _retry_download_ineligible_problem(task: Mapping[str, Any], task_id: str) -> ToolProblem:
    status = str(task.get("status") or "")
    if status == "succeeded":
        return ToolProblem(
            "task_retry_download_unavailable",
            f"Task '{task_id}' has already completed; no download resume is needed. Call get_workflow_plan to refresh the latest artifact state",
            action="refresh_workflow_plan",
            params={"task_id": task_id, "status": status},
        )
    if status in {"queued", "running"}:
        return ToolProblem(
            "task_retry_download_unavailable",
            f"Task '{task_id}' is currently {status}, queued or running; wait for it to finish and then refresh the state, do not trigger it again",
            action="wait_for_task",
            params={"task_id": task_id, "status": status},
        )
    parsed = parse_failure(str(task.get("error_message") or ""))
    failure_code = parsed[0] if parsed is not None else None
    return ToolProblem(
        "task_retry_download_unavailable",
        (
            f"Task '{task_id}' does not qualify for a download resume (current status={status}, failure_code={failure_code or 'none'}; "
            "only failed tasks with failure code artifact_download_failed that keep the provider's remote handle are supported). "
            "This tool must never start a new paid generation; check the failure reason first, then decide whether to start a new generation"
        ),
        action="inspect_task_failure",
        params={"task_id": task_id, "status": status, "failure_code": failure_code},
    )


async def retry_task_download(
    request: ToolRequest[RetryTaskDownloadRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[RetryTaskDownloadResult]:
    """Resume downloading a task's output that finished on the provider side but was not saved; never starts a new paid generation, strictly checks that the task belongs to the current project."""
    task_id = request.value.task_id
    try:
        task = await services.queue.get_task(task_id)
        if task is None or task.get("project_name") != scope.project_name:
            return ToolOutcome(
                problem=ToolProblem(
                    "task_not_found",
                    f"Task '{task_id}' does not exist or does not belong to the current project '{scope.project_name}'; "
                    "check the task_id with get_workflow_plan or get_generation_batch first",
                    action="check_task_id",
                    params={"task_id": task_id},
                )
            )
        if not _is_retry_download_eligible(task):
            return ToolOutcome(problem=_retry_download_ineligible_problem(task, task_id))
        worker = services.generation_worker()
        if worker is None:
            return ToolOutcome(
                problem=ToolProblem(
                    "task_retry_download_unavailable",
                    "The background download service is not running, so the download cannot be resumed now; make sure the server's generation worker has started, then try again",
                    action="check_worker_status",
                    params={"task_id": task_id},
                )
            )
        try:
            retried = await worker.retry_artifact_download(task_id)
        except WorkerStoppingError:
            return ToolOutcome(
                problem=ToolProblem(
                    "task_retry_download_server_stopping",
                    "The server is shutting down, so the download cannot be resumed now; retry this tool after the service restarts",
                    action="retry_after_restart",
                    params={"task_id": task_id},
                )
            )
        except ValueError:
            latest = await services.queue.get_task(task_id)
            return ToolOutcome(problem=_retry_download_ineligible_problem(latest or task, task_id))
        return ToolOutcome(
            value=RetryTaskDownloadResult(
                task_id=str(retried["task_id"]),
                project_name=str(retried["project_name"]),
                status=str(retried["status"]),
                task_type=retried.get("task_type"),
                resource_type=retried.get("resource_type"),
                resource_id=retried.get("resource_id"),
                provider_id=retried.get("provider_id"),
                provider_job_id=retried.get("provider_job_id"),
                batch_id=retried.get("batch_id"),
            )
        )
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"retry_task_download failed: {exc}"))


def retry_task_download_summary(result: RetryTaskDownloadResult) -> str:
    target = (
        f"{result.resource_type}/{result.resource_id}"
        if result.resource_type and result.resource_id
        else result.task_id
    )
    return (
        f"✅ Submitted a download resume for task {result.task_id} ({target}) (no new paid generation); refresh get_workflow_plan later to confirm it was saved"
    )


class ActiveTasksResult(BaseModel):
    items: list[dict[str, Any]]
    truncated: bool = False


class CancelTaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1, description="要取消的单个排队任务 ID（必须归属当前项目）")

    @field_validator("task_id")
    @classmethod
    def _strip_task_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("task_id must not be empty")
        return cleaned


class CancelTaskResult(BaseModel):
    task_id: str
    cancelled: list[dict[str, Any]]
    skipped_terminal: list[dict[str, Any]]


ProjectCostView = Literal["estimate", "usage"]


class ProjectCostRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    view: ProjectCostView = Field(
        default="estimate",
        description="查询视图：estimate 项目费用估算与实际汇总（默认）；usage 项目调用与计费明细分页",
    )
    usage_view: Literal["generation", "agent"] | SkipJsonSchema[None] = Field(
        default=None,
        description="仅 view=usage 可选：generation（生成调用，默认）或 agent（Agent 会话调用）",
    )
    provider: str | SkipJsonSchema[None] = Field(default=None, description="仅 view=usage 可选：供应商 ID，逗号分隔")
    model: str | SkipJsonSchema[None] = Field(default=None, description="仅 view=usage 可选：模型 ID，逗号分隔")
    media_type: str | SkipJsonSchema[None] = Field(
        default=None, description="仅 view=usage 可选：媒体类型（image/video/text/audio），逗号分隔"
    )
    status: str | SkipJsonSchema[None] = Field(default=None, description="仅 view=usage 可选：调用状态，逗号分隔")
    segment_id: str | SkipJsonSchema[None] = Field(default=None, description="仅 view=usage 可选：分镜 ID，逗号分隔")
    since: str | SkipJsonSchema[None] = Field(
        default=None, description="仅 view=usage 可选：起始时间（含，ISO 8601，无时区按 UTC）"
    )
    until: str | SkipJsonSchema[None] = Field(
        default=None, description="仅 view=usage 可选：结束时间（不含，ISO 8601，无时区按 UTC）"
    )
    limit: int | SkipJsonSchema[None] = Field(
        default=None, ge=1, le=200, description="仅 view=usage 可选：每页条数（1-200，默认 20）"
    )
    cursor: str | SkipJsonSchema[None] = Field(default=None, description="仅 view=usage 可选：上一页返回的 next_cursor")

    @model_validator(mode="after")
    def _validate_view_fields(self) -> Self:
        if self.view == "estimate" and any(
            field is not None
            for field in (
                self.usage_view,
                self.provider,
                self.model,
                self.media_type,
                self.status,
                self.segment_id,
                self.since,
                self.until,
                self.limit,
                self.cursor,
            )
        ):
            raise ValueError("view='estimate' does not accept the usage filter parameters")
        return self


class ProjectCostResult(BaseModel):
    view: ProjectCostView
    estimate: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None


async def _localize_project_tasks(tasks: list[dict[str, Any]], services: Services) -> list[dict[str, Any]]:
    from lib.db.repositories.display_names import build_display_names
    from lib.i18n import DEFAULT_LOCALE
    from server.i18n import load_display_names_or_builtin
    from server.routers.tasks import localize_task
    from server.services.project.episode_item_refs import with_episode_item_refs

    try:
        async with services.sessions() as session:
            names = await load_display_names_or_builtin(session, DEFAULT_LOCALE)
    except Exception:
        logging.getLogger(__name__).warning("Failed to load the task display-name catalog, falling back to the built-in names", exc_info=True)
        names = build_display_names(DEFAULT_LOCALE, custom_providers={}, custom_models={})
    localized = [localize_task(task, _zh, names) for task in tasks]
    return await asyncio.to_thread(
        with_episode_item_refs,
        localized,
        id_field="resource_id",
        ref_field="resource_ref",
        projects=services.projects,
        translate=_zh,
    )


async def list_active_tasks(
    _request: ToolRequest[NoArguments],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[ActiveTasksResult]:
    """Query the current project's queued and running active tasks."""
    try:
        worker = services.generation_worker()
        worker_queue = getattr(worker, "queue", None) if worker is not None else None
        queue = worker_queue if worker_queue is not None else services.queue
        items, truncated = await queue.get_active_snapshot(project_name=scope.project_name)
        text_progress = getattr(worker, "text_progress", None) if worker is not None else None
        if isinstance(text_progress, dict):
            for row in items:
                if row.get("status") == "running" and (progress := text_progress.get(row["task_id"])):
                    row["progress"] = progress
        localized = await _localize_project_tasks(items, services)
        return ToolOutcome(value=ActiveTasksResult(items=localized, truncated=truncated))
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"list_active_tasks failed: {exc}"))


def list_active_tasks_summary(result: ActiveTasksResult) -> str:
    if not result.items:
        return "The current project has no active tasks."
    running = sum(1 for item in result.items if item.get("status") == "running")
    queued = sum(1 for item in result.items if item.get("status") == "queued")
    suffix = " (list truncated)" if result.truncated else ""
    return f"The current project has {len(result.items)} active tasks ({running} running, {queued} queued){suffix}."


async def cancel_task(
    request: ToolRequest[CancelTaskRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[CancelTaskResult]:
    """Cancel one queued task belonging to the current project; refuses task IDs from other projects and running tasks."""
    from lib.db.repositories.task_repo import TaskNotCancellableError

    task_id = request.value.task_id
    try:
        task = await services.queue.get_task(task_id)
        if task is None or task.get("project_name") != scope.project_name:
            return ToolOutcome(
                problem=ToolProblem(
                    "task_not_found",
                    f"Task '{task_id}' does not exist or does not belong to the current project '{scope.project_name}'; "
                    "check the task_id with list_active_tasks or get_generation_batch first",
                    action="check_task_id",
                    params={"task_id": task_id},
                )
            )
        try:
            result = await services.queue.cancel_task(task_id)
        except TaskNotCancellableError:
            return ToolOutcome(
                problem=ToolProblem(
                    "task_running_not_cancellable",
                    _zh("task_running_not_cancellable", id=task_id),
                    action="wait_for_running_task",
                    params={"task_id": task_id},
                )
            )
        except ValueError:
            return ToolOutcome(
                problem=ToolProblem(
                    "task_not_found",
                    f"Task '{task_id}' does not exist or can no longer be cancelled",
                    action="check_task_id",
                    params={"task_id": task_id},
                )
            )
        cancelled = await _localize_project_tasks(result.get("cancelled", []), services)
        skipped_terminal = await _localize_project_tasks(result.get("skipped_terminal", []), services)
        return ToolOutcome(
            value=CancelTaskResult(
                task_id=task_id,
                cancelled=cancelled,
                skipped_terminal=skipped_terminal,
            )
        )
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"cancel_task failed: {exc}"))


def cancel_task_summary(result: CancelTaskResult) -> str:
    return f"Cancelled {len(result.cancelled)} queued tasks, skipped {len(result.skipped_terminal)} already finished."


def _parse_iso_datetime(value: str | None) -> Any:
    from datetime import datetime

    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = f"{cleaned[:-1]}+00:00"
    try:
        return datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid time format (ISO 8601 required): {value!r}") from exc


async def get_project_cost(
    request: ToolRequest[ProjectCostRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[ProjectCostResult]:
    """Query the current project's cost estimate and usage records (read-only, strictly limited to the current project)."""
    from lib.db.repositories.usage_repo import UsageCursor, UsageCursorError, UsageFilters, UsageRepository
    from server.routers.usage import multi, utc_instant
    from server.services.admission.cost_estimation import CostEstimationService
    from server.services.project.episode_item_refs import with_episode_item_refs

    value = request.value
    try:
        if value.view == "estimate":

            def _load() -> tuple[dict[str, Any], dict[str, dict[str, Any]], Path]:
                if not services.projects.project_exists(scope.project_name):
                    raise FileNotFoundError(scope.project_name)
                project_data = services.projects.load_project(scope.project_name)
                scripts: dict[str, dict[str, Any]] = {}
                for ep in project_data.get("episodes", []):
                    script_file = ep.get("script_file", "")
                    if script_file:
                        try:
                            scripts[script_file] = services.projects.load_script(scope.project_name, script_file)
                        except FileNotFoundError:
                            continue
                return project_data, scripts, services.projects.get_project_path(scope.project_name)

            project_data, scripts, project_path = await _run_sync_transaction(_load)
            service = CostEstimationService(
                services.capabilities,
                services.sessions,
                project_path=project_path,
            )
            estimate = await service.compute(project_data, scripts, project_name=scope.project_name)
            return ToolOutcome(value=ProjectCostResult(view="estimate", estimate=dict(estimate)))

        try:
            decoded_cursor = UsageCursor.decode(value.cursor) if value.cursor else None
        except UsageCursorError:
            return ToolOutcome(problem=ToolProblem("invalid_request", _zh("usage_cursor_invalid")))

        since_dt = utc_instant(_parse_iso_datetime(value.since))
        until_dt = utc_instant(_parse_iso_datetime(value.until))
        usage_view = value.usage_view or "generation"

        async with services.sessions() as session:
            page = await UsageRepository(session).list_records(
                filters=UsageFilters(
                    project_name=scope.project_name,
                    providers=multi(value.provider),
                    models=multi(value.model),
                    media_types=multi(value.media_type),
                    since=since_dt,
                    until=until_dt,
                    agent=(usage_view == "agent"),
                ),
                statuses=multi(value.status),
                segment_ids=multi(value.segment_id),
                limit=value.limit or 20,
                cursor=decoded_cursor,
            )
        items = await asyncio.to_thread(
            with_episode_item_refs,
            page["items"],
            id_field="segment_id",
            ref_field="segment_ref",
            projects=services.projects,
            translate=_zh,
        )
        return ToolOutcome(
            value=ProjectCostResult(
                view="usage",
                usage={
                    "items": items,
                    "next_cursor": page.get("next_cursor"),
                    "total": page.get("total", len(items)),
                },
            )
        )
    except FileNotFoundError as exc:
        return ToolOutcome(problem=ToolProblem("project_not_found", f"Project not found: {exc}"))
    except (ValueError, ApiError) as exc:
        detail = _zh(exc.key, **exc.params) if isinstance(exc, ApiError) else str(exc)
        return ToolOutcome(problem=ToolProblem("invalid_request", detail))
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"get_project_cost failed: {exc}"))


def get_project_cost_summary(result: ProjectCostResult) -> str:
    if result.view == "estimate":
        return "Fetched the current project's cost estimate and actual spending summary."
    usage = result.usage or {}
    items = usage.get("items", [])
    total = usage.get("total", len(items))
    return f"Queried the project's usage records: {len(items)} on this page ({total} in total)."


PatchEpisodeScriptOperation = Annotated[
    PatchUpdateOperation | PatchInsertOperation | PatchMoveOperation | PatchRemoveOperation | PatchSplitOperation,
    Field(discriminator="op"),
]


class PatchEpisodeScriptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    script: str = Field(
        min_length=1, description="剧本纯文件名（不含目录），如 episode_1.json；单集单文件，多集编辑每集一次调用"
    )
    base_revision: str = Field(
        pattern=OPTIONAL_PREFIXED_DIGEST_PATTERN,
        description="get_episode_script 返回的当前 revision；带 sha256-v1: 前缀与裸 hex 两种写法等价",
    )
    operations: list[PatchEpisodeScriptOperation] = Field(
        min_length=1, description="按顺序执行的编辑操作，整批原子提交：update / insert / move / remove / split"
    )

    @field_validator("base_revision")
    @classmethod
    def _normalize_revision(cls, value: str) -> str:
        return prefixed(unprefixed(value))

    @field_validator("script")
    @classmethod
    def _validate_script(cls, value: str) -> str:
        if "/" in value or "\\" in value or value in (".", ".."):
            raise ValueError(f"script must be a bare filename; path separators are not allowed: {value!r}")
        return value


_SPEECH_PROBLEM_CODES = frozenset(code.value for code in SpeechProblemCode)
_REGENERATION_FIELDS = frozenset({"image_prompt", "video_prompt"})


class ScriptSpeechProblem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    unit_id: str | None
    locations: tuple[ScriptBatchEditLocation, ...] = ()
    reason: str
    action: str


class ScriptSpeechAdmission(BaseModel):
    """剧本编辑因发声组合被拒时，被点名单元的发声准入；与 ``SpeechAdmission.to_dict()`` 同形。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed: Literal[False] = False
    unit_id: str | None
    mode: None = None
    problems: tuple[ScriptSpeechProblem, ...]


class ScriptPatchResult(ScriptBatchEditResult):
    """``patch_episode_script`` 的结果：剧本批量编辑结果，加上给 Agent 的后续动作提示。

    - ``regeneration_required_ids``：提交成功且改了 image_prompt / video_prompt 的条目，须紧接着重新生成对应图 / 视频；
    - ``speech_admission``：首个问题属于发声组合时，被点名单元的全部发声问题。
    未绑定 mention 的提示沿用 ``warnings``。
    """

    regeneration_required_ids: tuple[str, ...] = ()
    speech_admission: ScriptSpeechAdmission | None = None


def _regeneration_required_ids(operations: list[PatchEpisodeScriptOperation]) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            operation.id
            for operation in operations
            if isinstance(operation, PatchUpdateOperation)
            and any(field.split(".", 1)[0] in _REGENERATION_FIELDS for field in operation.fields)
        )
    )


def _speech_admission(result: ScriptBatchEditResult) -> ScriptSpeechAdmission | None:
    if not result.problems or result.problems[0].code not in _SPEECH_PROBLEM_CODES:
        return None
    unit_id = result.problems[0].unit_id
    return ScriptSpeechAdmission(
        unit_id=unit_id,
        problems=tuple(
            ScriptSpeechProblem(
                code=problem.code,
                unit_id=problem.unit_id,
                locations=problem.locations,
                reason=problem.reason,
                action=problem.next_action,
            )
            for problem in result.problems
            if problem.unit_id == unit_id
        ),
    )


def _script_patch_result(request: PatchEpisodeScriptRequest, result: ScriptBatchEditResult) -> ScriptPatchResult:
    return ScriptPatchResult(
        **dict(result),
        regeneration_required_ids=_regeneration_required_ids(request.operations) if result.success else (),
        speech_admission=_speech_admission(result),
    )


def _prompt_overwrite_problem(exc: PromptOverwriteRequiredError) -> ToolProblem:
    return ToolProblem("prompt_overwrite_required", str(exc), params={"prompt_overwrite": exc.overwrite})


def truncation_problem(exc: TextOutputTruncatedError) -> ToolProblem:
    """Text model output was truncated: the same issue code for every text task; the way out is to register a max
    output length (custom model) or switch to another text model.
    """
    return ToolProblem(
        "text_output_truncated",
        str(exc),
        action=GenerationAction.CONFIGURE_PROVIDER,
        params={"provider_id": exc.provider_id or exc.provider, "model": exc.model, "custom_model": exc.custom_model},
    )


def no_available_provider_problem(exc: NoAvailableProviderError) -> ToolProblem:
    return ToolProblem(
        f"{exc.media_type}_default_model_not_set",
        str(exc),
        action=GenerationAction.CONFIGURE_DEFAULT_MODEL,
        params={"media_type": exc.media_type},
    )


def unsupported_reasoning_effort_problem(exc: UnsupportedReasoningEffortError) -> ToolProblem:
    return ToolProblem(exc.code, str(exc), action=GenerationAction.CONFIGURE_DEFAULT_MODEL, params=dict(exc.params))


def model_not_in_catalog_problem(exc: ModelNotInCatalogError) -> ToolProblem:
    """The referenced built-in model is no longer in the provider's list: reuses the stable code and params of task
    failure; the way out is to reselect the model (go configure providers).
    """
    return ToolProblem(
        exc.code,
        str(exc),
        action=GenerationAction.CONFIGURE_PROVIDER,
        params=dict(exc.params),
    )


def video_facts_problem(failure: VideoRequestFactsFailure, detail: str) -> ToolProblem:
    """Video request facts cannot be resolved: the issue code and params are passed through as is, and the repair
    guidance uses the same mapping as batch admission (mostly configuring providers).
    """
    return ToolProblem(
        failure.code,
        detail,
        action=generation_action_for(failure.action),
        params=failure.parameters(),
    )


def _not_admitted_problem(exc: OperationNotAdmittedError) -> ToolProblem:
    """Rejection when admission does not hold: ``params.reason`` matches the reason code of the same operation in the
    workflow status ``operations``.
    """
    return ToolProblem(
        "operation_not_admitted",
        str(exc),
        action=GenerationAction.FIX_INPUT,
        params={"operation": exc.operation, "reason": exc.reason.value if exc.reason is not None else None},
    )


def _script_overwrite_problem(exc: ScriptOverwriteRequiredError) -> ToolProblem:
    return ToolProblem("script_overwrite_required", str(exc), params={"script_overwrite": exc.overwrite})


async def _run_text_generation(
    operation: str,
    call: Awaitable[TextGenerationResult],
) -> ToolOutcome[TextGenerationResult]:
    try:
        return ToolOutcome(value=await call)
    except ScriptOverwriteRequiredError as exc:
        return ToolOutcome(problem=_script_overwrite_problem(exc))
    except AdScriptRejectedError as exc:
        return ToolOutcome(
            problem=ToolProblem(
                "ad_script_rejected",
                str(exc),
                action=GenerationAction.FIX_INPUT,
                params={"details": "; ".join(exc.problems)},
            )
        )
    except PromptOverwriteRequiredError as exc:
        return ToolOutcome(problem=_prompt_overwrite_problem(exc))
    except OperationNotAdmittedError as exc:
        return ToolOutcome(problem=_not_admitted_problem(exc))
    except TextWaitTimeout as exc:
        return ToolOutcome(problem=ToolProblem(exc.code, str(exc)))
    except TextOutputTruncatedError as exc:
        return ToolOutcome(problem=truncation_problem(exc))
    except VideoRequestFactsUnavailableError as exc:
        return ToolOutcome(problem=video_facts_problem(exc.failure, str(exc)))
    except ReferenceAuthoringFailed as exc:
        return ToolOutcome(
            problem=ToolProblem(
                GenerationProblemCode.TASK_FAILED.value,
                str(exc),
                action=GenerationAction.RETRY,
                params={"written_ids": [], "failed_units": exc.failed_units},
            )
        )
    except PromptAuthoringInputError as exc:
        return ToolOutcome(
            problem=ToolProblem(exc.code, str(exc), action=GenerationAction.FIX_INPUT, params=dict(exc.params))
        )
    except UnexpectedTextGenerationError as exc:
        return ToolOutcome(problem=_unexpected_text_failure_problem(str(exc), exc))
    except TextGenerationError as exc:
        return ToolOutcome(problem=ToolProblem("generation_refused", str(exc)))
    except NoAvailableProviderError as exc:
        return ToolOutcome(problem=no_available_provider_problem(exc))
    except UnsupportedReasoningEffortError as exc:
        return ToolOutcome(problem=unsupported_reasoning_effort_problem(exc))
    except ModelNotInCatalogError as exc:
        return ToolOutcome(problem=model_not_in_catalog_problem(exc))
    except Exception as exc:
        return ToolOutcome(problem=_unexpected_text_failure_problem(f"{operation} failed: {exc}", exc))


def _unexpected_text_failure_problem(detail: str, cause: BaseException) -> ToolProblem:
    """Unexpected exception during generation: when the provider really rejected the content or input it is classed as
    a rejection (modify the input), otherwise it is retried as a task failure, consistent with image tasks.
    """
    if is_database_failure(cause):
        logging.getLogger(__name__).error("Database error during text generation", exc_info=cause)
        return ToolProblem("internal_server_error", "internal_server_error", action=GenerationAction.RETRY)
    if is_provider_refusal(cause):
        return ToolProblem("generation_refused", detail)
    return ToolProblem(GenerationProblemCode.TASK_FAILED.value, detail, action=GenerationAction.RETRY)


_TEXT_EPISODE_SCRIPT = "text_episode_script"
_TEXT_DRAMA_SCRIPT_PLAN = "text_drama_script_plan"
_TEXT_NARRATION_SCRIPT_PLAN = "text_narration_script_plan"
_TEXT_REFERENCE_SCRIPT_PLAN = "text_reference_script_plan"
_TEXT_EPISODE_PLAN = "text_episode_plan"
#: Text tasks the embedded host submits and waits for in this process: the worker reuses the submitter's data root and
#: services. Only in memory, not in the task payload; tasks not registered (MCP submissions, existing tasks after a
#: restart) are resolved with the current config.
_TEXT_TASK_SERVICES: dict[str, tuple[ProjectScope, Services]] = {}


def _queued_generation_problem(problem: ToolProblem) -> GenerationProblem:
    try:
        action = GenerationAction(problem.action) if problem.action is not None else GenerationAction.RETRY
    except ValueError:
        action = GenerationAction.RETRY
    if problem.code == "generation_refused" and problem.action is None:
        action = GenerationAction.FIX_INPUT
    return GenerationProblem(code=problem.code, detail=problem.detail, action=action, params=problem.params or {})


async def _submit_text_task(
    *,
    task_type: str,
    operation: str,
    unit_id: str,
    payload: dict[str, Any],
    scope: ProjectScope,
    caller: CallerContext,
    services: Services,
    conflict_resource_ids: Sequence[str] = (),
) -> ToolOutcome[Any]:
    """Submit a text task. ``conflict_resource_ids`` are other occupancy slots mutually exclusive with ``unit_id``: any
    in-flight task on them always conflicts; an in-flight task on ``unit_id`` only conflicts when the request facts
    differ, and is merged into when they are the same.
    """
    active = await services.queue.get_active_tasks_for_resources(
        project_name=scope.project_name,
        task_type=task_type,
        resource_ids=list(dict.fromkeys([unit_id, *conflict_resource_ids])),
        user_id=caller.user_id,
    )
    conflicting = next(
        (
            task
            for task in active
            if task.get("resource_id") != unit_id
            or text_task_request_facts(task.get("payload")) != text_task_request_facts(payload)
        ),
        None,
    )
    if conflicting is not None:
        return ToolOutcome(
            problem=ToolProblem(
                "generation_active_task_conflict",
                "generation_active_task_conflict",
                action=GenerationAction.WAIT_FOR_TASK,
                params={"task_id": conflicting["task_id"], "status": conflicting["status"]},
            )
        )
    snapshot = GenerationBatchRequestSnapshot(
        selection=GenerationSelectionMode.EXPLICIT,
        requested=[GenerationBatchRequestedItem(unit_id=unit_id)],
    )
    batch_id = await services.queue.create_generation_batch(
        project_name=scope.project_name,
        operation=operation,
        requested=snapshot,
        blocked=[],
        source=caller.task_source,
        user_id=caller.user_id,
    )
    try:
        enqueue = await enqueue_task_only(
            project_name=scope.project_name,
            task_type=task_type,
            media_type="text",
            resource_id=unit_id,
            payload=payload,
            source=caller.task_source,
            user_id=caller.user_id,
            batch_id=batch_id,
            batch_unit_id=unit_id,
            queue=services.queue,
        )
        registered_services = caller.source == "embedded" and not enqueue.get("deduped")
        if registered_services:
            _TEXT_TASK_SERVICES[enqueue["task_id"]] = (scope, services)
        try:
            batch = await services.queue.get_generation_batch(
                project_name=scope.project_name, batch_id=batch_id, user_id=caller.user_id
            )
            if caller.source != "embedded":
                return ToolOutcome(value=batch)
            task = await wait_for_task(enqueue["task_id"], queue=services.queue)
        finally:
            if registered_services:
                _TEXT_TASK_SERVICES.pop(enqueue["task_id"], None)
        if task["status"] == "cancelled":
            problem = problem_from_task_failure(task.get("error_message"), cancelled=True)
            return ToolOutcome(problem=ToolProblem(**problem.model_dump(mode="json")))
        if task["status"] == "failed":
            problem = problem_from_task_failure(task.get("error_message"))
            return ToolOutcome(problem=ToolProblem(**problem.model_dump(mode="json")))
        result = task.get("result") or {}
        if task_type == _TEXT_EPISODE_PLAN:
            return ToolOutcome(value=PlanEpisodesResult.model_validate(result))
        if task_type == _TEXT_EPISODE_SCRIPT and "outcome" in result:
            return ToolOutcome(value=ReferenceAuthoringResult(**result))
        return ToolOutcome(value=TextGenerationResult(**result))
    except BaseException as exc:
        await cleanup_fresh_generation_batch(
            services.queue,
            project_name=scope.project_name,
            batch_id=batch_id,
            user_id=caller.user_id,
            failure=exc,
        )
        if isinstance(exc, WorkerOfflineError):
            return ToolOutcome(problem=ToolProblem(**enqueue_problem(str(exc)).model_dump(mode="json")))
        if isinstance(exc, ActiveTaskRequestConflict):
            return ToolOutcome(
                problem=ToolProblem(
                    "generation_active_task_conflict",
                    "generation_active_task_conflict",
                    action=GenerationAction.WAIT_FOR_TASK,
                    params={"task_id": exc.existing_task_id},
                )
            )
        raise


async def _execute_text_handler(
    operation: str,
    handler: Callable[..., Awaitable[TextGenerationResult]],
    request: TextGenerationRequest,
    scope: ProjectScope,
    services: Services,
) -> ToolOutcome[TextGenerationResult]:
    return await _run_text_generation(
        operation,
        handler(
            request,
            project_name=scope.project_name,
            projects=services.projects,
            config_resolver=services.capabilities,
        ),
    )


_TextInstructions = Annotated[
    str,
    Field(
        max_length=MAX_INSTRUCTIONS_LEN,
        description=(
            "用户对本次生成的附加指令原文（可选）；原样注入 prompt 末尾的「附加指令」分节，"
            f"遵循强度由正文表达，缺省/空白视同未传，最长 {MAX_INSTRUCTIONS_LEN} 字符"
        ),
    ),
]
_DRY_RUN_DESCRIPTION = "仅返回 prompt，不调用模型"


class GenerateEpisodeScriptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    episode_id: PositiveEpisode = Field(description=EPISODE_ID_DESCRIPTION)
    instructions: _TextInstructions | SkipJsonSchema[None] = None
    entry_ids: list[Annotated[str, Field(min_length=1)]] | SkipJsonSchema[None] = Field(
        default=None,
        description="本次编写的范围（分镜 / 单元 id）；省略时为全部待编写条目。点名只划定范围，不授权覆盖已有内容",
    )
    rewrite: bool = Field(
        default=False,
        description="显式重写范围内条目的全部视觉层；省略时补缺，已有的图片 / 视频提示词保留、只补缺失的那一份",
    )
    regenerate: bool = Field(
        default=False,
        description=(
            "仅广告/短片：整份重新生成脚本，替换已有的正式脚本，结果直接成为正式脚本；"
            "不与 entry_ids / rewrite 同用。已有正式脚本时先返回 script_overwrite 丢失清单"
        ),
    )
    overwrite_revision: str | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            "用户听完丢失清单并同意覆盖后，才传入的令牌：提示词重写取 prompt_overwrite.revision，"
            "整份重做取 script_overwrite.revision；带 sha256-v1: 前缀与裸 hex 两种写法等价；不覆盖已有内容时不必给"
        ),
    )
    dry_run: bool = Field(default=False, description=_DRY_RUN_DESCRIPTION)

    @model_validator(mode="before")
    @classmethod
    def _reject_retired_scope(cls, data: Any) -> Any:
        if isinstance(data, dict) and "scope" in data:
            raise ValueError(SCOPE_REMOVED_MESSAGE)
        return data

    @model_validator(mode="after")
    def _regenerate_is_whole_script(self) -> Self:
        if self.regenerate and (self.entry_ids or self.rewrite):
            raise ValueError("regenerate redoes every entry and cannot be combined with entry_ids / rewrite")
        return self

    def text_request(self) -> TextGenerationRequest:
        return TextGenerationRequest(
            episode=self.episode_id,
            instructions=self.instructions,
            entry_ids=tuple(self.entry_ids or ()),
            rewrite=self.rewrite,
            overwrite_revision=self.overwrite_revision,
            dry_run=self.dry_run,
            regenerate=self.regenerate,
        )


class GenerateScriptPlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    episode_id: PositiveEpisode = Field(description=EPISODE_ID_DESCRIPTION)
    source: str | SkipJsonSchema[None] = Field(
        default=None, description="仅接受本集规范集原文路径 source/episode_N.txt，可省略"
    )
    instructions: _TextInstructions | SkipJsonSchema[None] = None
    dry_run: bool = Field(default=False, description=_DRY_RUN_DESCRIPTION)

    def text_request(self) -> TextGenerationRequest:
        return TextGenerationRequest(
            episode=self.episode_id, source=self.source, instructions=self.instructions, dry_run=self.dry_run
        )


async def generate_episode_script(
    request: ToolRequest[GenerateEpisodeScriptRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[Any]:
    text_request = request.value.text_request()
    if text_request.dry_run:
        return await _execute_text_handler(
            "generate_episode_script", generate_episode_script_handler, text_request, scope, services
        )
    try:
        await asyncio.to_thread(
            lambda: prompt_authoring_preflight(
                services.projects.get_project_path(scope.project_name),
                text_request.episode,
                entry_ids=text_request.entry_ids,
                rewrite=text_request.rewrite,
                overwrite_revision=text_request.overwrite_revision,
                regenerate=text_request.regenerate,
            )
        )
    except ScriptOverwriteRequiredError as exc:
        return ToolOutcome(problem=_script_overwrite_problem(exc))
    except PromptOverwriteRequiredError as exc:
        return ToolOutcome(problem=_prompt_overwrite_problem(exc))
    except OperationNotAdmittedError as exc:
        return ToolOutcome(problem=_not_admitted_problem(exc))
    except TextGenerationError as exc:
        return ToolOutcome(problem=ToolProblem("generation_refused", str(exc)))
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"generate_episode_script failed: {exc}"))
    return await _submit_text_task(
        task_type=_TEXT_EPISODE_SCRIPT,
        operation="generate_episode_script",
        unit_id=f"episode-{text_request.episode}",
        payload=text_request.to_payload(),
        scope=scope,
        caller=_caller,
        services=services,
    )


async def generate_script_plan(
    request: ToolRequest[GenerateScriptPlanRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[Any]:
    text_request = request.value.text_request()
    try:
        project = await asyncio.to_thread(services.projects.load_project, scope.project_name)
        content_mode = project.get("content_mode", "narration")
        if content_mode not in {"narration", "drama", "ad"}:
            raise TextGenerationError(f"Unsupported content mode: {content_mode}")
        await asyncio.to_thread(
            lambda: script_plan_preflight(
                services.projects.get_project_path(scope.project_name),
                project,
                text_request.episode,
                text_request.source,
            )
        )
        if is_reference_video_project(project):
            handler, task_type = generate_reference_script_plan, _TEXT_REFERENCE_SCRIPT_PLAN
        elif content_mode == "narration":
            handler, task_type = generate_narration_script_plan, _TEXT_NARRATION_SCRIPT_PLAN
        else:
            handler, task_type = generate_drama_script_plan, _TEXT_DRAMA_SCRIPT_PLAN
    except OperationNotAdmittedError as exc:
        return ToolOutcome(problem=_not_admitted_problem(exc))
    except TextGenerationError as exc:
        return ToolOutcome(problem=ToolProblem("generation_refused", str(exc)))
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"generate_script_plan failed: {exc}"))
    if text_request.dry_run:
        return await _execute_text_handler("generate_script_plan", handler, text_request, scope, services)
    return await _submit_text_task(
        task_type=task_type,
        operation="generate_script_plan",
        unit_id=f"episode-{text_request.episode}",
        payload=text_request.to_payload(),
        scope=scope,
        caller=_caller,
        services=services,
    )


class ConfirmScriptReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    episode_id: PositiveEpisode = Field(description=EPISODE_ID_DESCRIPTION)
    overwrite_revision: str | SkipJsonSchema[None] = Field(
        default=None,
        description="用户听完丢失清单并同意覆盖后，才传入的令牌，取自 script_overwrite.revision；带 sha256-v1: 前缀与裸 hex 两种写法等价；尚无正式脚本时不必给",
    )


async def confirm_script_review(
    request: ToolRequest[ConfirmScriptReviewRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[TextGenerationResult]:
    return await _run_text_generation(
        "confirm_script_review",
        confirm_script_review_handler(
            request.value.episode_id,
            overwrite_revision=request.value.overwrite_revision,
            project_name=scope.project_name,
            projects=services.projects,
            config_resolver=services.capabilities,
        ),
    )


class NoArguments(BaseModel):
    """不带参数的工具请求。"""

    model_config = ConfigDict(extra="forbid", frozen=True)


class ListProjectFilesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["all", "source"] = Field(
        default="all",
        description="列出范围：all 列出全部业务文本文件（project.json、source/、scripts/、drafts/），source 仅列出 source/ 源文",
    )


class EpisodeScriptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    script: str = Field(description="剧本纯文件名（不含目录），如 episode_1.json")


class ScriptPlanContentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    episode_id: PositiveEpisode = Field(description=EPISODE_ID_DESCRIPTION)


class ProjectFileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(
        description="业务文件的项目相对路径（如 project.json、source/episode_1.txt、scripts/episode_1.json）；取自 list_project_files"
    )


class ProjectContent(BaseModel):
    revision: str
    project: dict[str, Any]


class EpisodeScriptContent(BaseModel):
    revision: str
    script_filename: str
    script: dict[str, Any]


class ProjectFileEntry(BaseModel):
    path: str
    size: int
    etag: str


class ProjectFilesContent(BaseModel):
    scope: Literal["all", "source"] = "all"
    revision: str
    files: list[ProjectFileEntry]


class ProjectFileContent(BaseModel):
    revision: str
    etag: str
    path: str
    content: Any


_EPISODE_DIR_RE = re.compile(r"episode_[1-9][0-9]*\Z")
BUSINESS_FILE_MAX_BYTES = 50 * 1024 * 1024
_SCRIPT_PLAN_BUSINESS_FILENAMES = frozenset(
    {
        *SCRIPT_PLAN_FILENAMES.values(),
        *(name for names in SCRIPT_PLAN_LEGACY_FILENAMES.values() for name in names),
        REFERENCE_VIDEO_SCRIPT_PLAN_FILENAME,
        REFERENCE_VIDEO_SCRIPT_PLAN_LEGACY_FILENAME,
    }
)


def _business_path_parts(value: str) -> tuple[str, ...]:
    if not is_str(value) or not value or "\\" in value or "\x00" in value:
        raise ValueError("path must be a POSIX relative path to a business file inside the project")
    pure = PurePosixPath(value)
    parts = pure.parts
    if pure.is_absolute() or ".." in parts or any(part.startswith(".") for part in parts):
        raise ValueError("path is not in the business file allowlist")
    allowed = (
        parts == ("project.json",)
        or (len(parts) == 2 and parts[0] == "source" and pure.suffix.lower() in {".txt", ".md"})
        or (len(parts) == 2 and parts[0] == "scripts" and pure.suffix.lower() == ".json")
        or (
            len(parts) == 3
            and parts[0] == "drafts"
            and _EPISODE_DIR_RE.fullmatch(parts[1]) is not None
            and parts[2] in _SCRIPT_PLAN_BUSINESS_FILENAMES
        )
    )
    if not allowed:
        raise ValueError("path is not in the business file allowlist")
    return parts


def _resolve_business_file(project_dir: Path, relative: str) -> Path:
    parts = _business_path_parts(relative)
    lexical = project_dir
    for part in parts:
        lexical /= part
        if lexical.is_symlink():
            raise ValueError("symbolic links are not allowed")
    return safe_join(project_dir, *parts, require_file=True)


class _BusinessFileTooLargeError(ValueError):
    pass


def _read_business_file(project_dir: Path, relative: str) -> tuple[bytes, Path]:
    parts = _business_path_parts(relative)
    path = project_dir.joinpath(*parts)
    if os.open not in os.supports_dir_fd:
        resolved = _resolve_business_file(project_dir, relative)
        with resolved.open("rb") as handle:
            opened = os.fstat(handle.fileno())
            current = os.lstat(resolved)
            if not stat.S_ISREG(opened.st_mode) or not stat.S_ISREG(current.st_mode):
                raise ValueError("path must point to a regular file")
            if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                raise ValueError("path changed after the safety check")
            raw = handle.read(BUSINESS_FILE_MAX_BYTES + 1)
    else:
        # Only runs in the POSIX branch that supports dir_fd, so the constant always exists
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW  # noqa: TID251 -- 仅在支持 dir_fd 的 POSIX 分支执行，常量必然存在
        directory_fd = os.open(project_dir, directory_flags)
        try:
            for part in parts[:-1]:
                child_fd = os.open(part, directory_flags, dir_fd=directory_fd)
                os.close(directory_fd)
                directory_fd = child_fd
            # Only runs in the POSIX branch that supports dir_fd, so the constant always exists
            file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory_fd)  # noqa: TID251 -- 仅在支持 dir_fd 的 POSIX 分支执行，常量必然存在
            try:
                if not stat.S_ISREG(os.fstat(file_fd).st_mode):
                    raise ValueError("path must point to a regular file")
                with os.fdopen(file_fd, "rb", closefd=False) as handle:
                    raw = handle.read(BUSINESS_FILE_MAX_BYTES + 1)
            finally:
                os.close(file_fd)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise ValueError("path must point to a regular file without symlinks") from exc
        finally:
            os.close(directory_fd)
    if len(raw) > BUSINESS_FILE_MAX_BYTES:
        raise _BusinessFileTooLargeError(f"File exceeds the {BUSINESS_FILE_MAX_BYTES}-byte read limit")
    return raw, path


def _decode_business_file(project_dir: Path, relative: str) -> tuple[Any, str, str, int]:
    raw, path = _read_business_file(project_dir, relative)
    etag = prefixed(hashlib.sha256(raw).hexdigest())
    text = raw.decode("utf-8")
    if path.suffix.lower() == ".json":
        content = json.loads(text)
        revision = prefixed_canonical_json_digest(content)
    else:
        content = text
        revision = etag
    return content, revision, etag, len(raw)


def _business_file_entries(
    project_dir: Path,
    *,
    source_only: bool = False,
) -> list[ProjectFileEntry]:
    candidates = [] if source_only else [project_dir / "project.json"]
    for dirname in ("source",) if source_only else ("source", "scripts"):
        directory = project_dir / dirname
        if directory.is_dir() and not directory.is_symlink():
            candidates.extend(directory.iterdir())
    drafts = project_dir / "drafts"
    if not source_only and drafts.is_dir() and not drafts.is_symlink():
        for episode_dir in drafts.iterdir():
            if episode_dir.is_dir() and not episode_dir.is_symlink() and _EPISODE_DIR_RE.fullmatch(episode_dir.name):
                candidates.extend(episode_dir.iterdir())

    entries: list[ProjectFileEntry] = []
    for candidate in candidates:
        try:
            relative = candidate.relative_to(project_dir).as_posix()
            raw, _path = _read_business_file(project_dir, relative)
            etag = prefixed(hashlib.sha256(raw).hexdigest())
            size = len(raw)
        except (FileNotFoundError, OSError, TypeError, ValueError):
            continue
        entries.append(ProjectFileEntry(path=relative, size=size, etag=etag))
    return sorted(entries, key=lambda entry: entry.path)


def _file_problem(name: str, exc: BaseException) -> ToolProblem:
    if isinstance(exc, FileNotFoundError):
        return ToolProblem(
            "file_not_found",
            f"{name}: file does not exist; call list_project_files first to check the paths available in this project",
            action="list_project_files",
        )
    if isinstance(exc, (json.JSONDecodeError, UnicodeError)):
        return ToolProblem("invalid_content", f"{name}: file is not valid UTF-8 JSON/text", action="check_file_encoding")
    if isinstance(exc, _BusinessFileTooLargeError):
        return ToolProblem("file_too_large", str(exc), action="split_or_reduce_file")
    if isinstance(exc, (TypeError, ValueError)):
        return ToolProblem(
            "unsafe_path",
            f"{exc}; only the project business text files within list_project_files can be read (project.json, source/, scripts/, drafts/episode_N/script_plan*.json)",
            action="list_project_files",
        )
    return ToolProblem("internal_error", f"{name} failed: {exc}")


def _get_project_content_sync(project_name: str, projects: ProjectManager) -> ProjectContent:
    project = projects.load_project(project_name)
    return ProjectContent(revision=prefixed_canonical_json_digest(project), project=project)


async def get_project_content(
    _request: ToolRequest[NoArguments],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[ProjectContent]:
    try:
        content = await asyncio.to_thread(_get_project_content_sync, scope.project_name, services.projects)
    except FileNotFoundError as exc:
        return ToolOutcome(problem=ToolProblem("project_not_found", f"Project not found or no project.json: {exc}"))
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"get_project_content failed: {exc}"))
    return ToolOutcome(value=content)


async def get_episode_script(
    request: ToolRequest[EpisodeScriptRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[EpisodeScriptContent]:
    """Read an episode's script and issue a revision; projects whose migration failed get no revision and the full
    migration problem is returned.
    """
    filename = request.value.script
    if not filename or "/" in filename or "\\" in filename or filename in {".", ".."}:
        return ToolOutcome(problem=ToolProblem("invalid_request", "script must be a bare file name"))
    try:
        failure = await asyncio.to_thread(project_migration_failure, scope.project_name, services.projects)
        if failure is not None:
            return ToolOutcome(problem=_migration_tool_problem(failure))
        script = await asyncio.to_thread(services.projects.load_script_readonly, scope.project_name, filename)
    except FileNotFoundError as exc:
        return ToolOutcome(problem=ToolProblem("file_not_found", str(exc)))
    except (TypeError, ValueError) as exc:
        return ToolOutcome(problem=ToolProblem("invalid_request", str(exc)))
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"get_episode_script failed: {exc}"))
    return ToolOutcome(
        value=EpisodeScriptContent(revision=script_revision(script), script_filename=filename, script=script)
    )


PromptPreviewTargetType = Literal[
    "script_item",
    "character",
    "scene",
    "prop",
    "product",
    "character_derivative",
]
"""Unified prompt preview target types: shot / reference video unit, the four asset image kinds and character derivative images."""


class PromptPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    target_type: PromptPreviewTargetType = Field(
        default="script_item",
        description=(
            "预览目标类型：script_item（分镜条目或参考生视频单元）、"
            "character / scene / prop / product（资产图）或 character_derivative（角色衍生图）"
        ),
    )
    target_id: str = Field(
        min_length=1,
        description=(
            "目标 ID：script_item 为分镜/单元 ID（如 E1S01、E1U1）；"
            "资产图为资产名；character_derivative 为「角色名/衍生名」"
        ),
    )
    script: str | SkipJsonSchema[None] = Field(
        default=None,
        description="剧本纯文件名（不含目录，如 episode_1.json）；仅 target_type=script_item 时必填",
    )
    description: str | SkipJsonSchema[None] = Field(
        default=None,
        description="可选草稿描述（仅资产/衍生图生效）；省略时使用项目内已保存的描述",
    )

    @model_validator(mode="after")
    def _validate_target_fields(self) -> Self:
        if self.target_type == "script_item":
            if not self.script:
                raise ValueError("target_type='script_item' requires script (a bare file name, e.g. episode_1.json)")
            if "/" in self.script or "\\" in self.script or self.script in {".", ".."}:
                raise ValueError("script must be a bare file name (no path separators), e.g. episode_1.json")
            if self.description is not None:
                raise ValueError("target_type='script_item' does not support the description parameter")
        elif self.script is not None:
            raise ValueError("only target_type='script_item' uses the script parameter")
        return self


@dataclass(frozen=True)
class PromptPreviewResult:
    """Return contract of the unified polymorphic prompt preview.

    ``prompts`` is keyed by generation side (e.g. ``script_item`` has ``storyboard_image`` and ``video``,
    downstream asset / derivative images can use ``asset_sheet``); every value is a unified :class:`RenderedPrompt`.
    """

    target_type: str
    target_id: str
    prompts: dict[str, RenderedPrompt]
    script: str | None = None
    content_mode: str | None = None


type PromptPreviewHandler = Callable[
    [PromptPreviewRequest, ProjectScope, Services], Awaitable[ToolOutcome[PromptPreviewResult]]
]


async def _preview_script_item_prompts(
    value: PromptPreviewRequest,
    scope: ProjectScope,
    services: Services,
) -> ToolOutcome[PromptPreviewResult]:
    assert value.script is not None
    try:
        preview: ItemPromptPreview = await preview_item_prompts(
            scope.project_name, value.script, value.target_id, projects=services.projects
        )
    except ScriptItemNotFound:
        return ToolOutcome(
            problem=ToolProblem(
                "item_not_found",
                f"Script {value.script} has no item {value.target_id}; call get_episode_script first to check the item ID",
                action="check_episode_script",
                params={"script": value.script, "target_id": value.target_id},
            )
        )
    except FileNotFoundError as exc:
        return ToolOutcome(
            problem=ToolProblem(
                "file_not_found",
                f"{exc}; call list_project_files first to check the script file names under scripts/",
                action="list_project_files",
                params={"script": value.script},
            )
        )
    except (TypeError, ValueError) as exc:
        return ToolOutcome(problem=ToolProblem("invalid_request", str(exc)))
    return ToolOutcome(
        value=PromptPreviewResult(
            target_type="script_item",
            target_id=preview.item_id,
            script=value.script,
            content_mode=preview.content_mode,
            prompts={
                "storyboard_image": preview.storyboard_image,
                "video": preview.video,
            },
        )
    )


async def _preview_asset_prompt(
    value: PromptPreviewRequest,
    scope: ProjectScope,
    services: Services,
) -> ToolOutcome[PromptPreviewResult]:
    def _load() -> tuple[dict[str, Any], Path, str, str, str | None, str, str]:
        project = services.projects.load_project(scope.project_name)
        project_path = services.projects.get_project_path(scope.project_name)
        if value.target_type == "character_derivative":
            owner_name, derivative_name = split_derivative_artifact_id(value.target_id)
            target = resolve_derivative_target(project, owner_name, derivative_name)
            entry = project[ASSET_SPECS["character"].bucket_key][target.owner_key]
            derivative = derivative_table(entry)[target.derivative_key]
            saved_description = derivative.get("description") if isinstance(derivative, dict) else ""
            description = value.description if value.description is not None else str(saved_description or "")
            canonical_id = derivative_artifact_id(target.owner_key, target.derivative_key)
            return (
                project,
                project_path,
                "character",
                target.owner_key,
                target.derivative_key,
                description,
                canonical_id,
            )

        spec = ASSET_SPECS[value.target_type]
        bucket = project.get(spec.bucket_key)
        asset_key = resolve_asset_key(bucket, value.target_id)
        if asset_key is None or not isinstance(bucket, dict) or not isinstance(bucket.get(asset_key), dict):
            raise KeyError(value.target_id)
        entry = bucket[asset_key]
        saved_description = entry.get("description")
        description = value.description if value.description is not None else str(saved_description or "")
        return project, project_path, spec.asset_type, asset_key, None, description, asset_key

    try:
        (
            project,
            project_path,
            asset_type,
            asset_key,
            derivative_key,
            description,
            canonical_id,
        ) = await asyncio.to_thread(_load)
    except ValueError as exc:
        return ToolOutcome(
            problem=ToolProblem(
                "invalid_request",
                f"Invalid target_id format for {value.target_type}: {exc}",
                params={"target_type": value.target_type, "target_id": value.target_id},
            )
        )
    except (KeyError, NotFoundError):
        hint = "list_character_derivatives" if value.target_type == "character_derivative" else "get_project_content"
        return ToolOutcome(
            problem=ToolProblem(
                "asset_not_found",
                f"Asset {value.target_type}/{value.target_id} does not exist; call {hint} first to check the name",
                action=hint,
                params={"target_type": value.target_type, "target_id": value.target_id},
            )
        )
    except FileNotFoundError as exc:
        return ToolOutcome(problem=ToolProblem("project_not_found", f"Project not found or no project.json: {exc}"))

    rendered = await render_asset_prompt(
        scope.project_name,
        project,
        project_path,
        asset_type=asset_type,
        asset_key=asset_key,
        derivative_key=derivative_key,
        description=description,
    )
    raw_content_mode = project.get("content_mode")
    return ToolOutcome(
        value=PromptPreviewResult(
            target_type=value.target_type,
            target_id=canonical_id,
            content_mode=raw_content_mode if isinstance(raw_content_mode, str) else None,
            prompts={"asset_sheet": rendered},
        )
    )


PROMPT_PREVIEW_HANDLERS: dict[str, PromptPreviewHandler] = {
    "script_item": _preview_script_item_prompts,
    "character": _preview_asset_prompt,
    "scene": _preview_asset_prompt,
    "prop": _preview_asset_prompt,
    "product": _preview_asset_prompt,
    "character_derivative": _preview_asset_prompt,
}


async def get_prompt_preview(
    request: ToolRequest[PromptPreviewRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[PromptPreviewResult]:
    """Unified polymorphic prompt preview entry: read-only, shares the same rendering exit as the real generation
    path, no cost. ``unavailable`` is a stable machine-readable reason code that both hosts pass through as is; the
    finished UI text is rendered by the REST route in the request language.
    """
    try:
        if problem := await migration_gate(scope, services):
            return ToolOutcome(problem=problem)
        handler = PROMPT_PREVIEW_HANDLERS.get(request.value.target_type)
        if handler is None:
            return ToolOutcome(
                problem=ToolProblem(
                    "unsupported_target_type",
                    f"Unsupported prompt preview target type: {request.value.target_type}",
                    params={"supported_target_types": sorted(PROMPT_PREVIEW_HANDLERS)},
                )
            )
        return await handler(request.value, scope, services)
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"get_prompt_preview failed: {exc}"))


def _get_script_plan_content_sync(project_dir: Path, project: dict[str, Any], episode: int) -> ScriptPlanContent:
    kind = script_plan_kind(project)
    if kind is None:
        raise FileNotFoundError
    names = (
        (REFERENCE_VIDEO_SCRIPT_PLAN_FILENAME, REFERENCE_VIDEO_SCRIPT_PLAN_LEGACY_FILENAME)
        if kind == "reference_video"
        else (SCRIPT_PLAN_FILENAMES[kind], *SCRIPT_PLAN_LEGACY_FILENAMES.get(kind, ()))
    )
    for name in names:
        relative = f"drafts/episode_{episode}/{name}"
        try:
            content, revision, etag, _size = _decode_business_file(project_dir, relative)
        except FileNotFoundError:
            continue
        return ScriptPlanContent(revision=revision, etag=etag, episode=episode, path=relative, content=content)
    raise FileNotFoundError


async def get_script_plan_content(
    request: ToolRequest[ScriptPlanContentRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[ScriptPlanContent]:
    episode = request.value.episode_id
    try:
        service = ScriptReviewService(services.projects, config_resolver=services.capabilities)
        result = await service.read_agent_content(
            scope.project_name,
            episode,
            lambda path, project: _get_script_plan_content_sync(path, project, episode),
        )
        if result is None:
            return ToolOutcome(problem=ToolProblem("script_plan_not_applicable", "The current project has no script_plan intermediate state"))
        return ToolOutcome(value=result)
    except ScriptReviewError as exc:
        return ToolOutcome(problem=ToolProblem(exc.code, exc.message))
    except Exception as exc:
        return ToolOutcome(problem=_file_problem("get_script_plan_content", exc))


async def list_project_files(
    request: ToolRequest[ListProjectFilesRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[ProjectFilesContent]:
    scope_kind = request.value.scope
    try:
        files = await asyncio.to_thread(
            lambda: _business_file_entries(
                services.projects.get_project_path(scope.project_name),
                source_only=scope_kind == "source",
            )
        )
        revision = prefixed_canonical_json_digest([entry.model_dump() for entry in files])
        return ToolOutcome(value=ProjectFilesContent(scope=scope_kind, revision=revision, files=files))
    except Exception as exc:
        return ToolOutcome(problem=_file_problem("list_project_files", exc))


async def read_project_file(
    request: ToolRequest[ProjectFileRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[ProjectFileContent]:
    path = request.value.path
    try:
        content, revision, etag, _size = await asyncio.to_thread(
            lambda: _decode_business_file(services.projects.get_project_path(scope.project_name), path)
        )
        return ToolOutcome(value=ProjectFileContent(revision=revision, etag=etag, path=path, content=content))
    except Exception as exc:
        return ToolOutcome(problem=_file_problem("read_project_file", exc))


class CreateProjectToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(description="项目唯一标识，只能包含字母、数字和连字符；后续工具以它寻址项目")
    title: str = Field(default="", description="用户可见的项目标题")
    content_mode: ContentMode = Field(
        default="narration", description="内容模式：narration 说书解说、drama 剧集、ad 广告/短片"
    )
    generation_mode: Literal["storyboard", "reference_video"] = Field(
        default="storyboard", description="生成模式：storyboard 先出分镜图再生视频、reference_video 参考图直接生视频"
    )
    grid_storyboard: bool = Field(default=False, description="是否使用宫格分镜；广告/短片项目不支持")
    # YouReel: one of the supported ratios (lib/project/aspect_ratios.py; owner 2026-11-24)
    aspect_ratio: Literal["16:9", "9:16", "1:1", "4:3", "3:4", "2:3", "4:5", "21:9"] = Field(
        default="9:16", description="画面比例：9:16、16:9、1:1、4:5、21:9（影院宽银幕 ≈ 2.39:1）、2:3、4:3、3:4"
    )
    default_duration: int | None = Field(
        default=None, gt=0, description="默认单镜时长（秒）；缺省不写入，由视频模型能力决定；广告/短片项目不可用"
    )
    target_duration: int | None = Field(default=None, gt=0, description="成片目标时长（秒）；仅广告/短片项目可用")
    brief: str | None = Field(default=None, description="创作简报（卖点、受众等）；仅广告/短片项目可用")
    narration_delivery: NarrationDelivery = Field(
        default=POST_PRODUCTION,
        description=(
            "旁白交付方式：post_production 后期配音（画外音文字随字幕交付，创作者自行配音）、"
            "use_tts 由 ArcReel 生成 TTS 旁白配音；创建后用户可在项目设置里修改"
        ),
    )
    audio_backend: str | SkipJsonSchema[None] = Field(
        default=None,
        description="TTS 模型，形如 provider/model；省略配音三项时整组跟随全局",
    )
    narration_voice: str | SkipJsonSchema[None] = Field(
        default=None, description="旁白音色 id；选择模型后可指定音色，省略取该模型首个建议音色"
    )
    narration_speed: float | None = Field(
        default=None,
        description="配音语速倍率（正数）；项目覆盖中省略或传 null 表示使用供应商默认语速",
    )

    @model_validator(mode="after")
    def validate_mode_fields(self) -> CreateProjectToolRequest:
        if self.content_mode == "ad":
            if self.default_duration is not None:
                raise ValueError("Ad/short projects do not have default_duration")
            if self.grid_storyboard:
                raise ValueError("Ad/short projects do not support grid storyboards")
        elif self.target_duration is not None or self.brief is not None:
            raise ValueError("target_duration and brief are only available for ad/short projects")
        return self


class UploadSourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    filename: str = Field(description="带 .txt 或 .md 扩展名的纯文件名（不含目录、不以点开头）")
    content: str = Field(description="源文件的文本内容")
    on_conflict: OnConflict = Field(
        default="fail",
        description="source/ 下已有同名文件时的处理：fail 拒绝、replace 覆盖、rename 自动改名后写入；role=episode 时不适用",
    )
    role: Literal["whole_source", "episode"] = Field(
        default="whole_source",
        description=(
            "whole_source：登记为整本源文的文件，接在文件清单末尾，供分集规划切分；"
            "episode：登记为一集自带原文的集，接在播出顺序末尾，分配新集 ID，逐集直接做脚本规划"
        ),
    )
    source_kind: SourceKind | None = Field(
        default=None,
        description=(
            "源文件类型，只对剧情演绎项目生效，其他创作类型忽略：novel 小说（缺省），由 AI 改编；"
            "screenplay 用户写好的成品剧本，分集、台词与画外音照用作者原文。替换已登记的同名整本源文文件时保留它原有的类型"
        ),
    )
    revision: str | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            "on_conflict=replace 覆盖已登记的整本源文文件、波及切出集时，上一次调用返回的受影响集清单的 revision；"
            "用户确认清单后原样带回才写入"
        ),
    )


async def list_projects(
    _request: ToolRequest[NoArguments],
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[list[dict[str, Any]]]:
    def _list() -> list[dict[str, Any]]:
        result = []
        for name in sorted(services.projects.list_projects()):
            try:
                project = services.projects.load_project(name)
            except (FileNotFoundError, ValueError):
                continue
            result.append(
                {
                    "name": name,
                    "title": project.get("title", ""),
                    "content_mode": project.get("content_mode"),
                    "generation_mode": project.get("generation_mode"),
                }
            )
        return result

    try:
        return ToolOutcome(value=await asyncio.to_thread(_list))
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"list_projects failed: {exc}"))


_NARRATION_CONFIG_PROBLEMS = {
    "narration_tts_model_required": "To set a project narration override, pass audio_backend (provider/model) first",
    "narration_tts_model_invalid": "audio_backend is not an available TTS model; use an audio provider's provider/model",
    "narration_tts_voice_required": "use_tts needs a non-empty narration_voice",
    "narration_tts_speed_invalid": "narration_speed must be a positive finite number or null",
}


async def create_project(
    request: ToolRequest[CreateProjectToolRequest],
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[dict[str, Any]]:
    value = request.value
    try:
        narration = await new_project_narration_fields(
            NarrationSettingsInput(
                delivery=value.narration_delivery,
                audio_backend=value.audio_backend,
                narration_voice=value.narration_voice,
                narration_speed=value.narration_speed,
                provided=frozenset(value.model_fields_set & {"audio_backend", "narration_voice", "narration_speed"}),
            ),
            resolver=services.capabilities,
        )
    except NarrationConfigError as exc:
        return ToolOutcome(
            problem=ToolProblem("invalid_request", _NARRATION_CONFIG_PROBLEMS.get(exc.code, i18n_message(exc.code)))
        )
    except ModelNotInCatalogError as exc:
        return ToolOutcome(problem=model_not_in_catalog_problem(exc))
    except UnprocessableError as exc:
        return ToolOutcome(problem=ToolProblem("invalid_request", _zh(exc.key, **exc.params)))

    def _create() -> dict[str, Any]:
        name = services.projects.normalize_project_name(value.name)
        with services.projects.creating_project(name, content_mode=value.content_mode, publish=False):
            project = services.projects.create_project_metadata(
                name,
                value.title,
                content_mode=value.content_mode,
                aspect_ratio=value.aspect_ratio,
                default_duration=value.default_duration,
                extras={
                    "generation_mode": value.generation_mode,
                    "grid_storyboard": value.grid_storyboard,
                },
                target_duration=value.target_duration,
                brief=value.brief,
                narration=narration,
            )
        return {"name": name, "project": project}

    try:
        return ToolOutcome(value=await _run_sync_transaction(_create))
    except FileExistsError as exc:
        return ToolOutcome(problem=ToolProblem("project_exists", str(exc)))
    except ValueError as exc:
        return ToolOutcome(problem=ToolProblem("invalid_request", str(exc)))
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"create_project failed: {exc}"))


class SourceReplacement(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    old_text: str = Field(min_length=1, description="要替换的原文片段，须在当前原文里恰好出现一次，逐字匹配")
    new_text: str = Field(description="替换成的文字；空串表示删掉这个片段")


class EditSourceTextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    filename: str | SkipJsonSchema[None] = Field(
        default=None,
        description="要修改的整本源文文件名（source/ 下已登记的纯文件名，如 novel.txt）；与 episode_id 二选一",
    )
    episode_id: int | SkipJsonSchema[None] = Field(
        default=None,
        gt=0,
        description="要修改原文的集 ID，只接受自带原文或无原文的集；切出集的原文要改整本源文的文件。与 filename 二选一",
    )
    replacements: list[SourceReplacement] | SkipJsonSchema[None] = Field(
        default=None,
        min_length=1,
        description="按片段修改：依次在当前原文里替换；与 text 二选一",
    )
    text: str | SkipJsonSchema[None] = Field(default=None, description="整段改写后的完整原文；与 replacements 二选一")
    revision: str | SkipJsonSchema[None] = Field(
        default=None,
        description="修改整本源文的文件、波及切出集时，上一次调用返回的受影响集清单的 revision；用户确认清单后原样带回才写入",
    )

    @model_validator(mode="after")
    def _one_target_one_change(self) -> EditSourceTextRequest:
        if (self.filename is None) == (self.episode_id is None):
            raise ValueError("Give exactly one of filename and episode_id")
        if (self.replacements is None) == (self.text is None):
            raise ValueError("Give exactly one of replacements and text")
        return self


class SourceChangeResult(BaseModel):
    message: str
    #: When True nothing was written; call again with ``revision`` after the user confirms the list of affected
    #: episodes.
    confirmation_required: bool
    #: List of affected episodes (episode IDs, grouped by kind); None when changing an episode that carries its own
    #: source text.
    impact: dict[str, list[int]] | None = None
    revision: str | None = None


def _zh(key: str, **kwargs: Any) -> str:
    return i18n_message(key, "zh", **kwargs)


def _source_change_problem(exc: SourceFileChangeError) -> ToolProblem:
    return ToolProblem(exc.code, f"❌ {_zh(f'source_file_change_{exc.code}')}")


async def _run_source_file_change(
    scope: ProjectScope,
    services: Services,
    revision: str | None,
    command: Callable[[bool], SourceFileChangeOutcome],
) -> SourceFileChangeOutcome | ToolProblem:
    """Run a whole-source file change command (``command(dry_run)``). When executing with a confirmed ``revision``,
    nothing is written if episodes to be removed or retired still have queued or running tasks.
    """
    if revision is not None:
        preview = await run_sync_transaction(command, True)
        if preview.revision == revision:
            for episode in (*preview.impact.retired, *preview.impact.removed):
                if await episode_has_active_tasks(services.queue, scope.project_name, episode):
                    return ToolProblem(
                        "source_file_change_tasks_active", f"❌ {_zh('source_file_change_tasks_active')}"
                    )
    return await _run_sync_transaction(command, False)


def _source_change_result(
    outcome: SourceFileChangeOutcome, project_before: Mapping[str, Any], rel: str
) -> SourceChangeResult:
    impact = outcome.impact.to_dict()
    text = render_source_file_impact_text(impact, project_before, _zh)
    if not outcome.applied:
        message = (
            f"⚠️ Changing {rel} affects the episodes below; nothing has been written yet:\n{text}\n"
            f'Tell the user this list as is; once they confirm, call again as is with revision="{outcome.revision}".'
        )
        return SourceChangeResult(message=message, confirmation_required=True, impact=impact, revision=outcome.revision)
    message = f"✅ Wrote {rel}." + (f"\nThe episode ledger was updated accordingly:\n{text}" if text else "")
    return SourceChangeResult(message=message, confirmation_required=False, impact=impact, revision=outcome.revision)


async def upload_source(
    request: ToolRequest[UploadSourceRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[dict[str, Any]]:
    if problem := await migration_gate(scope, services):
        return ToolOutcome(problem=problem)
    value = request.value

    def _validate() -> None:
        if Path(value.filename).name != value.filename or "\\" in value.filename or value.filename.startswith("."):
            raise ValueError("filename must be a non-hidden file name without a path")
        suffix = Path(value.filename).suffix.lower()
        if suffix not in {".txt", ".md"}:
            raise UnsupportedFormatError(ext=suffix)
        if not services.projects.project_exists(scope.project_name):
            raise FileNotFoundError(f"Project '{scope.project_name}' is missing project.json")
        if value.role == "whole_source" and is_derived_episode_name(f"{Path(value.filename).stem}.txt"):
            raise ValueError(
                f"File name {value.filename} clashes with the episode file name episode_N.txt; rename a whole-source "
                "file before uploading, and upload per-episode source text with role=episode"
            )

    @contextlib.contextmanager
    def _temporary_source() -> Generator[Path]:
        source_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=Path(value.filename).suffix, delete=False) as source:
                source_path = Path(source.name)
                source.write(value.content.encode("utf-8"))
                source.flush()
            yield source_path
        finally:
            if source_path is not None:
                source_path.unlink(missing_ok=True)  # hard-delete: temp -- Agent 上传源文件的临时文件

    def _upload_episode() -> dict[str, Any]:
        _validate()
        with _temporary_source() as source_path:
            extracted = SourceLoader.extract(source_path, original_filename=value.filename)
            project_dir = services.projects.get_project_path(scope.project_name)
            with services.projects.locked_source_registration(scope.project_name) as (_dir, project, undo):
                episode = add_own_source_episode(
                    project_dir, project, extracted.text, undo=undo, source_kind=value.source_kind
                )
                described = describe_episode_for_agent(project, episode)
        return {
            "episode_id": episode,
            "episode": described,
            "path": episode_source_relpath(episode),
            "original_filename": value.filename,
            "used_encoding": extracted.used_encoding,
            "chapter_count": extracted.chapter_count,
        }

    def _insert_whole_source(_dry_run: bool) -> tuple[SourceFileChangeOutcome, Any]:
        _validate()
        loaded: dict[str, Any] = {}
        with _temporary_source() as source_path:

            def _write(source_dir: Path, undo: contextlib.ExitStack) -> str:
                if value.on_conflict == "replace":
                    # The replaced old file, together with the original upload, goes into the project trash; it is
                    # moved back if the transaction fails.
                    trash_source_file(source_dir.parent, f"source/{Path(value.filename).stem}.txt", undo)
                result = SourceLoader.load(
                    source_path, source_dir, original_filename=value.filename, on_conflict=value.on_conflict
                )
                # hard-delete: rollback -- 源文件写入失败时撤销本次写入
                undo.callback(result.normalized_path.unlink, missing_ok=True)
                if result.raw_path is not None:
                    # hard-delete: rollback -- 源文件写入失败时撤销本次写入
                    undo.callback(result.raw_path.unlink, missing_ok=True)
                loaded["result"] = result
                return f"source/{result.normalized_path.name}"

            outcome, _rel = insert_whole_source_file(
                services.projects, scope.project_name, _write, index=None, source_kind=value.source_kind
            )
        return outcome, loaded.get("result")

    def _replacement_text() -> str:
        _validate()
        with _temporary_source() as source_path:
            return SourceLoader.extract(source_path, original_filename=value.filename).text

    try:
        if value.role == "episode":
            return ToolOutcome(value={**await _run_sync_transaction(_upload_episode), "confirmation_required": False})
        normalized_name = f"{Path(value.filename).stem}.txt"
        rel = f"source/{normalized_name}"
        project_before = await asyncio.to_thread(services.projects.load_project, scope.project_name)
        if value.on_conflict == "replace" and rel in whole_source_files(project_before):
            text = await asyncio.to_thread(_replacement_text)
            changed = await _run_source_file_change(
                scope,
                services,
                value.revision,
                lambda dry_run: replace_whole_source_file(
                    services.projects,
                    scope.project_name,
                    normalized_name,
                    text,
                    source_kind=value.source_kind,
                    revision=value.revision,
                    dry_run=dry_run,
                ),
            )
            if isinstance(changed, ToolProblem):
                return ToolOutcome(problem=changed)
            result = _source_change_result(changed, project_before, rel)
            return ToolOutcome(value={**result.model_dump(), "filename": normalized_name, "path": rel})
        _outcome, loaded = await _run_sync_transaction(_insert_whole_source, False)
        return ToolOutcome(
            value={
                "confirmation_required": False,
                "filename": loaded.normalized_path.name,
                "path": f"source/{loaded.normalized_path.name}",
                "original_filename": loaded.original_filename,
                "original_kept": loaded.raw_path is not None,
                "used_encoding": loaded.used_encoding,
                "chapter_count": loaded.chapter_count,
            }
        )
    except FileNotFoundError as exc:
        return ToolOutcome(problem=ToolProblem("project_not_found", str(exc)))
    except SourceFileChangeError as exc:
        return ToolOutcome(problem=_source_change_problem(exc))
    except ValueError as exc:
        return ToolOutcome(problem=ToolProblem("invalid_request", str(exc)))
    except UnsupportedFormatError as exc:
        return ToolOutcome(problem=ToolProblem("unsupported_format", str(exc)))
    except FileSizeExceededError as exc:
        return ToolOutcome(problem=ToolProblem("source_too_large", str(exc)))
    except (SourceDecodeError, CorruptFileError) as exc:
        return ToolOutcome(problem=ToolProblem("invalid_source", str(exc)))
    except ConflictError as exc:
        return ToolOutcome(problem=ToolProblem("source_conflict", str(exc)))
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"upload_source failed: {exc}"))


def _apply_replacements(current: str, replacements: Sequence[SourceReplacement]) -> str:
    text = current
    for item in replacements:
        count = text.count(item.old_text)
        if count != 1:
            where = "was not found" if count == 0 else f"occurs {count} times"
            raise ValueError(f"The snippet \"{item.old_text}\" {where} in the current source text; "
                "it must occur exactly once, include more context")
        text = text.replace(item.old_text, item.new_text, 1)
    return text


async def edit_source_text(
    request: ToolRequest[EditSourceTextRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[SourceChangeResult]:
    if problem := await migration_gate(scope, services):
        return ToolOutcome(problem=problem)
    value = request.value
    project_dir = await asyncio.to_thread(services.projects.get_project_path, scope.project_name)

    def _new_text(path: Path) -> str:
        if value.text is not None:
            return value.text
        try:
            current = normalize_source_text(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"Cannot read the current source text: {exc}") from exc
        return _apply_replacements(current, value.replacements or ())

    try:
        project_before = await asyncio.to_thread(services.projects.load_project, scope.project_name)
        if value.episode_id is not None:
            episode = value.episode_id
            path = episode_source_path(project_dir, episode)
            text = await asyncio.to_thread(_new_text, path)
            await _run_sync_transaction(set_episode_source_text, services.projects, scope.project_name, episode, text)
            name = describe_episode_for_agent(project_before, episode)
            return ToolOutcome(
                value=SourceChangeResult(
                    message=f"✅ Wrote the source text of {name}: {episode_source_relpath(episode)}.", confirmation_required=False
                )
            )
        filename = value.filename or ""
        if Path(filename).name != filename or "\\" in filename:
            raise ValueError("filename must be a bare file name under source/")
        rel = f"source/{filename}"
        if rel not in whole_source_files(project_before):
            raise SourceFileChangeError("source_file_not_found", f"The whole source has no such file: {filename}")
        text = await asyncio.to_thread(_new_text, project_dir / rel)
        changed = await _run_source_file_change(
            scope,
            services,
            value.revision,
            lambda dry_run: edit_whole_source_file(
                services.projects, scope.project_name, filename, text, revision=value.revision, dry_run=dry_run
            ),
        )
        if isinstance(changed, ToolProblem):
            return ToolOutcome(problem=changed)
        return ToolOutcome(value=_source_change_result(changed, project_before, rel))
    except FileNotFoundError as exc:
        return ToolOutcome(problem=ToolProblem("project_not_found", str(exc)))
    except SourceFileChangeError as exc:
        return ToolOutcome(problem=_source_change_problem(exc))
    except EpisodeSourceError as exc:
        return ToolOutcome(problem=ToolProblem(exc.code, f"❌ Failed to change the episode source text: {exc}"))
    except ValueError as exc:
        return ToolOutcome(problem=ToolProblem("invalid_request", str(exc)))
    except Exception as exc:
        return ToolOutcome(problem=_unexpected("edit_source_text", exc))


async def get_workflow_plan(
    request: ToolRequest[WorkflowPlanRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[WorkflowPlan]:
    try:
        plan = await services.workflow_planner.get_plan(
            scope.project_name,
            request.value,
            user_id=_caller.user_id,
            queue=services.queue,
            config_resolver=services.capabilities,
        )
    except WorkflowRequestError as exc:
        return ToolOutcome(problem=ToolProblem("invalid_request", str(exc)))
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"get_workflow_plan failed: {exc}"))
    return ToolOutcome(value=plan)


ModelCapabilitiesMediaType = Literal["image", "video", "grid", "audio"]
"""Media types of the model capability query: image, video, grid and audio."""


class ModelCapabilitiesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    media_type: ModelCapabilitiesMediaType | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            "媒体类型：image（文生图/图生图参考上限）、video（视频模型与时长/尾帧档位）、"
            "grid（宫格档位上限与可选分组参考图统计）或 audio（TTS 能力与可用音色列表）；省略时同时返回全部"
        ),
    )
    episode: PositiveEpisode | SkipJsonSchema[None] = Field(
        default=None,
        description="可选，仅查询 grid 能力时与 script 搭配，返回该集各宫格分组的 reference_inputs 统计",
    )
    script: str | SkipJsonSchema[None] = Field(
        default=None,
        min_length=1,
        description="可选，仅查询 grid 能力时与 episode 搭配的目标剧本文件名（如 episode_1.json）",
    )

    @model_validator(mode="after")
    def _validate_grid_scope(self) -> Self:
        if (self.episode is None) != (self.script is None):
            raise ValueError("episode and script must be given together or both omitted")
        if self.episode is not None and self.media_type not in (None, "grid"):
            raise ValueError("episode and script are only available with media_type='grid' or when it is omitted")
        return self


async def _resolve_image_capabilities(
    project_name: str,
    project: dict[str, Any],
    path: Path,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for bucket in ("t2i", "i2i"):
        try:
            lane = await project_image_lane(project_name, project, path, bucket)
        except ImageBucketCapabilityError as exc:
            result[bucket] = {
                "provider": exc.provider_id,
                "model": exc.model_id,
                "max_reference_images": 0,
                "problem": {"code": exc.code},
            }
        except NoAvailableProviderError as exc:
            result[bucket] = {"problem": no_available_provider_problem(exc).model_dump()}
        except ModelNotInCatalogError as exc:
            result[bucket] = {"problem": model_not_in_catalog_problem(exc).model_dump()}
        except Exception as exc:
            result[bucket] = {"problem": {"code": "capabilities_unresolved", "detail": str(exc)}}
        else:
            result[bucket] = {
                "provider": lane.provider_model.provider_id,
                "model": lane.backend_model,
                "max_reference_images": lane.max_reference_images,
            }
    return result


async def _resolve_video_capabilities(
    project_name: str,
    project: dict[str, Any],
    services: Services,
) -> tuple[dict[str, Any] | None, ToolProblem | None]:
    try:
        payload = await resolve_agent_video_capabilities(
            project,
            config_resolver=services.capabilities,
            projects=services.projects,
            project_name=project_name,
        )
    except VideoRequestFactsError as exc:
        failure = exc.failure
        return None, ToolProblem(
            failure.code,
            f"Cannot resolve video model capabilities: {failure.summary()}",
            action=failure.action,
            params=failure.parameters(),
        )
    except ModelNotInCatalogError as exc:
        return None, model_not_in_catalog_problem(exc)
    except ValueError as exc:
        return None, ToolProblem("capabilities_unresolved", f"Cannot resolve video model capabilities: {exc}")
    except Exception as exc:
        return None, ToolProblem("internal_error", f"get_model_capabilities(video) failed: {exc}")
    return payload, None


async def _resolve_grid_capabilities(
    project_name: str,
    project: dict[str, Any],
    path: Path,
    services: Services,
    *,
    episode: int | None = None,
    script_file: str | None = None,
) -> tuple[dict[str, Any] | None, ToolProblem | None]:
    from lib.artifacts.artifact_activation import resolve_artifact_episode
    from lib.backends.image_errors import ImageCapabilityError
    from lib.script.grid.grid_resolution import resolve_large_grid_allowed
    from lib.script.grid.layout import max_cell_count, plan_grid_chunks, video_aspect_ratio_of
    from lib.script.storyboard_sequence import get_storyboard_items, group_scenes_by_segment_break
    from server.services.admission.image_references import check_grid_image_limit, reference_image_limit

    try:
        allowed = await resolve_large_grid_allowed(project)
        payload: dict[str, Any] = {
            "large_grid_allowed": allowed,
            "max_cell_count": max_cell_count(allow_large_grid=allowed),
        }
        if episode is not None and script_file:
            limit = await reference_image_limit(project_name, project, path)

            def _assemble() -> list[dict[str, Any]]:
                script = services.projects.load_script(project_name, script_file)
                script_episode = resolve_artifact_episode(project=project, script=script, script_filename=script_file)
                if script_episode != episode:
                    raise ValueError(f"Script {script_file} belongs to episode {script_episode}, not the requested episode {episode}")
                items, field, *_ = get_storyboard_items(script)
                inputs: list[dict[str, Any]] = []
                for group in group_scenes_by_segment_break(items, field):
                    for chunk, _layout in plan_grid_chunks(
                        group, video_aspect_ratio_of(project), allow_large_grid=allowed
                    ):
                        ids = [str(item[field]) for item in chunk]
                        try:
                            count = check_grid_image_limit(project, script, path, ids, limit)
                        except ImageCapabilityError as exc:
                            inputs.append(
                                {
                                    "scene_ids": ids,
                                    "count": exc.params["count"],
                                    "limit": limit[0],
                                    "message": _zh(exc.code, **exc.params),
                                }
                            )
                        else:
                            inputs.append({"scene_ids": ids, "count": count, "limit": limit[0]})
                return inputs

            payload["reference_inputs"] = await _run_sync_transaction(_assemble)
        return payload, None
    except FileNotFoundError as exc:
        return None, ToolProblem("script_not_found", f"Script not found: {exc}")
    except ValueError as exc:
        return None, ToolProblem("invalid_request", str(exc))
    except Exception as exc:
        return None, ToolProblem("internal_error", f"get_model_capabilities(grid) failed: {exc}")


async def _resolve_audio_capabilities(
    project: dict[str, Any],
    services: Services,
) -> dict[str, Any]:
    from lib.speech.narration_config import (
        NARRATION_DELIVERY_FIELD,
        TTS_BACKEND_FIELD,
        TTS_SPEED_FIELD,
        TTS_VOICE_FIELD,
    )
    from lib.video_runtime.audio import AudioRuntime, assemble_audio

    base: dict[str, Any] = {
        NARRATION_DELIVERY_FIELD: project.get(NARRATION_DELIVERY_FIELD),
        TTS_VOICE_FIELD: project.get(TTS_VOICE_FIELD),
        TTS_SPEED_FIELD: project.get(TTS_SPEED_FIELD),
        TTS_BACKEND_FIELD: project.get(TTS_BACKEND_FIELD),
    }
    try:
        target = await AudioRuntime(services.capabilities).resolve(project)
        backend = await assemble_audio(target.spec)
    except ModelNotInCatalogError as exc:
        return {
            "configured": False,
            "provider_id": None,
            "model": None,
            "capabilities": [],
            "voices": [],
            "problem": model_not_in_catalog_problem(exc).model_dump(),
            **base,
        }
    except (NoAvailableProviderError, ValueError):
        return {
            "configured": False,
            "provider_id": None,
            "model": None,
            "capabilities": [],
            "voices": [],
            **base,
        }
    except Exception as exc:
        return {
            "configured": False,
            "provider_id": None,
            "model": None,
            "capabilities": [],
            "voices": [],
            "problem": {"code": "capabilities_unresolved", "detail": str(exc)},
            **base,
        }
    return {
        "configured": True,
        "provider_id": target.provider_id,
        "model": backend.model,
        "capabilities": sorted(cap.value for cap in backend.capabilities),
        "voices": [{"id": v.id, "label": i18n_message(v.label)} for v in backend.list_voices()],
        **base,
    }


async def get_model_capabilities(
    request: ToolRequest[ModelCapabilitiesRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[dict[str, Any]]:
    """Unified query of the project's image / video / grid / audio model capabilities and available voices (read-only,
    no provider calls).
    """
    media_type = request.value.media_type
    try:
        project = await asyncio.to_thread(services.projects.load_project, scope.project_name)
        path = await asyncio.to_thread(services.projects.get_project_path, scope.project_name)
    except FileNotFoundError as exc:
        return ToolOutcome(problem=ToolProblem("project_not_found", f"Project not found or no project.json: {exc}"))

    if media_type == "image":
        return ToolOutcome(
            value={"media_type": "image", "image": await _resolve_image_capabilities(scope.project_name, project, path)}
        )
    if media_type == "video":
        video, problem = await _resolve_video_capabilities(scope.project_name, project, services)
        if problem is not None:
            return ToolOutcome(problem=problem)
        return ToolOutcome(value={"media_type": "video", "video": video})
    if media_type == "grid":
        grid, problem = await _resolve_grid_capabilities(
            scope.project_name,
            project,
            path,
            services,
            episode=request.value.episode,
            script_file=request.value.script,
        )
        if problem is not None:
            return ToolOutcome(problem=problem)
        return ToolOutcome(value={"media_type": "grid", "grid": grid})
    if media_type == "audio":
        return ToolOutcome(value={"media_type": "audio", "audio": await _resolve_audio_capabilities(project, services)})

    image = await _resolve_image_capabilities(scope.project_name, project, path)
    video, video_problem = await _resolve_video_capabilities(scope.project_name, project, services)
    grid, grid_problem = await _resolve_grid_capabilities(
        scope.project_name,
        project,
        path,
        services,
        episode=request.value.episode,
        script_file=request.value.script,
    )
    audio = await _resolve_audio_capabilities(project, services)
    return ToolOutcome(
        value={
            "media_type": "all",
            "image": image,
            "video": video if video is not None else {"problem": video_problem.model_dump() if video_problem else None},
            "grid": grid if grid is not None else {"problem": grid_problem.model_dump() if grid_problem else None},
            "audio": audio,
        }
    )


def _script_edit_failure(
    request: PatchEpisodeScriptRequest,
    current: dict[str, Any],
    *,
    code: str,
    reason: str,
    next_action: str,
    operation_index: int | None = None,
    unit_id: str | None = None,
    location: tuple[str | int, ...] = (),
) -> ScriptBatchEditResult:
    revision = script_revision(current)
    episode = current.get("episode")
    return ScriptBatchEditResult(
        success=False,
        script=request.script,
        episode=episode if isinstance(episode, int) and not isinstance(episode, bool) else None,
        before_revision=revision,
        revision=revision,
        problems=(
            ScriptBatchEditProblem(
                code=code,
                operation_index=operation_index,
                unit_id=unit_id,
                locations=(ScriptBatchEditLocation(path=location),) if location else (),
                reason=reason,
                next_action=next_action,
            ),
        ),
    )


def _project_patch_operations(
    script: dict[str, Any],
    operations: list[PatchEpisodeScriptOperation],
) -> tuple[list[dict[str, Any]], list[int], frozenset[int]]:
    """Project public structural ops onto the existing transactional command."""
    preview = copy.deepcopy(script)
    projected: list[dict[str, Any]] = []
    source_indexes: list[int] = []
    fresh_insert_indexes: set[int] = set()

    def append(operation: dict[str, Any], source_index: int, *, fresh_insert: bool = False) -> None:
        if fresh_insert:
            fresh_insert_indexes.add(len(projected))
        projected.append(operation)
        source_indexes.append(source_index)

    for index, operation in enumerate(operations):

        def apply(
            action: Callable[[], Any],
            *,
            location: tuple[str | int, ...],
            unit_id: str | None = None,
            operation_index: int = index,
        ) -> Any:
            try:
                return action()
            except ScriptEditError as exc:
                exc.params.update(operation_index=operation_index, location=location, unit_id=unit_id)
                raise

        if isinstance(operation, PatchUpdateOperation):
            item_id = operation.id
            for field, value in operation.fields.items():
                apply(
                    lambda field=field, value=value, item_id=item_id: patch_field(preview, item_id, field, value),
                    location=("fields", *field.split(".")),
                    unit_id=item_id,
                )
            append(operation.model_dump(mode="python"), index)
            continue

        if isinstance(operation, PatchInsertOperation):
            insert_after_id = operation.after_id
            new_item = operation.item
            apply(
                lambda insert_after_id=insert_after_id, new_item=new_item: insert_segment(
                    preview, insert_after_id, new_item
                ),
                location=("after_id",),
                unit_id=insert_after_id,
            )
            items, id_field, _kind = resolve_items(preview)
            anchor = (
                -1
                if insert_after_id is None
                else next(i for i, item in enumerate(items) if str(item.get(id_field)) == insert_after_id)
            )
            append(
                {"op": "insert_after", "after_id": insert_after_id, "item": copy.deepcopy(items[anchor + 1])},
                index,
                fresh_insert=True,
            )
            continue

        if isinstance(operation, PatchMoveOperation):
            item_id = operation.id
            move_after_id = operation.after_id
            items, id_field, _kind = resolve_items(preview)
            if not any(str(item.get(id_field)) == item_id for item in items):
                raise ScriptEditError(
                    f"No storyboard entry with id={item_id!r}", operation_index=index, location=("id",), unit_id=item_id
                )
            apply(
                lambda item_id=item_id, move_after_id=move_after_id: move_segment(preview, item_id, move_after_id),
                location=("after_id",),
                unit_id=item_id,
            )
            append({"op": "move_after", "id": item_id, "after_id": move_after_id}, index)
            continue

        if isinstance(operation, PatchRemoveOperation):
            item_id = operation.id
            apply(lambda item_id=item_id: remove_segment(preview, item_id), location=("id",), unit_id=item_id)
            append(operation.model_dump(mode="python"), index)
            continue

        item_id = operation.id
        parts = operation.parts
        items, id_field, _kind = resolve_items(preview)
        original_index = next(
            (i for i, item in enumerate(items) if str(item.get(id_field)) == item_id),
            None,
        )
        if original_index is None:
            raise ScriptEditError(
                f"No storyboard entry with id={item_id!r}",
                operation_index=index,
                location=("id",),
                unit_id=item_id,
            )
        previous_id = str(items[original_index - 1].get(id_field)) if original_index else None
        apply(
            lambda item_id=item_id, parts=parts: split_segment(preview, item_id, parts),
            location=("parts",),
            unit_id=item_id,
        )
        items, id_field, _kind = resolve_items(preview)
        anchor = next(i for i, item in enumerate(items) if str(item.get(id_field)) == item_id)
        generated = items[anchor : anchor + len(parts)]
        append({"op": "remove", "id": item_id}, index)
        split_after_id = previous_id
        for part_index, item in enumerate(generated):
            append(
                {"op": "insert_after", "after_id": split_after_id, "item": copy.deepcopy(item)},
                index,
                fresh_insert=part_index > 0,
            )
            split_after_id = str(item[id_field])

    return projected, source_indexes, frozenset(fresh_insert_indexes)


def _remap_operation_indexes(result: ScriptBatchEditResult, source_indexes: list[int]) -> ScriptBatchEditResult:
    if not result.problems:
        return result
    remapped: list[ScriptBatchEditProblem] = []
    for problem in result.problems:
        internal_index = problem.operation_index
        public_index = (
            source_indexes[internal_index]
            if internal_index is not None and 0 <= internal_index < len(source_indexes)
            else internal_index
        )
        locations: list[ScriptBatchEditLocation] = []
        for location in problem.locations:
            path = location.path
            if len(path) >= 2 and path[0] == "operations" and isinstance(path[1], int):
                path = (path[0], public_index if public_index is not None else path[1], *path[2:])
            locations.append(location.model_copy(update={"path": path}))
        remapped.append(problem.model_copy(update={"operation_index": public_index, "locations": tuple(locations)}))
    return result.model_copy(update={"problems": tuple(remapped)})


def _patch_episode_script_sync(
    request: ToolRequest[PatchEpisodeScriptRequest],
    scope: ProjectScope,
    services: Services,
) -> ToolOutcome[ScriptBatchEditResult]:
    try:
        current = services.projects.load_script(scope.project_name, request.value.script)
    except FileNotFoundError:
        return ToolOutcome(problem=ToolProblem("script_not_found", f"Script does not exist: {request.value.script}"))
    except Exception as exc:
        return ToolOutcome(problem=ToolProblem("internal_error", f"patch_episode_script failed: {exc}"))

    if request.value.base_revision != script_revision(current):
        return ToolOutcome(
            value=_script_edit_failure(
                request.value,
                current,
                code="revision_conflict",
                reason="revision_mismatch",
                next_action="refresh_script",
            )
        )

    try:
        projected, source_indexes, fresh_insert_indexes = _project_patch_operations(current, request.value.operations)
    except ScriptEditError as exc:
        latest = services.projects.load_script(scope.project_name, request.value.script)
        if request.value.base_revision != script_revision(latest):
            return ToolOutcome(
                value=_script_edit_failure(
                    request.value,
                    latest,
                    code="revision_conflict",
                    reason="revision_mismatch",
                    next_action="refresh_script",
                )
            )
        raw_operation_index = exc.params.get("operation_index")
        operation_index = raw_operation_index if isinstance(raw_operation_index, int) else None
        raw_location = exc.params.get("location")
        operation_location = raw_location if isinstance(raw_location, tuple) else ()
        raw_unit_id = exc.params.get("unit_id")
        unit_id = raw_unit_id if isinstance(raw_unit_id, str) else None
        return ToolOutcome(
            value=_script_edit_failure(
                request.value,
                current,
                code="operation_invalid",
                reason="operation_invalid",
                next_action="fix_operation",
                operation_index=operation_index,
                unit_id=unit_id,
                location=("operations", operation_index, *operation_location) if operation_index is not None else (),
            )
        )

    command = ScriptBatchEditCommand.model_validate(
        {
            "script": request.value.script,
            "expected_revision": request.value.base_revision,
            "operations": projected,
        }
    )
    result = ScriptBatchEditor(services.projects).execute(
        scope.project_name,
        command,
        fresh_insert_indexes=fresh_insert_indexes,
    )
    return ToolOutcome(value=_remap_operation_indexes(result, source_indexes))


async def patch_episode_script(
    request: ToolRequest[PatchEpisodeScriptRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[ScriptPatchResult]:
    outcome = await _run_sync_transaction(_patch_episode_script_sync, request, scope, services)
    if outcome.value is None:
        return ToolOutcome(problem=outcome.problem)
    return ToolOutcome(value=_script_patch_result(request.value, outcome.value))


async def patch_script_plan(
    request: ToolRequest[PatchScriptPlanRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[ScriptPlanPatchResult]:
    service = ScriptReviewService(services.projects, config_resolver=services.capabilities)
    try:
        result = await service.patch_content(scope.project_name, request.value)
        return ToolOutcome(value=result)
    except ScriptReviewError as exc:
        return ToolOutcome(problem=ToolProblem(exc.code, str(exc), action="get_script_plan_content"))
    except Exception as exc:
        return ToolOutcome(problem=_file_problem("patch_script_plan", exc))


ASSET_TABLES = tuple(spec.bucket_key for spec in ASSET_SPECS.values())
MERGEABLE_ASSET_TABLES = tuple(ASSET_SPECS[asset_type].bucket_key for asset_type in MERGEABLE_ASSET_TYPES)
from server.services.project.project_settings_patch import (
    AGENT_PROJECT_SETTINGS as PROJECT_SETTINGS,
)
from server.services.project.project_settings_patch import (
    apply_project_settings_patch_sync,
    coerce_project_setting_value,
)

PROJECT_OVERVIEW_FIELDS = ("synopsis", "genre", "theme", "world_setting")
EPISODE_META_FIELDS = ("title",)


class ToolMessage(BaseModel):
    message: str


class PlanEpisodesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instructions: str | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            "用户分集附加指令原文（可选，如「按章节对齐切分」）；原样注入规划 prompt 的「附加指令」分节，"
            f"遵循强度由正文表达，需要强约束时在正文写明。每批调用都要重复带上，缺省 / 空白视同未传，最长 {MAX_INSTRUCTIONS_LEN} 字符"
        ),
    )

    @field_validator("instructions")
    @classmethod
    def _validate_instructions(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if len(value) > MAX_INSTRUCTIONS_LEN:
            raise ValueError(f"instructions too long ({len(value)} chars, max {MAX_INSTRUCTIONS_LEN}), shorten and retry")
        return value.strip() or None


class PlanEpisodesResult(ToolMessage):
    episodes: list[dict[str, Any]]
    cursor: dict[str, Any] | None
    source_exhausted: bool
    total_planned: int
    ledger_stats: dict[str, Any] | None


class ResetEpisodePlanningRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    episode_id: PositiveEpisode | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            "从哪个切出集起重置（集 ID）；省略或给播出顺序中第一个切出集为全量重置，其他切出集为部分重置（保留播出顺序中它之前的集）"
        ),
    )
    confirm_consumed: bool = Field(
        default=False,
        strict=True,
        description="已向用户说明波及的已消费集并获确认后置 true；首次调用不传，由工具先返回受影响清单",
    )


class ResetEpisodePlanningResult(ToolMessage):
    confirmation_required: bool
    removed_episodes: list[int] = Field(default_factory=list)
    deleted_files: list[str] = Field(default_factory=list)
    archived_files: list[str] | list[tuple[str, str]] = Field(default_factory=list)
    consumed_episodes: list[int] = Field(default_factory=list)
    #: Episodes converted to having no source text and marked stale (in the confirmation list, the episodes about to be
    #: converted).
    retired_episodes: list[int] = Field(default_factory=list)


class PatchProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    table: str | None = Field(
        default=None,
        description=f"（资产 upsert 分支，与 entries 同时给出）资产表，取值 {list(ASSET_TABLES)} 之一",
        json_schema_extra={"enum": [*ASSET_TABLES, None]},
    )
    entries: dict[str, Any] | None = Field(
        default=None,
        description=(
            "（资产 upsert 分支）{ 名称: { description, voice_style 等字段 } } 映射，至少一条；名称不存在则新增、"
            "存在则合并改字段。角色条目可带 derivatives: { 衍生名: { description } }，登记本体之外的另一套外观，"
            "按衍生名合并（同名改描述、新名加入、未提及的保留），description 写相对本体的变化"
        ),
    )
    settings: dict[str, Any] | None = Field(
        default=None,
        description=(
            f"（settings 写入分支）顶层字段映射，可写字段 {list(PROJECT_SETTINGS)}。"
            "narration_delivery 可独立切换。audio_backend 创建或切换项目配音覆盖，"
            "可同时传 narration_voice 与 narration_speed。单独传 audio_backend: null 恢复跟随全局。"
        ),
    )
    overview: dict[str, Any] | None = Field(
        default=None,
        description=(
            f"（项目概述分支）概述字段映射，键须在白名单 {list(PROJECT_OVERVIEW_FIELDS)} 内；只更新传入字段，"
            "概述不存在时创建"
        ),
    )

    @model_validator(mode="after")
    def _validate_shape(self) -> PatchProjectRequest:
        has_upsert = self.table is not None or self.entries is not None
        branches = (has_upsert, self.settings is not None, self.overview is not None)
        if sum(branches) > 1:
            raise ValueError("Give only one of table/entries, settings, overview, not several")
        if not any(branches):
            raise ValueError("Provide one of table+entries (asset upsert), settings (top-level fields) or overview (project overview)")
        if has_upsert:
            if self.table is None or self.entries is None:
                raise ValueError("The asset upsert branch needs both table and entries")
            if self.table not in ASSET_TABLES:
                raise ValueError(f"table must be one of {list(ASSET_TABLES)}")
            if not self.entries:
                raise ValueError("entries must be a non-empty { name: field object } mapping")
        if self.settings is not None and not self.settings:
            raise ValueError("settings must be a non-empty { field name: value } mapping")
        if self.overview is not None and not self.overview:
            raise ValueError("overview must be a non-empty { field name: value } mapping")
        return self


class PatchProjectResult(ToolMessage):
    operation: Literal["assets", "settings", "overview"]
    changes: dict[str, Any]


class PatchEpisodeMetaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    script: str = Field(description="剧本纯文件名（不含目录），如 episode_1.json")
    field: Literal["title"] = Field(description=f"要编辑的剧本顶层字段，白名单 {list(EPISODE_META_FIELDS)}")
    value: str = Field(description="新值；title 须为非空字符串，首尾空白会被裁剪")

    @field_validator("script")
    @classmethod
    def _validate_script(cls, value: str) -> str:
        if not value or "/" in value or "\\" in value or value in (".", ".."):
            raise ValueError(f"script must be a bare filename; path separators are not allowed: {value!r}")
        return value

    @field_validator("value")
    @classmethod
    def _validate_value(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("title must be a non-empty string")
        return value.strip()


class PatchEpisodeMetaResult(ToolMessage):
    script: str
    field: str
    value: str


class RenameAssetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    table: str = Field(
        description=f"资产表，取值 {list(ASSET_TABLES)} 之一", json_schema_extra={"enum": list(ASSET_TABLES)}
    )
    old_name: str = Field(description="现有资产名")
    new_name: str = Field(description="新资产名；与同表既有资产冲突（按 NFC 归一判定）时整体拒绝")

    @field_validator("table")
    @classmethod
    def _validate_table(cls, value: str) -> str:
        if value not in ASSET_TABLES:
            raise ValueError(f"table must be one of {list(ASSET_TABLES)}")
        return value


class RenameAssetResult(ToolMessage):
    table: str
    old_name: str
    new_name: str
    episodes: int
    references: int
    files: int


class MergeAssetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    table: str = Field(
        description=f"资产表，取值 {list(MERGEABLE_ASSET_TABLES)} 之一",
        json_schema_extra={"enum": list(MERGEABLE_ASSET_TABLES)},
    )
    source: str = Field(description="被并方：合并后从资产表删除")
    target: str = Field(description="保留方：同表的另一个资产，原样保留")
    as_derivative: bool = Field(
        default=False,
        description="仅 characters：true 时把 source 并为 target 的衍生，衍生名取 source 的名字，"
        "描述取 source 的描述，衍生资产图待生成",
    )
    dry_run: bool = Field(default=False, description="true 时只返回按集列出的影响，不做任何更改")

    @field_validator("table")
    @classmethod
    def _validate_table(cls, value: str) -> str:
        if value not in MERGEABLE_ASSET_TABLES:
            raise ValueError(f"table must be one of {list(MERGEABLE_ASSET_TABLES)}")
        return value


class MergeAssetEpisodeImpact(BaseModel):
    episode_id: int
    script_plan: int
    script: int
    draft: int
    prompt_text: int
    speaker: int
    storyboards: int
    videos: int


class MergeAssetResult(ToolMessage):
    table: str
    source: str
    target: str
    as_derivative: bool
    dry_run: bool
    references: int
    aliases_added: list[str]
    derivative_created: str | None
    derivatives_moved: list[str]
    derivatives_folded: list[str]
    episodes: list[MergeAssetEpisodeImpact]


class RetryProjectMigrationResult(ToolMessage):
    workflow_plan: WorkflowPlan


class CompleteScriptPlanRebuildRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    episode_id: int = Field(strict=True, ge=1, description=EPISODE_ID_DESCRIPTION)
    expected_stale_script_plan_revision: str | None = Field(
        description=(
            "重建基线，原样取自制作计划 next_action.args.expected_stale_script_plan_revision（可能为 null，"
            "null 也须显式传；带 sha256-v1: 前缀与裸 hex 两种写法等价）；与项目记录不一致时拒绝"
        )
    )


class CompleteScriptPlanRebuildResult(BaseModel):
    episode_id: int
    script_plan_revision: str


def _unexpected(name: str, exc: BaseException) -> ToolProblem:
    return ToolProblem("internal_error", f"{name} failed: {exc}")


def _migration_tool_problem(failure: MigrationFailureRecord) -> ToolProblem:
    payload = migration_problem(failure).model_dump(mode="json")
    return ToolProblem(
        code=str(payload["code"]),
        detail=str(payload["detail"]),
        action=str(payload["action"]),
        params=payload.get("params"),
    )


async def migration_gate(scope: ProjectScope, services: Services) -> ToolProblem | None:
    failure = await asyncio.to_thread(project_migration_failure, scope.project_name, services.projects)
    return _migration_tool_problem(failure) if failure is not None else None


def _ledger_stats_payload(stats: LedgerStats | None) -> dict[str, Any] | None:
    if stats is None:
        return None
    volume = stats.target_volume
    return {
        "total_episodes": stats.total_episodes,
        "smallest": stats.smallest,
        "median_units": stats.median_units,
        "target_units": volume.units if volume is not None else None,
        "target_units_source": volume.source if volume is not None else None,
        "target_seconds": volume.seconds if volume is not None else None,
    }


def _render_ledger_stats(stats: LedgerStats, project: Mapping[str, Any]) -> list[str]:
    lines = [f"Total episodes so far: {stats.total_episodes}"]
    if stats.smallest:
        smallest = ", ".join(
            f"{describe_episode_for_agent(project, num)} (about {units})" for num, units in stats.smallest
        )
        lines.append(f"Smallest episodes: {smallest}")
    if stats.median_units is not None:
        lines.append(f"Median size across the ledger: about {stats.median_units}")
    if (volume := stats.target_volume) is not None:
        # A converted source must be distinguishable from an explicit setting: when the main Agent checks volume
        # deviation, the converted value has a speech-rate estimate layered on it and must not be treated as a hard
        # target given by the user.
        derived = f" (from the {volume.seconds} s episode target duration)" if volume.source == "duration" else ""
        lines.append(f"Per-episode target size setting: about {volume.units}{derived}")
    lines.append("If the user gave structural preferences such as a total episode count or chapter alignment, check them against the distribution above and tell the user clearly about any deviation.")
    return lines


def _format_plan(result: PlanResult, project: Mapping[str, Any], *, gap: bool = False) -> str:
    # When planning an unsplit gap, ``source_exhausted`` only means this stretch of source text is fully planned;
    # there may still be unplanned source text later in the whole source
    done = "This unsplit stretch of source text is fully planned" if gap else "The source text is fully planned"
    if not result.episodes and result.source_exhausted:
        lines = [f"{done}, there is no new content to plan."]
        if result.ledger_stats is not None:
            lines += _render_ledger_stats(result.ledger_stats, project)
        return "\n".join(lines)
    lines = [f"✅ Planned {len(result.episodes)} episode(s):"]
    for episode in result.episodes:
        status_note = " (stale, downstream artifacts must be redone)" if episode.ledger_status == "stale" else ""
        lines.append(
            f"- {describe_episode_for_agent(project, episode.episode)}{status_note}"
            f" | size about {episode.reading_units} | hook: {episode.hook}"
        )
        lines.append(f"  First sentence: {episode.first_sentence}")
        lines.append(f"  Last sentence: {episode.last_sentence}")
    if result.source_exhausted:
        lines.append(f"{done}.")
    elif result.cursor:
        lines.append(f"Next batch starts at: {result.cursor.get('source_file')} offset {result.cursor.get('offset')}")
    if result.ledger_stats is not None:
        lines += _render_ledger_stats(result.ledger_stats, project)
    else:
        lines.append(f"{result.total_planned} episode(s) planned so far.")
    lines.append(
        "Show the summary above (including each episode's first and last source sentence) to the user for a batch "
        "review; to adjust, first call reset_episode_planning back to the earliest affected episode, then call this "
        "tool again with instructions."
    )
    return "\n".join(lines)


#: Running windows that have had a stop requested (task IDs). A stop request may land before the next window is
#: enqueued: this window was just claimed, or this window contains the end and must wait for the model to return this
#: batch to know whether to enqueue another window. These windows no longer enqueue a next window. The worker and the
#: stop request are both in the service process.
_STOPPED_PLANNING_WINDOWS: set[str] = set()


@dataclass(slots=True)
class _PlanningChain:
    """Web 逐窗规划时，后续任务占用另一个槽，依赖当前任务成功。"""

    task: Mapping[str, Any]
    services: Services
    _queued_next_task_id: str | None = None

    async def queue_next_window(self) -> None:
        task_id = str(self.task["task_id"])
        if task_id in _STOPPED_PLANNING_WINDOWS:
            return
        slot = (
            EPISODE_PLANNING_NEXT_SLOT
            if self.task.get("resource_id") == EPISODE_PLANNING_SLOT
            else EPISODE_PLANNING_SLOT
        )
        next_window = await self.services.queue.enqueue_task(
            project_name=str(self.task["project_name"]),
            task_type=_TEXT_EPISODE_PLAN,
            media_type="text",
            resource_id=slot,
            payload=dict(self.task.get("payload") or {}),
            source=str(self.task.get("source") or "webui"),
            user_id=str(self.task.get("user_id") or DEFAULT_USER_ID),
            dependency_task_id=task_id,
        )
        if not next_window.get("deduped"):
            self._queued_next_task_id = str(next_window["task_id"])
            await self.cancel_if_stopped(suppress_error=True)

    async def cancel_if_stopped(self, *, suppress_error: bool = False) -> None:
        task_id = str(self.task["task_id"])
        next_task_id = self._queued_next_task_id
        if next_task_id is None or task_id not in _STOPPED_PLANNING_WINDOWS:
            return
        try:
            await self.services.queue.cancel_task(next_task_id)
        except Exception:
            if not suppress_error:
                raise
            logging.getLogger(__name__).warning(
                "Failed to cancel the next episode planning window: task_id=%s next_task_id=%s",
                task_id,
                next_task_id,
                exc_info=True,
            )
        else:
            self._queued_next_task_id = None

    def clear_stop_mark(self) -> None:
        _STOPPED_PLANNING_WINDOWS.discard(str(self.task["task_id"]))


async def _execute_plan_episodes(
    request: ToolRequest[PlanEpisodesRequest],
    scope: ProjectScope,
    services: Services,
    *,
    planner_cls: type[EpisodePlanner] = EpisodePlanner,
    chain: _PlanningChain | None = None,
    gap: tuple[str, int] | None = None,
) -> ToolOutcome[Any]:
    if problem := await migration_gate(scope, services):
        return ToolOutcome(problem=problem)
    try:
        try:
            planner = await planner_cls.create(
                await asyncio.to_thread(services.projects.get_project_path, scope.project_name)
            )
            if chain is None:
                result = await planner.plan(instructions=request.value.instructions, gap=gap)
            else:
                result = await planner.plan(
                    instructions=request.value.instructions, on_more_to_plan=chain.queue_next_window, gap=gap
                )
        except TextOutputTruncatedError as exc:
            outcome: ToolOutcome[Any] = ToolOutcome(problem=truncation_problem(exc))
        except TextWaitTimeout as exc:
            outcome = ToolOutcome(problem=ToolProblem(exc.code, str(exc)))
        except NoAvailableProviderError as exc:
            outcome = ToolOutcome(problem=no_available_provider_problem(exc))
        except UnsupportedReasoningEffortError as exc:
            outcome = ToolOutcome(problem=unsupported_reasoning_effort_problem(exc))
        except ModelNotInCatalogError as exc:
            outcome = ToolOutcome(problem=model_not_in_catalog_problem(exc))
        except NoCutPointError as exc:
            outcome = ToolOutcome(
                problem=ToolProblem(
                    "episode_planning_no_cut_point",
                    str(exc),
                    action=GenerationAction.FIX_INPUT,
                    params={"source_file": exc.source_file, "offset": exc.offset},
                )
            )
        except Exception as exc:
            outcome = ToolOutcome(problem=ToolProblem("episode_planning_failed", str(exc) or type(exc).__name__))
        else:
            project = await asyncio.to_thread(services.projects.load_project, scope.project_name)
            value = PlanEpisodesResult(
                message=_format_plan(result, project, gap=gap is not None),
                episodes=[
                    {
                        "episode_id": episode.episode,
                        "position": episode_position(project, episode.episode),
                        "title": episode.title,
                        "hook": episode.hook,
                        "reading_units": episode.reading_units,
                        "ledger_status": episode.ledger_status,
                        "first_sentence": episode.first_sentence,
                        "last_sentence": episode.last_sentence,
                    }
                    for episode in result.episodes
                ],
                cursor=result.cursor,
                source_exhausted=result.source_exhausted,
                total_planned=result.total_planned,
                ledger_stats=_ledger_stats_payload(result.ledger_stats),
            )
            outcome = ToolOutcome(value=value)
        if chain is not None:
            await chain.cancel_if_stopped(suppress_error=outcome.problem is not None)
        return outcome
    finally:
        if chain is not None:
            chain.clear_stop_mark()


def _plan_episodes_preflight(projects: ProjectManager, project_name: str) -> None:
    """Admission for AI episode planning: there is a whole source; reads the same source as workflow status and calls
    the same predicate.
    """
    project = projects.load_project(project_name)
    source = compute_source_revision(projects.get_project_path(project_name), project, SourceScope(kind="all"))
    require_admitted(
        "plan_episodes",
        admit_plan_episodes(
            project.get("content_mode"),
            whole_source=whole_source_present(planning_docs(project, source)),
            replan_pending=replan_candidate(project) is not None,
        ),
    )


async def _plan_episodes_gate(scope: ProjectScope, services: Services) -> ToolProblem | None:
    if problem := await migration_gate(scope, services):
        return problem
    try:
        await asyncio.to_thread(_plan_episodes_preflight, services.projects, scope.project_name)
    except OperationNotAdmittedError as exc:
        return _not_admitted_problem(exc)
    return None


async def plan_episodes(
    request: ToolRequest[PlanEpisodesRequest],
    scope: ProjectScope,
    caller: CallerContext,
    services: Services,
    *,
    planner_cls: type[EpisodePlanner] = EpisodePlanner,
) -> ToolOutcome[Any]:
    """Plan one batch: read one window from the planning start and submit the episodes in it whose story arc is
    complete.
    """
    if problem := await _plan_episodes_gate(scope, services):
        return ToolOutcome(problem=problem)
    if planner_cls is not EpisodePlanner:
        return await _execute_plan_episodes(request, scope, services, planner_cls=planner_cls)
    return await _submit_text_task(
        task_type=_TEXT_EPISODE_PLAN,
        operation="plan_episodes",
        unit_id=EPISODE_PLANNING_SLOT,
        payload=request.value.model_dump(mode="json"),
        scope=scope,
        caller=caller,
        services=services,
        conflict_resource_ids=EPISODE_PLANNING_SLOTS,
    )


async def start_episode_planning(
    request: ToolRequest[PlanEpisodesRequest],
    scope: ProjectScope,
    caller: CallerContext,
    services: Services,
    *,
    gap: tuple[str, int] | None = None,
) -> ToolOutcome[Any]:
    """"AI episode planning": plan window by window from the planning start to the end of the whole source, each window
    being one queued text task.

    Completed windows are each submitted; after a stop (:func:`stop_episode_planning`) or a window failing, the
    episodes already split off are kept; calling again continues from the planning start derived from the ledger.
    Instructions are passed in each window's task payload and are not written to the project.

    ``gap`` is the end point ``(source file, offset)`` of a stretch of unsplit source text: "plan this unsplit
    source text" only plans window by window up to the end of this stretch, and the new episodes are inserted by
    source position, without replacing any episode.
    """
    if problem := await _plan_episodes_gate(scope, services):
        return ToolOutcome(problem=problem)
    payload: dict[str, Any] = {**request.value.model_dump(mode="json"), "continue_to_end": True}
    if gap is not None:
        payload["gap"] = {"source_file": gap[0], "end": gap[1]}
    return await _submit_text_task(
        task_type=_TEXT_EPISODE_PLAN,
        operation="plan_episodes",
        unit_id=EPISODE_PLANNING_SLOT,
        payload=payload,
        scope=scope,
        caller=caller,
        services=services,
        conflict_resource_ids=EPISODE_PLANNING_SLOTS,
    )


class ReplanWindowResult(ToolMessage):
    #: Number of candidate episodes appended in this batch, number of candidate episodes, and whether the candidates
    #: already cover the end of the whole source.
    planned: int
    total: int
    complete: bool


def _replan_refused(exc: ReplanError) -> ToolProblem:
    return ToolProblem("episode_replan_refused", f"❌ Replan could not run: {exc}", params={"reason": exc.code})


async def _active_planning_windows(
    scope: ProjectScope, caller: CallerContext, services: Services
) -> list[dict[str, Any]]:
    return await services.queue.get_active_tasks_for_resources(
        project_name=scope.project_name,
        task_type=_TEXT_EPISODE_PLAN,
        resource_ids=list(EPISODE_PLANNING_SLOTS),
        user_id=caller.user_id,
    )


async def episode_planning_active(scope: ProjectScope, caller: CallerContext, services: Services) -> bool:
    """This project has episode planning (including candidate generation for replanning) queued or running."""
    return bool(await _active_planning_windows(scope, caller, services))


async def start_episode_replan(
    request: ToolRequest[PlanEpisodesRequest],
    scope: ProjectScope,
    caller: CallerContext,
    services: Services,
    *,
    episode: int,
    dry_run: bool = False,
) -> ToolOutcome[Any]:
    """"Replan from this episode": register a candidate and generate window by window to the end of the whole source,
    each window being one queued text task.

    The candidate is written to the project and the episode ledger is untouched; instructions are passed in each
    window's task payload. With ``dry_run`` only the replan scope is returned
    (:class:`lib.episode.episode_replan.ReplanScope`) and no candidate is registered. Rejected when a candidate
    already exists or episode planning is in progress.
    """
    if problem := await _plan_episodes_gate(scope, services):
        return ToolOutcome(problem=problem)
    project_path = await asyncio.to_thread(services.projects.get_project_path, scope.project_name)
    try:
        replan = await asyncio.to_thread(
            lambda: replan_scope(project_path, services.projects.load_project(scope.project_name), episode)
        )
    except ReplanError as exc:
        return ToolOutcome(problem=_replan_refused(exc))
    if dry_run:
        return ToolOutcome(value=replan)
    if active := await _active_planning_windows(scope, caller, services):
        return ToolOutcome(
            problem=ToolProblem(
                "generation_active_task_conflict",
                "generation_active_task_conflict",
                action=GenerationAction.WAIT_FOR_TASK,
                params={"task_id": active[0]["task_id"], "status": active[0]["status"]},
            )
        )
    try:
        candidate_id = await _run_sync_transaction(
            create_replan_candidate, project_path, episode=episode, instructions=request.value.instructions
        )
    except ReplanError as exc:
        return ToolOutcome(problem=_replan_refused(exc))
    outcome = await _submit_replan_window(candidate_id, request.value.instructions, scope, caller, services)
    if outcome.problem is not None:
        # The first window could not be enqueued: the candidate is still empty, so remove it rather than leave an
        # empty candidate blocking planning
        with contextlib.suppress(ReplanError):
            await _run_sync_transaction(discard_replan_candidate, project_path, candidate_id)
    return outcome


async def continue_episode_replan(
    candidate_id: str, scope: ProjectScope, caller: CallerContext, services: Services
) -> ToolOutcome[Any]:
    """Continue generating a candidate that stopped midway: generate window by window from the candidate's end to the
    end of the whole source, reusing the instructions from when it was started.

    Rejected when the candidate no longer exists, already covers the end, or is stale; rejected when episode
    planning is in progress. The candidate itself blocks admission to episode planning, so that check is not used
    here.
    """
    if problem := await migration_gate(scope, services):
        return ToolOutcome(problem=problem)
    if active := await _active_planning_windows(scope, caller, services):
        return ToolOutcome(
            problem=ToolProblem(
                "generation_active_task_conflict",
                "generation_active_task_conflict",
                action=GenerationAction.WAIT_FOR_TASK,
                params={"task_id": active[0]["task_id"], "status": active[0]["status"]},
            )
        )
    project_path = await asyncio.to_thread(services.projects.get_project_path, scope.project_name)
    try:
        instructions = await _run_sync_transaction(resume_replan_candidate, project_path, candidate_id)
    except ReplanError as exc:
        return ToolOutcome(problem=_replan_refused(exc))
    return await _submit_replan_window(candidate_id, instructions, scope, caller, services)


async def _submit_replan_window(
    candidate_id: str, instructions: str | None, scope: ProjectScope, caller: CallerContext, services: Services
) -> ToolOutcome[Any]:
    payload: dict[str, Any] = {
        **PlanEpisodesRequest(instructions=instructions).model_dump(mode="json"),
        "continue_to_end": True,
        "replan": candidate_id,
    }
    return await _submit_text_task(
        task_type=_TEXT_EPISODE_PLAN,
        operation="plan_episodes",
        unit_id=EPISODE_PLANNING_SLOT,
        payload=payload,
        scope=scope,
        caller=caller,
        services=services,
        conflict_resource_ids=EPISODE_PLANNING_SLOTS,
    )


async def _execute_replan_window(
    candidate_id: str,
    instructions: object,
    scope: ProjectScope,
    services: Services,
    *,
    planner_cls: type[EpisodePlanner],
    chain: _PlanningChain,
) -> ToolOutcome[Any]:
    """One window of replanning: take a window from the candidate's end and append the produced episodes to the
    candidate; enqueue the next window when there is still source text to plan.

    When no split point can be found or an error occurs, the interruption reason is recorded on the candidate and
    the part already generated is kept.
    """
    if problem := await migration_gate(scope, services):
        return ToolOutcome(problem=problem)
    outcome = await _draft_replan_window(
        candidate_id, instructions, scope, services, planner_cls=planner_cls, chain=chain
    )
    if outcome.problem is not None:
        reason = "no_cut_point" if outcome.problem.code == "episode_planning_no_cut_point" else "failed"
        await _run_sync_transaction(
            lambda: record_replan_interruption(
                services.projects.get_project_path(scope.project_name), candidate_id, reason
            )
        )
    return outcome


async def _draft_replan_window(
    candidate_id: str,
    instructions: object,
    scope: ProjectScope,
    services: Services,
    *,
    planner_cls: type[EpisodePlanner],
    chain: _PlanningChain,
) -> ToolOutcome[Any]:
    planning_instructions = instructions if isinstance(instructions, str) else None
    try:
        try:
            planner = await planner_cls.create(
                await asyncio.to_thread(services.projects.get_project_path, scope.project_name)
            )
            result: CandidatePlanResult = await planner.plan_candidate(
                candidate_id, planning_instructions, on_more_to_plan=chain.queue_next_window
            )
        except TextOutputTruncatedError as exc:
            outcome: ToolOutcome[Any] = ToolOutcome(problem=truncation_problem(exc))
        except TextWaitTimeout as exc:
            outcome = ToolOutcome(problem=ToolProblem(exc.code, str(exc)))
        except NoAvailableProviderError as exc:
            outcome = ToolOutcome(problem=no_available_provider_problem(exc))
        except UnsupportedReasoningEffortError as exc:
            outcome = ToolOutcome(problem=unsupported_reasoning_effort_problem(exc))
        except ModelNotInCatalogError as exc:
            outcome = ToolOutcome(problem=model_not_in_catalog_problem(exc))
        except NoCutPointError as exc:
            outcome = ToolOutcome(
                problem=ToolProblem(
                    "episode_planning_no_cut_point",
                    str(exc),
                    action=GenerationAction.FIX_INPUT,
                    params={"source_file": exc.source_file, "offset": exc.offset},
                )
            )
        except Exception as exc:
            outcome = ToolOutcome(problem=ToolProblem("episode_planning_failed", str(exc) or type(exc).__name__))
        else:
            done = ", reaching the end of the whole source" if result.source_exhausted else ""
            outcome = ToolOutcome(
                value=ReplanWindowResult(
                    message=f"The new episode plan added {len(result.episodes)} episode(s), {result.total} in total{done}.",
                    planned=len(result.episodes),
                    total=result.total,
                    complete=result.source_exhausted,
                )
            )
        await chain.cancel_if_stopped(suppress_error=outcome.problem is not None)
        return outcome
    finally:
        chain.clear_stop_mark()


def _planning_gap(raw: object) -> tuple[str, int] | None:
    """End point of the gap in the task payload; when missing or of the wrong shape, treated as planning the whole
    source.
    """
    if not isinstance(raw, Mapping):
        return None
    source_file, end = raw.get("source_file"), raw.get("end")
    if isinstance(source_file, str) and isinstance(end, int) and not isinstance(end, bool):
        return source_file, end
    return None


@dataclass(frozen=True, slots=True)
class StopEpisodePlanningResult:
    cancelled: list[str]
    running: list[str]


async def stop_episode_planning(
    scope: ProjectScope, caller: CallerContext, services: Services
) -> StopEpisodePlanningResult:
    """Stop episode planning: cancel queued windows; the running window completes as usual and the episodes it splits
    off are kept, but no next window is enqueued.
    """
    cancelled: list[str] = []
    running: list[str] = []
    seen_running: set[str] = set()
    while True:
        active = await services.queue.get_active_tasks_for_resources(
            project_name=scope.project_name,
            task_type=_TEXT_EPISODE_PLAN,
            resource_ids=list(EPISODE_PLANNING_SLOTS),
            user_id=caller.user_id,
        )
        new_running = False
        for task in active:
            task_id = str(task["task_id"])
            if task.get("status") == "queued":
                try:
                    cancel_result = await services.queue.cancel_task(task_id)
                except TaskNotCancellableError:
                    pass
                else:
                    if cancel_result.get("cancelled"):
                        cancelled.append(task_id)
                    continue
            if task_id not in seen_running:
                seen_running.add(task_id)
                running.append(task_id)
                _STOPPED_PLANNING_WINDOWS.add(task_id)
                new_running = True
        if not new_running:
            break
    return StopEpisodePlanningResult(cancelled=cancelled, running=running)


def _text_result_payload(value: TextGenerationResult) -> dict[str, Any]:
    """Text receipt in the task result: ``warnings``, ``new_assets`` and ``no_pending_authoring`` are only written when
    non-empty, and the read side renders from ``result.warnings``.
    """
    payload: dict[str, Any] = {"message": value.message}
    if value.warnings:
        payload["warnings"] = list(value.warnings)
    if value.new_assets:
        payload["new_assets"] = list(value.new_assets)
    if isinstance(value, ReferenceAuthoringResult):
        payload.update(outcome=value.outcome, written_ids=value.written_ids, failed_units=value.failed_units)
    if value.blocking_issues:
        payload["blocking_issues"] = value.blocking_issues
    if value.no_pending_authoring:
        payload["no_pending_authoring"] = True
    return payload


async def execute_queued_text_task(
    task: dict[str, Any],
    *,
    planner_cls: type[EpisodePlanner] = EpisodePlanner,
    services: Services | None = None,
    before_script_plan_register: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Execute one durable text task through the same host-independent handlers.

    When ``services`` is omitted it is resolved from the current config (global generation queue); tasks registered
    by the embedded host reuse the submitter's collaborators.

    Execute one durable text task through the same host-independent handlers.
    """
    payload = task.get("payload") or {}
    registered = _TEXT_TASK_SERVICES.pop(str(task["task_id"]), None)
    if registered is not None:
        scope, services = registered
    else:
        scope = ProjectScope(project_name=str(task["project_name"]), data_root=DataRootLayout.current().root)
        services = services or Services.defaults(await asyncio.to_thread(ProjectManager, scope.data_root))
    task_type = task["task_type"]
    if task_type == _TEXT_EPISODE_PLAN and isinstance(payload.get("replan"), str):
        outcome = await _execute_replan_window(
            str(payload["replan"]),
            payload.get("instructions"),
            scope,
            services,
            planner_cls=planner_cls,
            chain=_PlanningChain(task=task, services=services),
        )
    elif task_type == _TEXT_EPISODE_PLAN:
        try:
            outcome = await _execute_plan_episodes(
                ToolRequest(PlanEpisodesRequest(instructions=payload.get("instructions"))),
                scope,
                services,
                planner_cls=planner_cls,
                chain=_PlanningChain(task=task, services=services) if payload.get("continue_to_end") else None,
                gap=_planning_gap(payload.get("gap")),
            )
        finally:
            _STOPPED_PLANNING_WINDOWS.discard(str(task["task_id"]))
    else:
        request = TextGenerationRequest(
            episode=payload["episode"],
            source=payload.get("source"),
            instructions=payload.get("instructions"),
            dry_run=bool(payload.get("dry_run")),
            entry_ids=tuple(payload.get("entry_ids") or ()),
            rewrite=bool(payload.get("rewrite")),
            overwrite_revision=payload.get("overwrite_revision"),
            regenerate=bool(payload.get("regenerate")),
        )
        handlers = {
            _TEXT_EPISODE_SCRIPT: ("generate_episode_script", generate_episode_script_handler),
            _TEXT_DRAMA_SCRIPT_PLAN: ("generate_script_plan", generate_drama_script_plan),
            _TEXT_NARRATION_SCRIPT_PLAN: ("generate_script_plan", generate_narration_script_plan),
            _TEXT_REFERENCE_SCRIPT_PLAN: ("generate_script_plan", generate_reference_script_plan),
        }
        try:
            operation, handler = handlers[task_type]
        except KeyError as exc:
            raise ValueError(f"unsupported text task_type: {task_type}") from exc
        if before_script_plan_register is not None and task_type in {
            _TEXT_DRAMA_SCRIPT_PLAN,
            _TEXT_NARRATION_SCRIPT_PLAN,
            _TEXT_REFERENCE_SCRIPT_PLAN,
        }:
            handler = functools.partial(handler, before_register=before_script_plan_register)
        outcome = await _execute_text_handler(operation, handler, request, scope, services)
    if outcome.problem is not None:
        raise QueuedGenerationError(_queued_generation_problem(outcome.problem))
    value = outcome.value
    if isinstance(value, TextGenerationResult):
        return _text_result_payload(value)
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    raise RuntimeError("text task returned no result")


async def reset_episode_planning(
    request: ToolRequest[ResetEpisodePlanningRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
    *,
    resetter: Callable[..., Any] = reset_episode_planning_service,
) -> ToolOutcome[ResetEpisodePlanningResult]:
    if problem := await migration_gate(scope, services):
        return ToolOutcome(problem=problem)
    value = request.value
    project_before = await asyncio.to_thread(services.projects.load_project, scope.project_name)
    try:
        result = await _run_sync_transaction(
            lambda: resetter(
                services.projects.get_project_path(scope.project_name),
                episode_id=value.episode_id,
                confirm_consumed=value.confirm_consumed,
            )
        )
    except (EpisodeResetError, FileNotFoundError) as exc:
        return ToolOutcome(problem=ToolProblem("episode_reset_failed", f"❌ Episode planning reset failed: {exc}"))
    except Exception as exc:
        return ToolOutcome(problem=_unexpected("reset_episode_planning", exc))

    def _episodes(ids: list[int]) -> str:
        return ", ".join(describe_episode_for_agent(project_before, episode_id) for episode_id in ids)

    partial = value.episode_id is not None and value.episode_id != first_cut_episode_id(project_before)
    start = describe_episode_for_agent(project_before, value.episode_id) if value.episode_id is not None else ""
    retired_note = "become episodes without source text marked stale (the source text was replanned), moved to the end of the airing order; scripts, media and other artifacts and their registrations are kept"
    if isinstance(result, ResetConfirmationRequired):
        scope_note = (
            f"cut episodes from {start} on return to unplanned, episodes before it in the airing order stay untouched"
            if partial
            else "all cut episodes return to unplanned, continued planning reads from the start of the whole source"
        )
        lines = ["⚠️ This reset affects episodes that already have artifacts; nothing has been changed yet. "
            f"After confirmation, {scope_note}:"]
        if result.retired_episodes:
            lines.append(f"- {_episodes(result.retired_episodes)}: {retired_note}")
        if result.removed_episodes:
            lines.append(f"- {_episodes(result.removed_episodes)}: no artifacts yet, removed from the ledger")
        if result.deleted_files:
            lines.append(f"- Delete episode files rebuildable from the source range: {', '.join(result.deleted_files)}")
        if result.archived_files:
            lines.append(f"- Rename and keep episode files lacking a source range: {', '.join(result.archived_files)}")
        lines.append("Tell the user this list as is; after the user confirms, call again with confirm_consumed=true.")
        return ToolOutcome(
            value=ResetEpisodePlanningResult(
                message="\n".join(lines),
                confirmation_required=True,
                archived_files=result.archived_files,
                consumed_episodes=result.consumed_episodes,
                removed_episodes=result.removed_episodes,
                deleted_files=result.deleted_files,
                retired_episodes=result.retired_episodes,
            )
        )

    count = len(result.removed_episodes) + len(result.retired_episodes)
    if partial:
        lines = [
            f"✅ Partially reset episode planning: {count} cut episode(s) from {start} on returned to unplanned, "
            "continued planning reads from the end of the last kept cut episode."
        ]
    else:
        lines = [f"✅ Fully reset episode planning: {count} cut episode(s) returned to unplanned, "
            "the next planning reads from the start of the whole source."]
    if result.retired_episodes:
        lines.append(f"{_episodes(result.retired_episodes)}: {retired_note}.")
    if result.removed_episodes:
        lines.append(f"{_episodes(result.removed_episodes)}: no artifacts yet, removed from the ledger.")
    if result.deleted_files:
        lines.append(f"Deleted {len(result.deleted_files)} rebuildable derived episode file(s).")
    if result.archived_files:
        archived = ", ".join(f"{src} → {dst}" for src, dst in result.archived_files)
        lines.append(f"Episode files with no source range record were renamed and kept (content preserved): {archived}")
    lines.append(
        "Call plan_episodes to continue planning; newly planned episodes get new IDs, cleared IDs are not reused."
        if partial
        else "Episodes with their own source text or without source text stay untouched. Call plan_episodes to replan from the start; newly planned episodes get new episode IDs, cleared IDs are not reused."
    )
    return ToolOutcome(
        value=ResetEpisodePlanningResult(
            message="\n".join(lines),
            confirmation_required=False,
            removed_episodes=result.removed_episodes,
            deleted_files=result.deleted_files,
            archived_files=result.archived_files,
            consumed_episodes=result.consumed_episodes,
            retired_episodes=result.retired_episodes,
        )
    )


EpisodeManageAction = Literal["create", "delete", "move", "start_blank_script"]


class ManageEpisodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: EpisodeManageAction = Field(
        description=(
            "操作类型：create 新建集、delete 删除集（两步确认，移入回收站）、"
            "move 调整播出顺序、start_blank_script 为无正式脚本的集建空白正式脚本"
        )
    )
    episode_id: PositiveEpisode | SkipJsonSchema[None] = Field(
        default=None,
        description="目标集 ID；action=delete / move / start_blank_script 时必填",
    )
    after: PositiveEpisode | SkipJsonSchema[None] = Field(
        default=None,
        description="播出顺序锚点（集 ID）：action=create 省略时追加末尾；action=move 省略或 null 时移到最前",
    )
    title: Annotated[str, Field(max_length=200)] | SkipJsonSchema[None] = Field(
        default=None,
        description="仅 action=create 可选：集显示标题",
    )
    hook: Annotated[str, Field(max_length=2000)] | SkipJsonSchema[None] = Field(
        default=None,
        description="仅 action=create 可选：集摘要/看点",
    )
    source_text: str | SkipJsonSchema[None] = Field(
        default=None,
        description="仅 action=create 可选：自带集原文（留空或省略则为无原文集）",
    )
    source_kind: SourceKind | SkipJsonSchema[None] = Field(
        default=None,
        description="仅 action=create 且带 source_text 时可选：剧情演绎集原文类型",
    )
    revision: str | SkipJsonSchema[None] = Field(
        default=None,
        description="仅 action=delete 确认删除时必填：上一步返回的 impact.revision",
    )

    @model_validator(mode="after")
    def _validate_action_fields(self) -> Self:
        if self.action == "create":
            if self.episode_id is not None or self.revision is not None:
                raise ValueError("action='create' does not accept episode_id or revision")
        elif self.action == "delete":
            if self.episode_id is None:
                raise ValueError("action='delete' requires episode_id")
            if any(
                field is not None for field in (self.after, self.title, self.hook, self.source_text, self.source_kind)
            ):
                raise ValueError("action='delete' accepts only episode_id and an optional revision")
        elif self.action == "move":
            if self.episode_id is None:
                raise ValueError("action='move' requires episode_id")
            if any(
                field is not None
                for field in (self.title, self.hook, self.source_text, self.source_kind, self.revision)
            ):
                raise ValueError("action='move' accepts only episode_id and an optional after")
        elif self.action == "start_blank_script":
            if self.episode_id is None:
                raise ValueError("action='start_blank_script' requires episode_id")
            if any(
                field is not None
                for field in (self.after, self.title, self.hook, self.source_text, self.source_kind, self.revision)
            ):
                raise ValueError("action='start_blank_script' accepts only episode_id")
        return self


class ManageEpisodeResult(ToolMessage):
    action: EpisodeManageAction
    episode_id: int
    status: str
    script_file: str | None = None
    impact: dict[str, Any] | None = None
    order: list[int] | None = None


async def manage_episode(
    request: ToolRequest[ManageEpisodeRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[ManageEpisodeResult]:
    """Episode lifecycle operations: create an episode, delete an episode (two-step confirmation, moved to the trash), reorder, and create a blank final script."""
    from lib.episode.episode_deletion import (
        EpisodeDeletionResult,
        render_episode_deletion_text,
    )
    from lib.episode.episode_deletion import (
        delete_episode as delete_episode_entry,
    )
    from lib.episode.episode_management import (
        EpisodeManagementError,
    )
    from lib.episode.episode_management import (
        create_episode as create_episode_entry,
    )
    from lib.episode.episode_management import (
        move_episode as move_episode_entry,
    )
    from lib.script.blank_script import BlankScriptError, start_blank_script
    from server.services.tasks.episode_activity import episode_has_active_tasks

    if problem := await migration_gate(scope, services):
        return ToolOutcome(problem=problem)

    value = request.value
    try:
        if value.action == "create":
            episode = await _run_sync_transaction(
                lambda: create_episode_entry(
                    services.projects,
                    scope.project_name,
                    after=value.after,
                    title=value.title or "",
                    hook=value.hook or "",
                    source_text=value.source_text,
                    source_kind=value.source_kind,
                )
            )
            script_file = f"episode_{episode}.json"
            return ToolOutcome(
                value=ManageEpisodeResult(
                    message=f"✅ Created episode (id={episode})",
                    action="create",
                    episode_id=episode,
                    status="created",
                    script_file=script_file,
                )
            )

        if value.action == "move":
            assert value.episode_id is not None
            episode_id = value.episode_id

            def _move() -> list[int]:
                move_episode_entry(services.projects, scope.project_name, episode_id, after=value.after)
                project = services.projects.load_project(scope.project_name)
                return [
                    int(entry["episode"])
                    for entry in project.get("episodes", [])
                    if isinstance(entry, dict) and isinstance(entry.get("episode"), int)
                ]

            order = await _run_sync_transaction(_move)
            pos = "the front" if value.after is None else f"after episode id={value.after}"
            return ToolOutcome(
                value=ManageEpisodeResult(
                    message=f"✅ Moved episode (id={episode_id}) to {pos}; current airing order: {order}",
                    action="move",
                    episode_id=episode_id,
                    status="moved",
                    order=order,
                )
            )

        if value.action == "start_blank_script":
            assert value.episode_id is not None
            episode_id = value.episode_id
            script_file = await _run_sync_transaction(
                lambda: start_blank_script(services.projects, scope.project_name, episode_id)
            )
            return ToolOutcome(
                value=ManageEpisodeResult(
                    message=(
                        f"✅ Created a blank final script scripts/{script_file} for episode (id={episode_id}); "
                        "call get_episode_script for the base_revision, then add content item by item with patch_episode_script"
                    ),
                    action="start_blank_script",
                    episode_id=episode_id,
                    status="created_blank_script",
                    script_file=script_file,
                )
            )

        assert value.episode_id is not None
        episode_id = value.episode_id
        if value.revision is not None and await episode_has_active_tasks(
            services.queue, scope.project_name, episode_id
        ):
            return ToolOutcome(
                problem=ToolProblem(
                    "episode_tasks_active",
                    _zh("episode_manage_tasks_active"),
                    action="wait_or_cancel_tasks",
                    params={"episode_id": episode_id},
                )
            )

        def _delete() -> tuple[str, dict[str, Any]]:
            outcome = delete_episode_entry(
                services.projects,
                scope.project_name,
                episode_id,
                revision=value.revision,
            )
            impact = outcome.impact.to_dict()
            if isinstance(outcome, EpisodeDeletionResult):
                return "deleted", impact
            text = render_episode_deletion_text(impact, services.projects.load_project(scope.project_name), _zh)
            return "confirmation_required", {**impact, "text": text}

        status, impact = await _run_sync_transaction(_delete)
        if status == "deleted":
            return ToolOutcome(
                value=ManageEpisodeResult(
                    message=f"✅ Deleted episode (id={value.episode_id}) and moved it to the project trash",
                    action="delete",
                    episode_id=value.episode_id,
                    status="deleted",
                    impact=impact,
                )
            )
        return ToolOutcome(
            value=ManageEpisodeResult(
                message=(
                    f"⚠️ Deleting episode (id={value.episode_id}) needs confirmation; nothing done yet.\n"
                    f"{impact.get('text', '')}\n"
                    f"Tell the user this impact as is; after the user confirms, call again with revision={impact.get('revision')}."
                ),
                action="delete",
                episode_id=value.episode_id,
                status="confirmation_required",
                impact=impact,
            )
        )
    except EpisodeManagementError as exc:
        return ToolOutcome(problem=ToolProblem(exc.code, _zh(f"episode_manage_{exc.code}")))
    except EpisodeSourceError as exc:
        return ToolOutcome(problem=ToolProblem(exc.code, str(exc)))
    except BlankScriptError as exc:
        if exc.code == "formal_script_exists":
            return ToolOutcome(
                problem=ToolProblem(
                    "blank_script_formal_exists",
                    _zh("blank_script_formal_exists"),
                    action="edit_existing_script",
                    params={"episode_id": value.episode_id},
                )
            )
        return ToolOutcome(problem=ToolProblem(exc.code, str(exc)))
    except FileNotFoundError as exc:
        return ToolOutcome(problem=_file_problem("manage_episode", exc))
    except Exception as exc:
        return ToolOutcome(problem=_unexpected("manage_episode", exc))


def _format_settings(changes: dict[str, tuple[str, Any]]) -> str:
    set_items = [(key, value) for key, (operation, value) in changes.items() if operation == "set"]
    cleared = [key for key, (operation, _) in changes.items() if operation == "clear"]
    unchanged = [key for key, (operation, _) in changes.items() if operation == "noop"]
    parts = []
    if set_items:
        parts.append("updated " + ", ".join(f"{key}={value}" for key, value in set_items))
    if cleared:
        parts.append("cleared " + ", ".join(cleared))
    if unchanged:
        parts.append("unchanged " + ", ".join(unchanged))
    icon = "ℹ️" if not set_items and not cleared else "✅"
    return f"{icon} settings: {'; '.join(parts) if parts else 'no changes'}"


def _format_overview(changes: dict[str, str]) -> str:
    updated = [key for key, operation in changes.items() if operation == "set"]
    unchanged = [key for key, operation in changes.items() if operation == "noop"]
    parts = []
    if updated:
        parts.append("updated " + ", ".join(updated))
    if unchanged:
        parts.append("unchanged " + ", ".join(unchanged))
    return f"{'ℹ️' if not updated else '✅'} overview: {'; '.join(parts) if parts else 'no changes'}"


def _format_upsert(table: str, result: dict[str, Any]) -> str:
    added = sorted(result.get("added") or [])
    merged = sorted(result.get("merged") or [])
    noop = sorted(result.get("noop") or [])
    dropped_fields = result.get("dropped_fields") or {}
    dropped_legacy = result.get("dropped_legacy") or {}
    parts = []
    if added:
        parts.append(f"added {len(added)}: {', '.join(added)}")
    if merged:
        parts.append(f"merged fields of {len(merged)}: {', '.join(merged)}")
    if noop:
        parts.append(f"skipped {len(noop)} with no writable fields: {', '.join(noop)}")
    lines = [
        f"{'ℹ️' if not added and not merged else '✅'} {table}: {'; '.join(parts) if parts else 'no changes (no entry has writable fields)'}"
    ]
    if dropped_fields:
        detail = "; ".join(f"{name}: {', '.join(fields)}" for name, fields in sorted(dropped_fields.items()))
        lines += [
            f"⚠️  These fields are outside what the Agent may edit, ignored → {detail}",
            "   Note: reference_image is uploaded by the user / managed by the system;",
            "   character_sheet / scene_sheet / prop_sheet are written back by the asset pipeline, not set by hand.",
        ]
    if dropped_legacy:
        detail = "; ".join(f"{name}: {', '.join(fields)}" for name, fields in sorted(dropped_legacy.items()))
        lines.append(f"ℹ️  These legacy fields are deprecated and were not saved → {detail}")
    return "\n".join(lines)


def _patch_project_sync(
    request: ToolRequest[PatchProjectRequest],
    scope: ProjectScope,
    services: Services,
    bridge: EventLoopBridge,
) -> tuple[ToolOutcome[PatchProjectResult], bool, Path | None]:
    value = request.value
    try:
        if value.overview is not None:
            overview_patch = value.overview
            for key, field_value in overview_patch.items():
                if key not in PROJECT_OVERVIEW_FIELDS:
                    raise ValueError(f"overview field {key!r} is not in the allowlist {list(PROJECT_OVERVIEW_FIELDS)}")
                if not isinstance(field_value, str):
                    raise ValueError(f"overview field {key!r} must have a string value, got {field_value!r}")
            changes: dict[str, str] = {}

            def mutate_overview(project_data: dict[str, Any]) -> None:
                overview = project_data.get("overview")
                if not isinstance(overview, dict):
                    overview = {}
                    project_data["overview"] = overview
                for key, field_value in overview_patch.items():
                    changes[key] = "noop" if overview.get(key) == field_value else "set"
                    overview[key] = field_value

            services.projects.update_project(scope.project_name, mutate_overview)
            return (
                ToolOutcome(
                    value=PatchProjectResult(message=_format_overview(changes), operation="overview", changes=changes)
                ),
                False,
                None,
            )
        if value.settings is not None:
            coerced = {}
            try:
                for key, field_value in value.settings.items():
                    if key not in PROJECT_SETTINGS:
                        raise ValueError(f"settings field {key!r} is not in the allowlist {list(PROJECT_SETTINGS)}")
                    coerced[key] = coerce_project_setting_value(key, field_value)
            except ValueError as exc:
                return ToolOutcome(problem=ToolProblem("invalid_request", str(exc))), False, None
            patch_result = apply_project_settings_patch_sync(
                manager=services.projects,
                project_name=scope.project_name,
                patch=coerced,
                bridge=bridge,
                capabilities=services.capabilities,
            )
            return (
                ToolOutcome(
                    value=PatchProjectResult(
                        message=_format_settings(patch_result.diagnostics),
                        operation="settings",
                        changes=patch_result.diagnostics,
                    )
                ),
                patch_result.removed_remote_style,
                patch_result.project_dir,
            )
        assert value.table is not None
        assert value.entries is not None
        changes = services.projects.upsert_assets(scope.project_name, value.table, value.entries)
        return (
            ToolOutcome(
                value=PatchProjectResult(
                    message=_format_upsert(value.table, changes), operation="assets", changes=changes
                )
            ),
            False,
            None,
        )
    except NarrationConfigError as exc:
        return (
            ToolOutcome(
                problem=ToolProblem("invalid_request", _NARRATION_CONFIG_PROBLEMS.get(exc.code, i18n_message(exc.code)))
            ),
            False,
            None,
        )
    except ModelNotInCatalogError as exc:
        return ToolOutcome(problem=model_not_in_catalog_problem(exc)), False, None
    except ApiError as exc:
        return ToolOutcome(problem=ToolProblem("invalid_request", _zh(exc.key, **exc.params))), False, None
    except Exception as exc:
        return ToolOutcome(problem=_unexpected("patch_project", exc)), False, None


async def patch_project(
    request: ToolRequest[PatchProjectRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[PatchProjectResult]:
    outcome, removed_remote_style, project_dir = await _run_sync_transaction(
        _patch_project_sync, request, scope, services, EventLoopBridge.capture()
    )
    if removed_remote_style and project_dir is not None:
        from lib.material.formal_objects import reconcile_and_collect

        try:
            await reconcile_and_collect(scope.project_name, project_dir)
        except Exception:
            logging.getLogger(__name__).warning(
                "Failed to reclaim the final objects after clearing the style reference image project=%s", scope.project_name, exc_info=True
            )
    return outcome


def _patch_episode_meta_sync(
    request: ToolRequest[PatchEpisodeMetaRequest],
    scope: ProjectScope,
    services: Services,
) -> ToolOutcome[PatchEpisodeMetaResult]:
    value = request.value
    try:
        with services.projects.locked_script(scope.project_name, value.script) as script:
            script[value.field] = value.value
    except Exception as exc:
        return ToolOutcome(problem=_unexpected("patch_episode_meta", exc))
    return ToolOutcome(
        value=PatchEpisodeMetaResult(
            message=f"✅ Updated episode {value.field} to \"{value.value}\"",
            script=value.script,
            field=value.field,
            value=value.value,
        )
    )


async def patch_episode_meta(
    request: ToolRequest[PatchEpisodeMetaRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[PatchEpisodeMetaResult]:
    return await _run_sync_transaction(_patch_episode_meta_sync, request, scope, services)


def _merge_episode_line(project: Mapping[str, Any], impact: AssetMergeEpisodeImpact) -> str:
    counts = (
        ("script plan", impact.script_plan),
        ("final script", impact.script),
        ("draft", impact.draft),
        ("prompt text", impact.prompt_text),
        ("speaker", impact.speaker),
    )
    references = ", ".join(f"{label} {count}" for label, count in counts if count) or "no references rewritten"
    return (
        f"- {describe_episode_for_agent(project, impact.episode)}: {references}; "
        f"stale storyboard images {impact.storyboards}, videos {impact.videos}"
    )


def _merge_asset_message(project: Mapping[str, Any], report: AssetMergeReport) -> str:
    how = f"as a derivative of {report.target!r}" if report.as_derivative else f"into {report.target!r}"
    head = (
        f"Preview: merging {report.table} asset {report.source!r} {how} will rewrite {report.references} reference(s)."
        if report.dry_run
        else f"Merged {report.table} asset {report.source!r} {how}, rewrote {report.references} reference(s)."
    )
    lines = [head, *(_merge_episode_line(project, impact) for impact in report.episodes)]
    if report.aliases_added:
        lines.append("Added as aliases of the kept asset: " + ", ".join(report.aliases_added))
    if report.derivative_created is not None:
        lines.append(f"Created derivative {report.derivative_created!r}, asset image pending generation")
    if report.derivatives_moved:
        lines.append("Derivatives moved under the kept asset: " + ", ".join(report.derivatives_moved))
    if report.derivatives_folded:
        lines.append("Folded into an existing derivative of the kept asset with the same name: " + ", ".join(report.derivatives_folded))
    lines.append(
        "The merged asset's description, asset images and version history, voice settings, original images and reference audio are not merged into the kept asset; they will be moved to the project trash."
        if report.dry_run
        else "The merged asset's description, asset images and version history, voice settings, original images and reference audio were moved to the project trash."
    )
    return "\n".join(lines)


async def merge_asset(
    request: ToolRequest[MergeAssetRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[MergeAssetResult]:
    value = request.value

    try:
        report = await merge_project_asset(
            services.projects,
            scope.project_name,
            value.table,
            value.source,
            value.target,
            as_derivative=value.as_derivative,
            dry_run=value.dry_run,
            session_factory=services.sessions,
        )
        project = await asyncio.to_thread(services.projects.load_project, scope.project_name)
    except AssetResourceBusy as exc:
        return ToolOutcome(problem=ToolProblem(exc.key, i18n_message(exc.key)))
    except AssetMergeNotFoundError as exc:
        return ToolOutcome(problem=ToolProblem("invalid_request", f"No asset named {exc.name!r} in {value.table}"))
    except AssetMergeRejectedError as exc:
        return ToolOutcome(problem=ToolProblem("invalid_request", str(exc)))
    except Exception as exc:
        return ToolOutcome(problem=_unexpected("merge_asset", exc))
    return ToolOutcome(
        value=MergeAssetResult(
            message=_merge_asset_message(project, report),
            table=value.table,
            source=report.source,
            target=report.target,
            as_derivative=report.as_derivative,
            dry_run=report.dry_run,
            references=report.references,
            aliases_added=list(report.aliases_added),
            derivative_created=report.derivative_created,
            derivatives_moved=list(report.derivatives_moved),
            derivatives_folded=list(report.derivatives_folded),
            episodes=[
                MergeAssetEpisodeImpact(
                    episode_id=impact.episode,
                    script_plan=impact.script_plan,
                    script=impact.script,
                    draft=impact.draft,
                    prompt_text=impact.prompt_text,
                    speaker=impact.speaker,
                    storyboards=impact.storyboards,
                    videos=impact.videos,
                )
                for impact in report.episodes
            ],
        )
    )


async def rename_asset(
    request: ToolRequest[RenameAssetRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[RenameAssetResult]:
    value = request.value
    try:
        report = await rename_project_asset(
            services.projects,
            scope.project_name,
            value.table,
            value.old_name,
            value.new_name,
            session_factory=services.sessions,
        )
    except AssetResourceBusy as exc:
        return ToolOutcome(problem=ToolProblem(exc.key, i18n_message(exc.key)))
    except Exception as exc:
        return ToolOutcome(problem=_unexpected("rename_asset", exc))
    message = (
        f"Renamed {value.table} asset {report.old_name!r} to {report.new_name!r}: "
        f"updated {report.references} reference(s) across {report.episodes} episode(s), "
        f"moved {report.files} related file(s)."
    )
    return ToolOutcome(
        value=RenameAssetResult(
            message=message,
            table=value.table,
            old_name=report.old_name,
            new_name=report.new_name,
            episodes=report.episodes,
            references=report.references,
            files=report.files,
        )
    )


async def retry_project_migration(
    _request: ToolRequest[NoArguments],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[RetryProjectMigrationResult]:
    project_dir = await asyncio.to_thread(services.projects.get_project_path, scope.project_name)
    try:
        failure = await _run_sync_transaction(
            migrate_project_with_verdict,
            project_dir,
            recorded_episode_ids=recorded_episode_ids_on(asyncio.get_running_loop()),
        )
        if failure is not None:
            return ToolOutcome(problem=_migration_tool_problem(failure))
        plan = await services.workflow_planner.get_plan(
            scope.project_name,
            WorkflowPlanRequest(),
            user_id=_caller.user_id,
            queue=services.queue,
            config_resolver=services.capabilities,
        )
    except Exception as exc:
        try:
            residual = await asyncio.to_thread(load_migration_failure, project_dir)
        except (FileNotFoundError, ValueError, OSError):
            residual = None
        return ToolOutcome(
            problem=_migration_tool_problem(residual) if residual else _unexpected("retry_project_migration", exc)
        )
    return ToolOutcome(
        value=RetryProjectMigrationResult(
            message="✅ Data upgrade complete, project unblocked. Current production plan:\n" + plan.model_dump_json(),
            workflow_plan=plan,
        )
    )


async def complete_script_plan_rebuild(
    request: ToolRequest[CompleteScriptPlanRebuildRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
    *,
    run_sync: Callable[..., Awaitable[Any]] = asyncio.to_thread,
    complete: Callable[..., Any] = complete_stale_script_plan_rebuild,
) -> ToolOutcome[CompleteScriptPlanRebuildResult]:
    if problem := await migration_gate(scope, services):
        return ToolOutcome(problem=problem)
    value = request.value
    try:
        revision = await run_sync(
            complete,
            services.projects,
            scope.project_name,
            value.episode_id,
            value.expected_stale_script_plan_revision,
        )
    except ScriptPlanRebuildCompletionError as exc:
        return ToolOutcome(problem=ToolProblem(exc.code, str(exc)))
    except Exception as exc:
        return ToolOutcome(problem=_unexpected("complete_script_plan_rebuild", exc))
    return ToolOutcome(
        value=CompleteScriptPlanRebuildResult(episode_id=value.episode_id, script_plan_revision=prefixed(revision))
    )


__all__ = [
    "ASSET_TABLES",
    "EPISODE_META_FIELDS",
    "MERGEABLE_ASSET_TABLES",
    "PROJECT_OVERVIEW_FIELDS",
    "PROJECT_SETTINGS",
    "PROMPT_PREVIEW_HANDLERS",
    "ActiveTasksResult",
    "CallerContext",
    "CancelTaskRequest",
    "CancelTaskResult",
    "CompleteScriptPlanRebuildRequest",
    "ConfirmScriptReviewRequest",
    "CreateProjectToolRequest",
    "EditSourceTextRequest",
    "EpisodeManageAction",
    "EpisodeScriptContent",
    "EpisodeScriptRequest",
    "GenerateEpisodeScriptRequest",
    "GenerateScriptPlanRequest",
    "GenerationBatchToolRequest",
    "ListProjectFilesRequest",
    "ManageEpisodeRequest",
    "ManageEpisodeResult",
    "MergeAssetRequest",
    "ModelCapabilitiesMediaType",
    "ModelCapabilitiesRequest",
    "NoArguments",
    "PatchEpisodeMetaRequest",
    "PatchEpisodeScriptRequest",
    "PatchProjectRequest",
    "PatchScriptPlanRequest",
    "PlanEpisodesRequest",
    "ProjectContent",
    "ProjectCostRequest",
    "ProjectCostResult",
    "ProjectCostView",
    "ProjectFileContent",
    "ProjectFileEntry",
    "ProjectFileRequest",
    "ProjectFilesContent",
    "ProjectScope",
    "PromptPreviewHandler",
    "PromptPreviewRequest",
    "PromptPreviewResult",
    "PromptPreviewTargetType",
    "RenameAssetRequest",
    "ResetEpisodePlanningRequest",
    "RetryTaskDownloadRequest",
    "RetryTaskDownloadResult",
    "ScriptPatchResult",
    "ScriptPlanContent",
    "ScriptPlanContentRequest",
    "ScriptPlanPatchResult",
    "ScriptSpeechAdmission",
    "ScriptSpeechProblem",
    "Services",
    "SourceChangeResult",
    "SourceReplacement",
    "TextGenerationError",
    "TextGenerationRequest",
    "TextGenerationResult",
    "ToolOutcome",
    "ToolProblem",
    "ToolRequest",
    "UploadSourceRequest",
    "batch_currency_resolver",
    "cancel_generation_batch",
    "cancel_task",
    "cancel_task_summary",
    "complete_script_plan_rebuild",
    "confirm_script_review",
    "create_project",
    "edit_source_text",
    "generate_episode_script",
    "generate_script_plan",
    "get_episode_script",
    "get_generation_batch",
    "get_model_capabilities",
    "get_project_content",
    "get_project_cost",
    "get_project_cost_summary",
    "get_prompt_preview",
    "get_script_plan_content",
    "get_workflow_plan",
    "list_active_tasks",
    "list_active_tasks_summary",
    "list_project_files",
    "list_projects",
    "manage_episode",
    "merge_asset",
    "patch_episode_meta",
    "patch_episode_script",
    "patch_project",
    "patch_script_plan",
    "plan_episodes",
    "read_project_file",
    "rename_asset",
    "reset_episode_planning",
    "retry_project_migration",
    "retry_task_download",
    "retry_task_download_summary",
    "upload_source",
]
