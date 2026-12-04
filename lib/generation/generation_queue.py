"""
Async generation task queue shared by WebUI and skills.

Wraps TaskRepository with a module-level singleton pattern.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Any

from lib.backends.backend_runtime import install_provider_job_id_store
from lib.catalog.errors import ModelNotInCatalogError
from lib.db import safe_session_factory
from lib.db.base import DEFAULT_USER_ID
from lib.db.repositories.task_repo import TaskNotCancellableError, TaskRepository
from lib.generation.asset_admission import asset_admission_locks, asset_task_target, require_asset_idle
from lib.generation.generation_admission import generation_admission_lock
from lib.generation.generation_batch import (
    GenerationBatchBlockedItem,
    GenerationBatchCancelResult,
    GenerationBatchReadModel,
    GenerationBatchRequestSnapshot,
    build_generation_batch_read_model,
    validate_blocked_items,
)
from lib.generation.render_lane import RENDER_MEDIA_TYPE, RENDER_PROVIDER_ID, is_render_task_type
from lib.generation.task_lifecycle_events import batch_done_changes, emit_task_lifecycle_events
from lib.generation.task_terminal_events import TERMINAL_TASK_STATUSES, emit_task_terminal_events
from lib.infra.async_thread import run_noninterruptible_async, run_sync_transaction
from lib.project.asset_derivatives import DERIVATIVE_TASK_TYPE
from lib.project.project_manager import ProjectManager
from lib.project.project_migration_guard import assert_project_migration_ok

if TYPE_CHECKING:
    from lib.artifacts.artifact_activation import ArtifactCurrencyResolver
    from lib.config.resolver import ConfigResolver, ProviderModel, VideoGenerationType
    from lib.script.reference_video.request_projection import ReferenceUnitRequestProjection

logger = logging.getLogger(__name__)


def _normalized_script_file(script_file: str | None) -> str | None:
    """Script locator shared by enqueue and in-flight probing: `scripts/episode_N.json` and `episode_N.json` are aliases of the same script.

    The dedup key includes the script filename; Web passes the raw ledger value, Agent passes a bare filename, and
    without normalising the same unit would be queued as two tasks.
    """
    return ProjectManager.normalize_script_filename(script_file) if script_file is not None else None


_VIDEO_EXECUTION_IDENTITY_KEYS = frozenset({"video_provider_i2v", "video_provider_r2v"})
_REFERENCE_VIDEO_ENQUEUE_PAYLOAD_KEYS = frozenset({"script_file", "reference_request_options"})


#: Text tasks enqueued by older versions carry the data root at enqueue time in their payload; execution resolves by the current config, and it is not counted when judging sameness either.
_LEGACY_TEXT_PAYLOAD_KEYS = frozenset({"projects_root"})


def text_task_request_facts(payload: dict[str, Any] | None) -> dict[str, Any]:
    """The part of a text task payload describing "what this request does", used to decide whether two submissions are the same request."""
    return {key: value for key, value in (payload or {}).items() if key not in _LEGACY_TEXT_PAYLOAD_KEYS}


def _text_request_facts(task_type: str, payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if not task_type.startswith("text_"):
        return None
    return text_task_request_facts(payload)


def _render_request_facts(task_type: str, payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """A render task's whole payload is the request (edit timeline, revision and version); different requests for the same artifact identity are not deduplicated."""
    return dict(payload or {}) if is_render_task_type(task_type) else None


def _voice_sample_request_facts(task_type: str, payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """Voice samples tell candidate requests apart by voice and line; different parameters are not silently deduplicated onto an in-flight older candidate."""
    if task_type != "voice_sample":
        return None
    data = payload or {}
    return {"voice": data.get("voice"), "prompt": data.get("prompt")}


class ActiveTaskRequestConflict(RuntimeError):
    """An active video task owns the resource with different request facts."""

    def __init__(self, *, resource_id: str, existing_task_id: str) -> None:
        self.resource_id = resource_id
        self.existing_task_id = existing_task_id
        super().__init__(
            f"resource '{resource_id}' already has active task '{existing_task_id}' with different request options"
        )


class GenerationBatchNotFound(ValueError):
    pass


async def cleanup_fresh_generation_batch(
    queue: GenerationQueue,
    *,
    project_name: str,
    batch_id: str,
    user_id: str,
    failure: BaseException,
) -> None:
    """Settle best-effort cleanup without replacing the submission failure."""

    try:
        await run_noninterruptible_async(
            queue.delete_fresh_generation_batch(
                project_name=project_name,
                batch_id=batch_id,
                user_id=user_id,
            )
        )
    except BaseException as cleanup_failure:
        failure.add_note(f"fresh batch cleanup also failed: {cleanup_failure}")


def _reference_request_facts(task_type: str, payload: dict[str, Any] | None) -> dict[str, object] | None:
    if task_type != "reference_video":
        return None

    from lib.script.reference_video.request_projection import ReferenceRequestOptions

    return ReferenceRequestOptions.from_payload(payload or {}).to_payload()


class DispatchProviderChanged(RuntimeError):
    """The execution projection disagrees with the provider slot the worker already holds; must go back to the queue to be reclaimed."""

    def __init__(self, *, claimed_provider_id: str, actual_provider_id: str) -> None:
        self.claimed_provider_id = claimed_provider_id
        self.actual_provider_id = actual_provider_id
        super().__init__(f"dispatch provider changed: {claimed_provider_id} -> {actual_provider_id}")


def ensure_dispatch_provider(claimed_provider_id: str | None, actual_provider_id: str) -> None:
    """Execution entry check: raise :class:`DispatchProviderChanged` when the provider resolved from the project's current
    state disagrees with the slot held at claim time.

    Callers must check before any provider call. ``claimed_provider_id`` being None means the caller was not claimed via
    a worker (direct call), no check.
    """
    if claimed_provider_id is not None and actual_provider_id != claimed_provider_id:
        raise DispatchProviderChanged(claimed_provider_id=claimed_provider_id, actual_provider_id=actual_provider_id)


def reference_video_enqueue_payload(
    payload: dict[str, Any] | None,
    *,
    script_file: str | None,
) -> dict[str, Any]:
    """Narrow a newly enqueued reference-to-video payload to locator and request options.

    Mutable request facts like prompt, references, style, duration are not task snapshots; the worker re-projects from
    the current project/script/unit when it starts. The execution identity after submission is kept in a dedicated
    checkpoint and does not pass through this enqueue boundary.
    """

    normalized = {key: value for key, value in (payload or {}).items() if key in _REFERENCE_VIDEO_ENQUEUE_PAYLOAD_KEYS}
    if "reference_request_options" in normalized:
        from lib.script.reference_video.request_projection import ReferenceRequestOptions

        normalized["reference_request_options"] = ReferenceRequestOptions.from_payload(
            {"reference_request_options": normalized["reference_request_options"]}
        ).to_payload()
    if script_file is not None:
        normalized["script_file"] = script_file
    return normalized


def without_video_execution_identity(payload: dict[str, Any] | None) -> dict[str, Any]:
    """Remove the enqueue-time video identity from the payload, so unsubmitted tasks are projected by the current config."""

    return {key: value for key, value in (payload or {}).items() if key not in _VIDEO_EXECUTION_IDENTITY_KEYS}


without_reference_video_execution_identity = without_video_execution_identity


async def video_bucket_for_queued_task(
    *,
    project: dict | None,
    project_name: str | None,
    task_type: str,
    payload: dict[str, Any] | None,
    resource_id: str | None,
) -> VideoGenerationType | None:
    """Bucketing rule for video tasks, shared by enqueue derivation and worker rate-limit projection, in sync with the execution side (docs/adr/0054).

    Image-to-video / grid -> i2v; reference-to-video calls the public request projection to split by currently available
    assets -- video units without reference images -> i2v, the rest -> r2v. When script / unit / capabilities cannot be
    read, fall back to the representative bucket r2v; the fallback only affects the precision of claim pool filtering and
    rate-limit slot routing, and the execution layer still re-projects when processing starts. Task types outside the
    table return None (no bucket).
    """
    from lib.config.resolver import VIDEO_BUCKET_BY_TASK_TYPE

    if task_type != "reference_video":
        return VIDEO_BUCKET_BY_TASK_TYPE.get(task_type)
    fallback = VIDEO_BUCKET_BY_TASK_TYPE["reference_video"]
    projection = await reference_projection_for_queued_task(
        project=project,
        project_name=project_name,
        payload=payload,
        resource_id=resource_id,
    )
    return projection.hydrated_generation_type if projection is not None else fallback


async def reference_projection_for_queued_task(
    *,
    project: dict | None,
    project_name: str | None,
    payload: dict[str, Any] | None,
    resource_id: str | None,
) -> ReferenceUnitRequestProjection | None:
    """Read the current unit from the task's locator and produce the current-state projection shared by claim and rate limiting."""

    from lib.project.project_manager import get_project_manager
    from lib.script.reference_video.request_projection import (
        ReferenceRequestOptions,
        project_reference_unit_request,
    )
    from lib.script.reference_video.units import find_reference_unit

    script_file = (payload or {}).get("script_file")
    if project is None or not project_name or not script_file or not resource_id:
        return None
    try:
        pm = get_project_manager()
        script = await run_sync_transaction(pm.load_script, project_name, str(script_file))
        project_path = await asyncio.to_thread(pm.get_project_path, project_name)
        unit = find_reference_unit(script, str(resource_id))
        if unit is None:
            return None
        return await project_reference_unit_request(
            project=project,
            script=script,
            unit=unit,
            project_path=project_path,
            # Claim/rate-limit routing only needs the hydrated visual generation type.
            options=ReferenceRequestOptions(),
            check_asset_links=False,
        )
    except Exception:
        logger.debug("reference_video request projection failed, rate-limit routing falls back to the representative bucket", exc_info=True)
        return None


async def resolve_video_execution_for_queued_task(
    *,
    resolver: ConfigResolver,
    project: dict | None,
    project_name: str | None,
    task_type: str,
    payload: dict[str, Any] | None,
    resource_id: str | None,
) -> tuple[ProviderModel, VideoGenerationType | None]:
    """Resolve the current identity and task type bucket of a queued video task, shared by enqueue advisory and worker rate limiting."""

    projection = (
        await reference_projection_for_queued_task(
            project=project,
            project_name=project_name,
            payload=payload,
            resource_id=resource_id,
        )
        if task_type == "reference_video"
        else None
    )
    if projection is not None and projection.request_facts is not None:
        from lib.config.resolver import ProviderModel

        return ProviderModel(
            projection.provider_id or "", projection.model_id or ""
        ), projection.hydrated_generation_type

    generation_type = await video_bucket_for_queued_task(
        project=project,
        project_name=project_name,
        task_type=task_type,
        payload=payload,
        resource_id=resource_id,
    )
    execution_payload = (
        without_video_execution_identity(payload) if task_type in ("video", "reference_video") else payload
    )
    from lib.config.resolver import ProviderModel, VideoBucketCapabilityError
    from lib.video_runtime.resolution import VideoRuntime

    try:
        read = await VideoRuntime(resolver).read_bucket(project, generation_type, payload=execution_payload or {})
    except VideoBucketCapabilityError as exc:
        return ProviderModel(exc.provider_id, exc.model_id), generation_type
    resolved = ProviderModel(read.snapshot.provider_id, read.snapshot.model_id)
    return resolved, generation_type


async def _derive_execution_model_for_enqueue(
    *,
    project_name: str | None,
    payload: dict[str, Any] | None,
    task_type: str,
    media_type: str,
    resource_id: str | None,
) -> tuple[ProviderModel, VideoGenerationType | None] | None:
    """At enqueue, derive the task's advisory provider and video bucket from project + payload.

    ``provider_id`` is stored on the task row; at claim time the worker uses it for pool-full filtering and slot
    ownership; both video generation modes only store an advisory provider, the execution entry checks it against the
    project's current state, and on mismatch rewrites the record and requeues. Same resolution logic as the worker's
    ``_extract_provider``, but returns ``None`` on failure (instead of forcing DEFAULT_PROVIDER) -- letting the task take
    the ``provider_id IS NULL`` fallback branch to be inferred by the worker after claim, which is safer than forcing in a
    possibly wrong provider.
    """
    if media_type == RENDER_MEDIA_TYPE:
        from lib.config.resolver import ProviderModel

        return ProviderModel(RENDER_PROVIDER_ID, ""), None
    if media_type == "text":
        return None
    is_video = media_type == "video" or task_type in ("video", "reference_video")
    is_audio = media_type == "audio" or task_type == "tts"
    video_generation_type: VideoGenerationType | None = None
    try:
        from lib.config.resolver import ConfigResolver, ProviderModel
        from lib.db import async_session_factory
        from lib.project.project_manager import get_project_manager
        from lib.video_runtime.audio import AudioRuntime
        from lib.video_runtime.image_resolution import ImageRuntime

        project: dict | None = None
        if project_name:
            project = await asyncio.to_thread(get_project_manager().load_project, project_name)

        resolver = ConfigResolver(async_session_factory)
        if is_video:
            resolved, video_generation_type = await resolve_video_execution_for_queued_task(
                resolver=resolver,
                project=project,
                project_name=project_name,
                task_type=task_type,
                payload=payload,
                resource_id=resource_id,
            )
        elif is_audio:
            resolved = await AudioRuntime(resolver).read_identity(project, payload or {})
        else:
            # image_edit / derivative sheets are always i2i and known at enqueue (the only exception, see docs/adr/0001), resolved by
            # the i2i slot; the task type of other image tasks is only decided at execution, so take t2i as the representative provider.
            generation_type = "i2i" if task_type in I2I_ONLY_TASK_TYPES else "t2i"
            resolved, _ = await ImageRuntime(resolver).read_identity(project, generation_type, payload=payload or {})
    except ModelNotInCatalogError as exc:
        from lib.config.resolver import ProviderModel

        return ProviderModel(exc.provider_id, exc.model_id), video_generation_type
    except Exception:
        logger.debug("failed to derive the execution identity at enqueue, leaving NULL for the worker to fill in", exc_info=True)
        return None
    if not resolved.provider_id:
        return None
    return resolved, video_generation_type


#: Image task types that always go i2i and are known at enqueue (the only exception in ``docs/adr/0001``): image editing
#: takes the current image as its only input, derivative sheets take the base look's sheet as their only input. Enqueue
#: derivation and worker rate-limit routing resolve these precisely by the i2i slot; other image tasks take t2i as the representative provider.
I2I_ONLY_TASK_TYPES: frozenset[str] = frozenset({"image_edit", DERIVATIVE_TASK_TYPE})

ACTIVE_TASK_STATUSES = ("queued", "running")
TASK_WORKER_LEASE_TTL_SEC = 10.0
TASK_WORKER_HEARTBEAT_SEC = 3.0
TASK_POLL_INTERVAL_SEC = 1.0

_QUEUE_LOCK = threading.Lock()
_QUEUE_INSTANCE: GenerationQueue | None = None


class GenerationQueue:
    """Async queue manager wrapping TaskRepository."""

    def __init__(
        self,
        *,
        session_factory=None,
        project_manager: ProjectManager | None = None,
    ):
        self._session_factory = session_factory or safe_session_factory
        self._project_manager = project_manager

    @property
    def session_factory(self):
        """Session factory this queue persists with; accounting writes that cooperate with the queue reuse the same wiring."""
        return self._session_factory

    async def assert_project_migration_ok(self, project_name: str) -> None:
        await asyncio.to_thread(assert_project_migration_ok, project_name, self._project_manager)

    @asynccontextmanager
    async def _task_repo(self) -> AsyncGenerator[TaskRepository]:
        """Open a TaskRepository session, and on exit publish the persisted task terminal states to the project event bus.

        Also published on exit: the tasks the session created (``task_queued``, signal bus) and the ``batch_done`` of
        generation batches the terminal states completed (in the terminal states' own change batch).

        Publishing happens after the session exits rather than inside the repo: publishing directly inside the repo would let
        the frontend read state not yet committed. If the body raises, the session does not commit and nothing is published
        -- no persisted terminal state, nothing to announce.

        All methods of this class get the repo through this entry, so publishing terminal events is a structural guarantee
        rather than something each place must remember to hook: new methods that write terminal states get publishing
        automatically and cannot miss it.

        打开一条 TaskRepository 会话，退出时把落地的任务终态发上项目事件总线。

        退出时一并发布：本会话新建的任务（``task_queued``，信号总线），以及终态完成的生成批次的
        ``batch_done``（与终态同一变更批）。

        发布放在会话退出之后而非 repo 内部：repo 内直接发会让前端读到尚未提交的状态。
        body 抛异常时会话不提交、发布也不发生——没有终态落库就没有终态可通告。

        本类所有方法一律经此入口拿 repo，终态事件的发布因而是结构保证而非每处记得挂钩：
        新增写终态的方法自动获得发布，不会漏。
        """
        async with self._session_factory() as session:
            repo = TaskRepository(session)
            yield repo
        emit_task_lifecycle_events(repo.lifecycle_events)
        if repo.terminal_events:
            try:
                finished_batches = await self._finished_batch_changes(repo.terminal_events)
            except asyncio.CancelledError:
                emit_task_terminal_events(repo.terminal_events)
                raise
            emit_task_terminal_events(repo.terminal_events, finished_batches)

    async def _finished_batch_changes(self, terminal_events: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        """``batch_done`` changes (by project) for the generation batches these terminal states just completed.

        Sent in the same change batch as the terminal states, so ``batch_done`` arrives after the last member's
        terminal change. A failed read loses only the event: ``GET /batches/{id}`` still reports ``done``.

        这些终态刚完成的生成批次的 ``batch_done`` 变更（按项目）。

        与终态同批发送，``batch_done`` 因此在最后一个成员的终态变更之后到达。读取失败只丢这条事件：
        ``GET /batches/{id}`` 照样报告 ``done``。
        """
        task_ids = [str(event["task_id"]) for event in terminal_events if event.get("task_id")]
        try:
            async with self._session_factory() as session:
                progress = await TaskRepository(session).batch_progress_for_tasks(task_ids)
        except Exception:
            logger.warning("failed to read batch progress, skipping batch_done count=%d", len(task_ids), exc_info=True)
            return {}
        return batch_done_changes(progress)

    async def enqueue_task(
        self,
        *,
        project_name: str,
        task_type: str,
        media_type: str,
        resource_id: str,
        payload: dict[str, Any] | None = None,
        script_file: str | None = None,
        resource_type: str | None = None,
        source: str = "webui",
        dependency_task_id: str | None = None,
        dependency_group: str | None = None,
        dependency_index: int | None = None,
        user_id: str = DEFAULT_USER_ID,
        provider_id: str | None = None,
        batch_id: str | None = None,
        batch_unit_id: str | None = None,
        batch_unit_ids: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        # Every Web, Agent and batch generation entry reaches the queue through this
        # method, so a project whose migration failed is refused here once instead of
        # at each caller. Nothing is created and nothing is billed.
        await self.assert_project_migration_ok(project_name)

        script_file = _normalized_script_file(script_file)

        if task_type == "reference_video":
            payload = reference_video_enqueue_payload(payload, script_file=script_file)

        # caller didn't pass provider_id -> derive it once at enqueue, so claim takes the SQL pool-filter fast path;
        # if derivation fails leave NULL, take the IS NULL fallback, and the worker infers it via _extract_provider after claim.
        # A successful derivation only uses provider_id as a claim/rate-limit advisory; the video model is not frozen at enqueue.
        if provider_id is None:
            derived = await _derive_execution_model_for_enqueue(
                project_name=project_name,
                payload=payload,
                task_type=task_type,
                media_type=media_type,
                resource_id=resource_id,
            )
            if derived is not None:
                execution_model, _video_generation_type = derived
                provider_id = execution_model.provider_id

        request_snapshot = await self._take_request_snapshot(
            project_name=project_name,
            task_type=task_type,
            media_type=media_type,
            resource_id=resource_id,
            resource_type=resource_type,
            script_file=script_file,
            payload=payload,
            provider_id=provider_id,
        )

        requested_facts = _reference_request_facts(task_type, payload)
        text_request_facts = _text_request_facts(task_type, payload)
        render_request_facts = _render_request_facts(task_type, payload)
        voice_sample_request_facts = _voice_sample_request_facts(task_type, payload)

        def _guard_deduped(existing_payload: dict[str, Any], existing_task_id: str) -> None:
            if requested_facts is not None and _reference_request_facts(task_type, existing_payload) != requested_facts:
                raise ActiveTaskRequestConflict(resource_id=resource_id, existing_task_id=existing_task_id)
            if (
                text_request_facts is not None
                and _text_request_facts(task_type, existing_payload) != text_request_facts
            ):
                raise ActiveTaskRequestConflict(resource_id=resource_id, existing_task_id=existing_task_id)
            if (
                render_request_facts is not None
                and _render_request_facts(task_type, existing_payload) != render_request_facts
            ):
                raise ActiveTaskRequestConflict(resource_id=resource_id, existing_task_id=existing_task_id)
            if (
                voice_sample_request_facts is not None
                and _voice_sample_request_facts(task_type, existing_payload) != voice_sample_request_facts
            ):
                raise ActiveTaskRequestConflict(resource_id=resource_id, existing_task_id=existing_task_id)

        if task_type == "image_edit" and resource_type is None:
            resource_type = (payload or {}).get("resource_type")
        asset = asset_task_target(task_type, resource_type, resource_id)

        async def _guard_asset(session, new_task_id: str) -> None:
            assert asset is not None
            await require_asset_idle(
                session,
                project_name,
                asset,
                new_task_id=new_task_id,
                batch_id=batch_id,
                parent_task_id=dependency_task_id if task_type == DERIVATIVE_TASK_TYPE else None,
            )

        async def _enqueue() -> dict[str, Any]:
            async with self._task_repo() as repo:
                return await repo.enqueue(
                    project_name=project_name,
                    task_type=task_type,
                    media_type=media_type,
                    resource_id=resource_id,
                    payload=payload,
                    script_file=script_file,
                    resource_type=resource_type,
                    source=source,
                    dependency_task_id=dependency_task_id,
                    dependency_group=dependency_group,
                    dependency_index=dependency_index,
                    user_id=user_id,
                    provider_id=provider_id,
                    batch_id=batch_id,
                    batch_unit_id=batch_unit_id,
                    batch_unit_ids=batch_unit_ids,
                    new_task_guard=_guard_asset if asset is not None else None,
                    dedupe_guard=_guard_deduped,
                    request_snapshot=request_snapshot,
                )

        if asset is not None:
            async with asset_admission_locks(project_name, asset):
                await asyncio.to_thread(asset.require_host, project_name, self._project_manager)
                result = await _enqueue()
        elif task_type in {"tts", "video", "reference_video"} and script_file:
            async with generation_admission_lock(
                project_name=project_name,
                script_file=script_file,
                resource_id=resource_id,
            ):
                result = await _enqueue()
        else:
            result = await _enqueue()
        # The unique index intentionally protects one active task per resource. A matching
        # video task is reusable only when its durable narration request facts also match;
        # current TTS evidence and other mutable generation intent are re-read by the worker.
        result.pop("_existing_payload", None)
        if not result.get("deduped"):
            logger.info("task queued task_id=%s type=%s", result["task_id"], task_type)
        else:
            logger.debug("task deduplicated task_id=%s", result["task_id"])
        return result

    async def _take_request_snapshot(
        self,
        *,
        project_name: str,
        task_type: str,
        media_type: str,
        resource_id: str,
        resource_type: str | None,
        script_file: str | None,
        payload: dict[str, Any] | None,
        provider_id: str | None,
    ) -> dict[str, Any] | None:
        """The inputs a media generation task is submitted with (``lib.generation.request_snapshot``), stored on the
        task so an attempt refused or cancelled before any provider call keeps them. Best effort: ``None`` for text /
        render tasks and when the project cannot be read; the enqueue goes ahead either way.

        媒体生成任务提交时的输入（``lib.generation.request_snapshot``），存在任务上，在任何供应商调用之前被拒绝或取消的尝试
        也留有它们。尽力而为：文本 / 渲染任务与项目读不了时为 ``None``；入队照常进行。"""
        from lib.generation.request_snapshot import GENERATION_MEDIA_TYPES, build_request_snapshot

        if media_type not in GENERATION_MEDIA_TYPES or task_type.startswith("text_") or is_render_task_type(task_type):
            return None
        project_manager = self._project_manager
        if project_manager is None:
            from lib.project.project_manager import get_project_manager

            project_manager = get_project_manager()
        try:
            return await asyncio.to_thread(
                build_request_snapshot,
                project_manager,
                project_name=project_name,
                task_type=task_type,
                resource_id=resource_id,
                resource_type=resource_type,
                script_file=script_file,
                payload=payload,
                provider_id=provider_id,
            )
        except Exception:
            logger.warning(
                "failed to take the request snapshot, queuing the task without one project=%s type=%s resource=%s",
                project_name,
                task_type,
                resource_id,
                exc_info=True,
            )
            return None

    async def create_generation_batch(
        self,
        *,
        project_name: str,
        operation: str,
        requested: GenerationBatchRequestSnapshot,
        blocked: list[GenerationBatchBlockedItem],
        source: str,
        user_id: str = DEFAULT_USER_ID,
    ) -> str:
        validate_blocked_items(requested, blocked)
        batch_id = uuid.uuid4().hex
        try:
            async with self._task_repo() as repo:
                await repo.create_batch(
                    batch_id=batch_id,
                    project_name=project_name,
                    operation=operation,
                    requested=requested.model_dump(mode="json", exclude={"enqueue_problems"}),
                    blocked=[item.model_dump(mode="json") for item in blocked],
                    source=source,
                    user_id=user_id,
                )
        except BaseException as failure:
            await cleanup_fresh_generation_batch(
                self,
                project_name=project_name,
                batch_id=batch_id,
                user_id=user_id,
                failure=failure,
            )
            raise
        return batch_id

    async def announce_batch_if_done(self, batch_id: str) -> None:
        """Send ``batch_done`` for ``batch_id`` now if it is complete and not announced yet; never raises.

        For the end of a batch submission: members that finished (or failed to enqueue) during the enqueue phase were
        held back by :func:`lib.generation.task_lifecycle_events.batch_submission`.

        若 ``batch_id`` 已完成且尚未通告，现在发送 ``batch_done``；从不抛错。

        用于批次提交的末尾：入队阶段内完成（或入队失败）的成员被
        :func:`lib.generation.task_lifecycle_events.batch_submission` 压住了。
        """
        try:
            async with self._session_factory() as session:
                progress = await TaskRepository(session).batch_progress([batch_id])
        except Exception:
            logger.warning("failed to read batch progress, skipping batch_done batch_id=%s", batch_id, exc_info=True)
            return
        emit_task_terminal_events([], batch_done_changes(progress))

    async def find_generation_batch(self, *, batch_id: str, user_id: str = DEFAULT_USER_ID) -> dict[str, str] | None:
        """Locate a batch by id alone: ``{"project_name", "source"}``, or ``None`` when the user has no such batch.

        只凭 id 定位批次：返回 ``{"project_name", "source"}``；该用户没有这个批次时为 ``None``。"""
        async with self._task_repo() as repo:
            return await repo.find_batch(batch_id=batch_id, user_id=user_id)

    async def preview_generation_batch_cancel(
        self,
        *,
        project_name: str,
        batch_id: str,
        user_id: str = DEFAULT_USER_ID,
    ) -> GenerationBatchCancelResult:
        """What :meth:`cancel_generation_batch` would do now, without cancelling anything.

        Queued members are listed under ``cancelled`` (they would be cancelled), running ones under ``skipped_running``,
        terminal ones under ``skipped_terminal``. A member can change state between the preview and the cancel.

        :meth:`cancel_generation_batch` 此刻会做什么，但不取消任何任务。

        排队中的成员列在 ``cancelled``（将被取消），执行中的列在 ``skipped_running``，终态的列在
        ``skipped_terminal``。预览与真正取消之间成员状态可能变化。
        """
        async with self._task_repo() as repo:
            batch = await repo.get_batch(project_name=project_name, batch_id=batch_id, user_id=user_id)
        if batch is None:
            raise GenerationBatchNotFound(f"batch '{batch_id}' does not belong to project '{project_name}'")
        statuses = {item["task_id"]: item["status"] for item in batch["memberships"]}
        return GenerationBatchCancelResult(
            cancelled=[task_id for task_id, status in statuses.items() if status == "queued"],
            skipped_running=[task_id for task_id, status in statuses.items() if status == "running"],
            skipped_terminal=[task_id for task_id, status in statuses.items() if status not in ("queued", "running")],
        )

    async def save_generation_batch_snapshot(
        self,
        *,
        project_name: str,
        batch_id: str,
        requested: GenerationBatchRequestSnapshot,
        user_id: str,
    ) -> None:
        async with self._task_repo() as repo:
            saved = await repo.save_batch_snapshot(
                project_name=project_name,
                batch_id=batch_id,
                requested=requested.model_dump(mode="json"),
                user_id=user_id,
            )
        if not saved:
            raise GenerationBatchNotFound(f"batch '{batch_id}' does not belong to project '{project_name}'")

    async def get_generation_batch(
        self,
        *,
        project_name: str,
        batch_id: str,
        user_id: str = DEFAULT_USER_ID,
        resolver: ArtifactCurrencyResolver | None = None,
    ) -> GenerationBatchReadModel:
        async with self._task_repo() as repo:
            batch = await repo.get_batch(project_name=project_name, batch_id=batch_id, user_id=user_id)
        if batch is None:
            raise GenerationBatchNotFound(f"batch '{batch_id}' does not belong to project '{project_name}'")
        # The read model decides member artifact freshness by artifact manifest and content digest; disk reads and waiting for the manifest lock are done in a worker thread.
        return await asyncio.to_thread(
            build_generation_batch_read_model, batch, batch["memberships"], batch["queue_depth"], resolver
        )

    async def delete_fresh_generation_batch(
        self,
        *,
        project_name: str,
        batch_id: str,
        user_id: str = DEFAULT_USER_ID,
    ) -> int:
        async with self._task_repo() as repo:
            return await repo.delete_fresh_batch(project_name=project_name, batch_id=batch_id, user_id=user_id)

    async def attach_task_to_generation_batch(
        self,
        *,
        project_name: str,
        batch_id: str,
        task_id: str,
        unit_id: str,
        deduped: bool,
        user_id: str = DEFAULT_USER_ID,
    ) -> None:
        async with self._task_repo() as repo:
            await repo.attach_batch_task(
                project_name=project_name,
                batch_id=batch_id,
                task_id=task_id,
                unit_id=unit_id,
                deduped=deduped,
                user_id=user_id,
            )

    async def cancel_generation_batch(
        self,
        *,
        project_name: str,
        batch_id: str,
        user_id: str = DEFAULT_USER_ID,
    ) -> GenerationBatchCancelResult:
        async with self._task_repo() as repo:
            batch = await repo.get_batch(project_name=project_name, batch_id=batch_id, user_id=user_id)
        if batch is None:
            raise GenerationBatchNotFound(f"batch '{batch_id}' does not belong to project '{project_name}'")

        initial = {item["task_id"]: item["status"] for item in batch["memberships"]}
        not_cancellable: set[str] = set()
        for task_id, status in initial.items():
            if status in TERMINAL_TASK_STATUSES:
                continue
            try:
                await self.cancel_task(task_id)
            except TaskNotCancellableError:
                not_cancellable.add(task_id)

        async with self._task_repo() as repo:
            updated = await repo.get_batch(project_name=project_name, batch_id=batch_id, user_id=user_id)
        assert updated is not None
        current = {item["task_id"]: item["status"] for item in updated["memberships"]}
        cancelled: list[str] = []
        skipped_running: list[str] = []
        skipped_terminal: list[str] = []
        for task_id, previous in initial.items():
            if previous in TERMINAL_TASK_STATUSES:
                skipped_terminal.append(task_id)
            elif current[task_id] == "cancelled":
                cancelled.append(task_id)
            elif task_id in not_cancellable:
                skipped_running.append(task_id)
            else:
                skipped_terminal.append(task_id)
        return GenerationBatchCancelResult(
            cancelled=cancelled,
            skipped_running=skipped_running,
            skipped_terminal=skipped_terminal,
        )

    async def get_active_tasks_for_resources(
        self,
        *,
        project_name: str,
        task_type: str,
        resource_ids: list[str],
        script_file: str | None = None,
        resource_type: str | None = None,
        user_id: str = DEFAULT_USER_ID,
    ) -> list[dict[str, Any]]:
        script_file = _normalized_script_file(script_file)
        async with self._task_repo() as repo:
            return await repo.get_active_tasks_for_resources(
                project_name=project_name,
                task_type=task_type,
                resource_ids=resource_ids,
                script_file=script_file,
                resource_type=resource_type,
                user_id=user_id,
            )

    async def claim_next_task(
        self,
        media_type: str,
        *,
        pool_full_providers: frozenset[str] | None = None,
        owned_task_ids: frozenset[str] = frozenset(),
    ) -> dict[str, Any] | None:
        async with self._task_repo() as repo:
            task = await repo.claim_next(
                media_type, pool_full_providers=pool_full_providers, owned_task_ids=owned_task_ids
            )
        if task:
            logger.debug("task claimed task_id=%s", task["task_id"])
        return task

    async def requeue_running_tasks(self, *, limit: int = 1000) -> int:
        async with self._task_repo() as repo:
            recovered = await repo.requeue_running(limit=limit)
        if recovered > 0:
            logger.warning("recovered %d running tasks", recovered)
        return recovered

    async def list_orphan_tasks_on_start(self) -> list[dict[str, Any]]:
        async with self._task_repo() as repo:
            return await repo.list_orphan_tasks_on_start()

    async def persist_provider_job_id(
        self,
        task_id: str,
        job_id: str,
        *,
        endpoint: str | None = None,
        base_url: str | None = None,
    ) -> None:
        async with self._task_repo() as repo:
            await repo.persist_provider_job_id(task_id, job_id, endpoint=endpoint, base_url=base_url)

    async def persist_execution_checkpoint(self, task_id: str, checkpoint_json: str, provider_id: str) -> None:
        async with self._task_repo() as repo:
            await repo.persist_execution_checkpoint(task_id, checkpoint_json, provider_id)

    async def persist_execution_provider_id(self, task_id: str, provider_id: str) -> None:
        async with self._task_repo() as repo:
            await repo.persist_execution_provider_id(task_id, provider_id)

    async def mark_task_succeeded(
        self, task_id: str, result: dict[str, Any] | None, *, expected_project_name: str | None = None
    ) -> int:
        async with self._task_repo() as repo:
            affected = await repo.mark_succeeded(task_id, result, expected_project_name=expected_project_name)
        if affected > 0:
            logger.info("task succeeded task_id=%s", task_id)
        else:
            logger.info("mark_succeeded 0 rows task_id=%s (the task no longer qualifies for write-back)", task_id)
        return affected

    async def mark_task_failed(self, task_id: str, error_message: str) -> int:
        """Returns rows_affected (0 = the task is no longer running, the write has no effect)."""
        async with self._task_repo() as repo:
            affected = await repo.mark_failed(task_id, error_message)
        if affected > 0:
            logger.warning("task failed task_id=%s", task_id)
        else:
            logger.info("mark_failed 0 rows task_id=%s (task no longer running)", task_id)
        return affected

    async def mark_task_interrupted(self, task_id: str) -> int:
        """Fallback for process-level interruption: mark interrupted tasks cancelled and cascade to queued downstream tasks; return the number of affected rows."""
        async with self._task_repo() as repo:
            return await repo.finalize_interrupted(task_id)

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        """Cancel a queued task and its queued downstream; a running task raises ``TaskNotCancellableError``."""
        async with self._task_repo() as repo:
            result = await repo.cancel_task(task_id)
        if result["cancelled"]:
            logger.info("task cancelled task_id=%s cancelled=%d", task_id, len(result["cancelled"]))
        return result

    async def get_cancel_preview(self, task_id: str) -> dict[str, Any]:
        async with self._task_repo() as repo:
            return await repo.get_cancel_preview(task_id)

    async def cancel_all_queued(self, project_name: str) -> dict[str, Any]:
        """Cancel the queued generation tasks in a project. Local render tasks are not listed in the usage panel and are not cancelled in bulk."""
        async with self._task_repo() as repo:
            result = await repo.cancel_all_queued(project_name, exclude_media_types=(RENDER_MEDIA_TYPE,))
        if result["cancelled_count"] > 0:
            logger.info("batch cancel project=%s cancelled %d in total", project_name, result["cancelled_count"])
        return result

    async def get_cancel_all_preview(self, project_name: str) -> int:
        async with self._task_repo() as repo:
            return await repo.get_cancel_all_preview(project_name, exclude_media_types=(RENDER_MEDIA_TYPE,))

    async def get_task(self, task_id: str) -> dict[str, Any] | None:

        async with self._task_repo() as repo:
            return await repo.get(task_id)

    async def retry_artifact_download(self, task_id: str) -> dict[str, Any]:
        async with self._task_repo() as repo:
            task = await repo.retry_artifact_download(task_id)
        # The task is running again: announce it like a dispatch. / 任务重新进入执行：与派发一样通告。
        emit_task_lifecycle_events([task])
        return task

    async def get_active_snapshot(self, *, project_name: str | None = None) -> tuple[list[dict[str, Any]], bool]:
        async with self._task_repo() as repo:
            return await repo.get_active_snapshot(project_name=project_name)

    async def get_tasks_by_id(
        self, task_ids: list[str], *, project_name: str | None = None
    ) -> dict[str, dict[str, Any]]:
        async with self._task_repo() as repo:
            return await repo.get_many(task_ids, project_name=project_name)

    async def list_tasks(
        self,
        *,
        project_name: str | None = None,
        status: str | None = None,
        task_type: str | None = None,
        resource_id: str | None = None,
        source: str | None = None,
        batch_id: str | None = None,
        updated_since: datetime | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:

        async with self._task_repo() as repo:
            return await repo.list_tasks(
                project_name=project_name,
                status=status,
                task_type=task_type,
                resource_id=resource_id,
                source=source,
                batch_id=batch_id,
                updated_since=updated_since,
                page=page,
                page_size=page_size,
            )

    async def get_task_stats(self, project_name: str | None = None) -> dict[str, int]:

        async with self._task_repo() as repo:
            return await repo.get_stats(project_name=project_name)

    async def acquire_or_renew_worker_lease(
        self,
        *,
        name: str,
        owner_id: str,
        ttl_seconds: float,
    ) -> bool:

        async with self._task_repo() as repo:
            return await repo.acquire_or_renew_lease(
                name=name,
                owner_id=owner_id,
                ttl=ttl_seconds,
            )

    async def release_worker_lease(self, *, name: str, owner_id: str) -> None:

        async with self._task_repo() as repo:
            await repo.release_lease(name=name, owner_id=owner_id)

    async def is_worker_online(self, *, name: str = "default") -> bool:

        async with self._task_repo() as repo:
            return await repo.is_worker_online(name=name)

    async def get_worker_lease(self, *, name: str = "default") -> dict[str, Any] | None:

        async with self._task_repo() as repo:
            return await repo.get_worker_lease(name=name)


def get_generation_queue() -> GenerationQueue:
    global _QUEUE_INSTANCE
    if _QUEUE_INSTANCE is not None:
        return _QUEUE_INSTANCE

    with _QUEUE_LOCK:
        if _QUEUE_INSTANCE is None:
            _QUEUE_INSTANCE = GenerationQueue()
        return _QUEUE_INSTANCE


def read_queue_poll_interval() -> float:
    return max(0.1, float(TASK_POLL_INTERVAL_SEC))


# Provider task ids after submission on the call channel are persisted via this queue. The singleton is fetched by name, so patching this module's get_generation_queue still works.
install_provider_job_id_store(lambda: get_generation_queue())
