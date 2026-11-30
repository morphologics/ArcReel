"""Grid submission: planning and landing one "generate multi-grid storyboard" request, shared by the Web route and the
Agent tool.

One request takes two steps:

- :func:`plan_grid_submission` passes the gates, picks targets, groups and chunks by segment, and gives an action
  for each grid: generate new, reuse the in-flight record, skip because the grid composite is not split yet, nothing
  to generate, or blocked. Planning writes no grid record and enqueues nothing; the ``list_only`` preview renders
  exactly this plan, so the preview and the actual submission come from the same source.
- :func:`commit_grid_submission` only accepts an unblocked plan: it cleans up superseded old records, creates
  records, and produces the task payload for each grid. Enqueueing and waiting, and projecting the outcome into an
  HTTP response or a tool result, are left to each entry point.

Submission only produces the grid composite; grid split is a separate action the user confirms after reviewing the
grid composite (see :mod:`server.services.grid.grid_split`).

Admission is for the whole batch: if any shot is blocked (named but missing, artifact status unreadable, partial
overlap with an in-flight grid, reference gap, prompt pending generation), the whole request creates no task, and
otherwise healthy shots carry ``generation_batch_admission_withheld``.

Grid submissions for the same project run serially from planning to enqueueing inside
:func:`grid_submission_section`, so the grid records and queue tasks the planning sees are always consistent: there
is never another request that has written a record but not yet enqueued.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from lib.artifacts.artifact_activation import ArtifactCurrencyResolver, active_artifact_currency_resolver
from lib.artifacts.artifact_manifest import ArtifactKey, ArtifactStatus
from lib.backends.image_errors import ImageCapabilityError
from lib.generation.batch_admission import batch_admission_withheld_problem
from lib.generation.generation_queue import GenerationQueue
from lib.generation.generation_result import (
    GenerationAction,
    GenerationCandidate,
    GenerationProblem,
    GenerationProblemCode,
    GenerationSelectionMode,
    GenerationTargetState,
    artifact_state_problem,
    observe_artifact_status,
    select_generation_targets,
)
from lib.infra.api_errors import BadRequestError
from lib.prompts.prompt_style import normalize_style_value
from lib.references.reference_admission import admit_storyboard_items
from lib.references.reference_catalog import build_reference_catalog
from lib.script.grid.grid_access import ensure_grid_writable
from lib.script.grid.grid_manager import GridManager
from lib.script.grid.grid_resolution import resolve_large_grid_allowed
from lib.script.grid.layout import GridLayout, plan_grid_chunks, video_aspect_ratio_of
from lib.script.grid.models import GridGeneration, build_grid_task_payload
from lib.script.grid.prompt_builder import build_grid_prompt, pending_grid_prompt_ids
from lib.script.script_models import get_generated_assets, resolve_content_mode
from lib.script.script_skeleton import SkeletonRouteMismatchError, ensure_route_skeleton
from lib.script.storyboard_sequence import get_storyboard_items, group_scenes_by_segment_break
from server.services.admission.image_references import check_grid_image_limit, limit_problem, reference_image_limit
from server.services.admission.reference_admission import reference_admission_problems

GRID_IN_FLIGHT_STATUSES = ("pending", "generating")

ActiveGridTaskProbe = Callable[[list[str]], Awaitable[Collection[str]]]
"""给定宫格 ID，返回队列里仍有活动任务（queued / running）的那些。"""


def queue_active_grid_tasks(
    queue: GenerationQueue, *, project_name: str, script_file: str, user_id: str
) -> ActiveGridTaskProbe:
    """Probe grid tasks in ``queue`` by the enqueue dedup key; uses the same project / script_file / user as grid
    enqueueing.
    """

    async def probe(grid_ids: list[str]) -> list[str]:
        tasks = await queue.get_active_tasks_for_resources(
            project_name=project_name,
            task_type="grid",
            resource_ids=grid_ids,
            script_file=script_file,
            user_id=user_id,
        )
        return [str(task["resource_id"]) for task in tasks]

    return probe


async def grid_is_in_flight(
    grid: GridGeneration,
    *,
    queue: GenerationQueue,
    project_name: str,
    user_id: str,
) -> bool:
    """Whether ``grid`` is still represented by an active queue task.

    The record status alone is not enough: a cancelled/restarted task can leave the
    record at ``pending`` or ``generating`` after the queue row is already terminal.
    """

    if grid.status not in GRID_IN_FLIGHT_STATUSES:
        return False
    active_ids = await queue_active_grid_tasks(
        queue,
        project_name=project_name,
        script_file=grid.script_file,
        user_id=user_id,
    )([grid.id])
    return grid.id in active_ids


class GridSubmissionSection:
    """Critical section for grid submissions of one project: from reading records and planning to writing records and
    enqueueing, only one request is inside at a time.

    Grid records are written in the project directory and tasks in the queue, and the two cannot land together
    atomically; with both the record writes and the enqueueing inside the critical section, planning inside it can
    confirm that a record "stuck at pending / generating without an active task" is no longer being handled by
    anyone. :meth:`end` can be called as soon as enqueueing completes; waiting for the task to finish does not
    occupy the critical section. The server runs as a single process, so an in-process lock is enough to serialize.
    """

    def __init__(self, lock: asyncio.Lock) -> None:
        self._lock = lock
        self._held = False

    @property
    def held(self) -> bool:
        return self._held

    async def __aenter__(self) -> GridSubmissionSection:
        await self._lock.acquire()
        self._held = True
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.end()

    def end(self) -> None:
        """Leave the critical section early; repeated calls have no side effects."""

        if self._held:
            self._held = False
            self._lock.release()


# An asyncio.Lock can only be contended within one event loop, so the lock table is split by event loop
_SECTION_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


def grid_submission_section(project_name: str) -> GridSubmissionSection:
    """Grid submissions of the same project share one critical section; must be called inside the event loop."""

    locks = _SECTION_LOCKS.setdefault(asyncio.get_running_loop(), {})
    return GridSubmissionSection(locks.setdefault(project_name, asyncio.Lock()))


def ensure_grid_submittable(project: dict[str, Any], script: dict[str, Any]) -> None:
    """Gate for the grid image entry point: the project allows rewriting grids, and the script skeleton belongs to the
    project's generation mode.

    Raises:
        BadRequestError: ad project or grid not enabled (see :func:`ensure_grid_writable`); script skeleton does not
                         match the generation mode (``grid_script_route_mismatch``: the array the generation mode
                         needs is not in the script, so no grid can be produced).


    Raises:
    """

    ensure_grid_writable(project)
    try:
        ensure_route_skeleton(script, resolve_content_mode(script, project), project.get("generation_mode"))
    except SkeletonRouteMismatchError as exc:
        raise BadRequestError("grid_script_route_mismatch") from exc


class GridChunkAction(StrEnum):
    """The action planned for one grid."""

    GENERATE = "generate"
    """新建记录并入队。"""
    IN_FLIGHT = "in_flight"
    """同一组分镜的宫格正在生成：沿用该记录，入队按资源去重落到在途任务上，不重复计费。"""
    UNSPLIT = "unsplit"
    """缺失即生成时，同一组分镜的联合图已就绪而未切分：等用户审阅后切分落格，不重生成。"""
    SKIPPED = "skipped"
    """本次无需生成：点名未覆盖这张宫格，或它的分镜图都还可用。"""
    BLOCKED = "blocked"
    """这张宫格有自己的受阻分镜。"""


@dataclass(frozen=True, slots=True)
class GridChunkPlan:
    """One grid: all the shots it covers, and the shots this request reports results for (``report_ids``)."""

    group_index: int
    scenes: tuple[dict[str, Any], ...]
    scene_ids: tuple[str, ...]
    report_ids: tuple[str, ...]
    layout: GridLayout
    action: GridChunkAction
    grid: GridGeneration | None
    """同一组分镜的最新宫格记录；``IN_FLIGHT`` / ``UNSPLIT`` 时即被沿用或等待切分的那条。"""

    reference_count: int | None = None
    max_reference_images: int | None = None

    @property
    def submits(self) -> bool:
        return self.action in (GridChunkAction.GENERATE, GridChunkAction.IN_FLIGHT)


@dataclass(frozen=True, slots=True)
class BlockedScene:
    """A shot for which no task was created, with its machine-readable verdict."""

    scene_id: str
    problem: GenerationProblem
    artifact_key: ArtifactKey | None = None
    artifact_path: str | None = None
    artifact_status: ArtifactStatus | None = None


@dataclass(frozen=True, slots=True)
class GridSubmissionPlan:
    project: Mapping[str, Any]
    script_file: str
    episode: int
    id_field: str
    selection: GenerationSelectionMode
    chunks: tuple[GridChunkPlan, ...]
    skipped: tuple[GenerationTargetState, ...]
    """缺失即生成下，所在分组要重画、但自身分镜图仍可用而不在本次目标里的分镜。"""
    blocked: tuple[BlockedScene, ...]
    """带自身原因受阻的分镜；非空即整批不建任务。"""
    withheld: tuple[BlockedScene, ...]
    """本身健康、因同批受阻而未创建任务的分镜。"""
    admission_items: tuple[dict[str, Any], ...]
    """经过引用与提示词准入判定的全部分镜（待新生成的各张宫格覆盖的分镜）。"""
    storyboard_paths: Mapping[str, str]
    """剧本里各分镜已登记的分镜图路径；报告失败时据此带上旧图。"""
    abandoned_grid_ids: frozenset[str]
    """停在 pending / generating 却已没有活动任务的宫格记录；提交时按已结束的记录清理。"""
    section: GridSubmissionSection
    """规划所在的临界区；落地时它必须仍未结束，否则 ``abandoned_grid_ids`` 已不可信。"""

    @property
    def refused(self) -> bool:
        return any(item.problem.code != "image_reference_images_exceeded" for item in self.blocked)

    @property
    def submitting(self) -> tuple[GridChunkPlan, ...]:
        return tuple(chunk for chunk in self.chunks if chunk.submits)

    @property
    def unsplit(self) -> tuple[GridChunkPlan, ...]:
        return tuple(chunk for chunk in self.chunks if chunk.action is GridChunkAction.UNSPLIT)


@dataclass(frozen=True, slots=True)
class GridSubmissionTask:
    """A grid waiting to be enqueued; when ``reused`` is True the record is already in flight and enqueueing dedups to
    the existing task.
    """

    grid: GridGeneration
    report_ids: tuple[str, ...]
    payload: dict[str, Any]
    reused: bool


async def plan_grid_submission(
    *,
    project: dict[str, Any],
    project_path: Path,
    script: dict[str, Any],
    script_file: str,
    episode: int,
    scene_ids: Sequence[str] | None,
    section: GridSubmissionSection,
    active_grid_tasks: ActiveGridTaskProbe,
    large_grid_gate: Callable[[dict[str, Any]], Awaitable[bool]] = resolve_large_grid_allowed,
) -> GridSubmissionPlan:
    """Plan a grid submission; ``scene_ids`` of ``None`` means generate what is missing.

    - Named: regenerate the grids containing these shots; IDs not in the script are blocked.
    - Generate missing: only generate for groups that still lack storyboard images; shots in the group that are
      already usable are recorded as skipped; grids whose grid composite is ready but not split are skipped and wait
      for grid split; stale but usable old storyboard images are reused as usual.
    - When covering the same set of shots as an in-flight grid, reuse the in-flight record; when only partially
      overlapping, block, since the two grids would later fight over the same cells. In flight means the record is
      stuck at pending / generating and ``active_grid_tasks`` reports it still has an active task. When a task is
      cancelled, lost on restart or failed to enqueue, the executor never ran and the record stays in its original
      state; such records are not in flight and are cleaned up as finished records on submission.

    Must be called inside ``section``, landing and enqueueing in the same critical section.

    Raises:
        BadRequestError: see :func:`ensure_grid_submittable`.
        ValueError: ``section`` is not held.




    Raises:
    """

    if not section.held:
        raise ValueError("grid submission must be planned inside its submission section")
    ensure_grid_submittable(project, script)
    # 4×4 / 5×5 are only allowed when the image resolution tier is 4K; the decision comes from the same source as cost
    # estimation and the frontend preview
    allow_large_grid = await large_grid_gate(project)
    image_limit = await reference_image_limit(project_path.name, project, project_path)

    def episode_records() -> list[GridGeneration]:
        # Planning writes no files: when the grid directory does not exist yet there are no records, so do not create
        # the directory via GridManager
        if not (project_path / "grids").is_dir():
            return []
        return [
            g for g in GridManager(project_path).list_all() if g.script_file == script_file and g.episode == episode
        ]

    records = await asyncio.to_thread(episode_records)
    marked_ids = [g.id for g in records if g.status in GRID_IN_FLIGHT_STATUSES]
    active: set[str] = set()
    if marked_ids:
        active = set(await active_grid_tasks(marked_ids))
        # The executor writes the record to a final state before the task leaves the active set: re-read after
        # probing, so a grid that finished just before the probe shows up in its final state and is not taken as an
        # orphan
        records = await asyncio.to_thread(episode_records)
    marked = [g for g in records if g.status in GRID_IN_FLIGHT_STATUSES]
    in_flight = [g for g in marked if g.id in active]
    abandoned = frozenset(g.id for g in marked) - {g.id for g in in_flight}

    # Planning is read-only: artifact freshness checks read manifests, compute digests and list directories, so the
    # whole thing goes into a thread
    def _plan() -> GridSubmissionPlan:
        return _Planner(
            project=project,
            project_path=project_path,
            script=script,
            script_file=script_file,
            episode=episode,
            image_limit=image_limit,
            allow_large_grid=allow_large_grid,
            records=records,
            in_flight=in_flight,
            abandoned=abandoned,
            section=section,
        ).plan(scene_ids)

    return await asyncio.to_thread(_plan)


def commit_grid_submission(plan: GridSubmissionPlan, project_path: Path) -> tuple[GridSubmissionTask, ...]:
    """Land an unblocked plan: per grid, clean up superseded old records and create records; return the tasks to
    enqueue.

    Cleanup is limited to this group and only deletes old records that intersect the grid being redrawn: in an
    over-limit group, the old record of a grid that needs no redraw must stay; an old record spanning the redrawn
    grid and other chunks (e.g. switching to smaller grids after the 4K tier is turned off) no longer fits the
    current chunking and is deleted too. The returned tasks must be enqueued before the critical section in which
    the plan was made ends.

    Raises:
        ValueError: the plan is blocked as a whole, or the critical section of the plan has ended.



    Raises:
    """

    if plan.refused:
        raise ValueError("a refused grid submission plan cannot be committed")
    if not plan.section.held:
        raise ValueError("a grid submission plan must be committed inside the section it was planned in")
    project = plan.project
    aspect_ratio = video_aspect_ratio_of(dict(project))
    style = normalize_style_value(project.get("style"))
    style_description = normalize_style_value(project.get("style_description"))
    group_scene_ids: dict[int, set[str]] = {}
    for planned in plan.chunks:
        group_scene_ids.setdefault(planned.group_index, set()).update(planned.scene_ids)
    gm = GridManager(project_path)
    tasks: list[GridSubmissionTask] = []
    for chunk in plan.submitting:
        layout = chunk.layout
        prompt = build_grid_prompt(
            scenes=list(chunk.scenes),
            id_field=plan.id_field,
            rows=layout.rows,
            cols=layout.cols,
            style=style,
            style_description=style_description,
            aspect_ratio=aspect_ratio,
            grid_aspect_ratio=layout.grid_aspect_ratio,
        )
        if chunk.action is GridChunkAction.IN_FLIGHT and chunk.grid is not None:
            grid = chunk.grid
            reused = True
        else:
            gm.cleanup_superseded(
                plan.script_file,
                plan.episode,
                group_scene_ids[chunk.group_index],
                regenerated=set(chunk.scene_ids),
                abandoned=plan.abandoned_grid_ids,
            )
            # provider/model are filled in by execute_grid_task after the image lane is resolved
            grid = GridGeneration.create(
                episode=plan.episode,
                script_file=plan.script_file,
                scene_ids=list(chunk.scene_ids),
                rows=layout.rows,
                cols=layout.cols,
                grid_size=layout.grid_size,
                provider="",
                model="",
                video_aspect_ratio=aspect_ratio,
                prompt=prompt,
            )
            gm.save(grid)
            reused = False
        tasks.append(
            GridSubmissionTask(
                grid=grid,
                report_ids=chunk.report_ids,
                payload=build_grid_task_payload(
                    prompt=prompt,
                    script_file=plan.script_file,
                    scene_ids=list(chunk.scene_ids),
                    grid_size=layout.grid_size,
                    rows=layout.rows,
                    cols=layout.cols,
                    grid_aspect_ratio=layout.grid_aspect_ratio,
                    video_aspect_ratio=aspect_ratio,
                ),
                reused=reused,
            )
        )
    return tuple(tasks)


def grid_artifact_key(episode: int, grid_id: str) -> ArtifactKey:
    return ArtifactKey.episode_grid(episode, grid_id)


def grid_artifact_path(grid_id: str) -> str:
    return f"grids/{grid_id}.png"


class _Planner:
    def __init__(
        self,
        *,
        project: dict[str, Any],
        project_path: Path,
        script: dict[str, Any],
        script_file: str,
        episode: int,
        image_limit: tuple[int | None, str],
        allow_large_grid: bool,
        records: list[GridGeneration],
        in_flight: list[GridGeneration],
        abandoned: frozenset[str],
        section: GridSubmissionSection,
    ) -> None:
        self._project_path = project_path
        self._script = script
        self._image_limit = image_limit
        self._project = project
        self._script_file = script_file
        self._episode = episode
        self._allow_large_grid = allow_large_grid
        items, id_field, _, _, _ = get_storyboard_items(script)
        self._items: list[dict[str, Any]] = items
        self._id_field: str = id_field
        self._aspect_ratio = video_aspect_ratio_of(project)
        self._storyboard_paths: dict[str, str] = {
            str(item.get(id_field)): path
            for item in items
            if item.get(id_field) and (path := get_generated_assets(item).get("storyboard_image"))
        }
        self._resolver: ArtifactCurrencyResolver = active_artifact_currency_resolver(project_path, project)
        self._catalog = build_reference_catalog(project)
        self._in_flight = in_flight
        self._abandoned = abandoned
        self._section = section
        # list_all is sorted by created_at ascending and later writes override earlier ones: only the newest record is
        # kept for the same set of shots
        self._latest = {tuple(g.scene_ids): g for g in records}
        self._chunks: list[GridChunkPlan] = []
        self._skipped: list[GenerationTargetState] = []
        self._blocked: list[BlockedScene] = []
        self._admission_items: list[dict[str, Any]] = []

    def _id(self, item: Mapping[str, Any]) -> str:
        return str(item.get(self._id_field))

    def plan(self, scene_ids: Sequence[str] | None) -> GridSubmissionPlan:
        groups = group_scenes_by_segment_break(self._items, self._id_field)
        if scene_ids is not None:
            selection = GenerationSelectionMode.EXPLICIT
            self._plan_explicit(groups, scene_ids)
        else:
            selection = GenerationSelectionMode.MISSING_ONLY
            self._plan_missing_only(groups)
        withheld: list[BlockedScene] = []
        holding = [b.scene_id for b in self._blocked if b.problem.code != "image_reference_images_exceeded"]
        if holding:
            problem = batch_admission_withheld_problem(list(dict.fromkeys(holding)))
            withheld = [
                self._blocked_scene(scene_id, problem)
                for chunk in self._chunks
                if chunk.action is GridChunkAction.GENERATE
                for scene_id in chunk.report_ids
            ]
        return GridSubmissionPlan(
            project=self._project,
            script_file=self._script_file,
            episode=self._episode,
            id_field=self._id_field,
            selection=selection,
            chunks=tuple(self._chunks),
            skipped=tuple(self._skipped),
            blocked=tuple(self._blocked),
            withheld=tuple(withheld),
            admission_items=tuple(self._admission_items),
            storyboard_paths=self._storyboard_paths,
            abandoned_grid_ids=self._abandoned,
            section=self._section,
        )

    def _plan_explicit(self, groups: list[list[dict[str, Any]]], scene_ids: Sequence[str]) -> None:
        wanted = set(scene_ids)
        known = {self._id(item) for item in self._items}
        for scene_id in dict.fromkeys(scene_ids):
            if scene_id not in known:
                self._blocked.append(
                    BlockedScene(
                        scene_id,
                        GenerationProblem(
                            code=GenerationProblemCode.UNIT_NOT_FOUND,
                            detail=f"Shot {scene_id} is not in the current script",
                            action=GenerationAction.FIX_INPUT,
                        ),
                    )
                )
        for index, group in enumerate(groups):
            if not any(self._id(item) in wanted for item in group):
                continue
            for chunk, layout in self._chunks_of(group):
                report_ids = tuple(self._id(item) for item in chunk if self._id(item) in wanted)
                self._add_chunk(index, chunk, layout, report_ids, missing_only=False)

    def _plan_missing_only(self, groups: list[list[dict[str, Any]]]) -> None:
        for index, group in enumerate(groups):
            # A group's gap is judged by its member storyboard images: when all storyboard images of the group are
            # still usable (including stale), no new grid is needed
            selection = select_generation_targets(
                candidates=[
                    GenerationCandidate(
                        unit_id=self._id(item),
                        artifact_key=ArtifactKey.episode_storyboard(self._episode, self._id(item)),
                        artifact_path=get_generated_assets(item).get("storyboard_image"),
                    )
                    for item in group
                    if item.get(self._id_field)
                ],
                requested_ids=None,
                resolver=self._resolver,
            )
            self._skipped.extend(selection.skipped)
            target_ids = frozenset(selection.target_ids)
            if selection.unavailable:
                unavailable_ids = sorted(state.unit_id for state in selection.unavailable)
                for state in selection.unavailable:
                    self._blocked.append(self._blocked_state(state, artifact_state_problem(state)))
                # The whole grid group shares one grid composite: if any cell in the group has an unreadable status
                # the image cannot be generated safely, and shots in the group still lacking storyboard images are
                # blocked too; give a verdict per shot.
                for state in selection.targets:
                    if state.unit_id in unavailable_ids:
                        continue
                    self._blocked.append(
                        self._blocked_state(
                            state,
                            GenerationProblem(
                                code=GenerationProblemCode.ARTIFACT_STATE_UNAVAILABLE,
                                detail=f"Artifact state of grouped shots {unavailable_ids} is unreadable; no grid",
                                action=GenerationAction.REPAIR_ARTIFACT_STATE,
                            ),
                        )
                    )
                for chunk, layout in self._chunks_of(group):
                    report_ids = tuple(self._id(item) for item in chunk if self._id(item) in target_ids)
                    action = GridChunkAction.BLOCKED if report_ids else GridChunkAction.SKIPPED
                    self._append(index, chunk, layout, report_ids, action)
                continue
            for chunk, layout in self._chunks_of(group):
                report_ids = tuple(self._id(item) for item in chunk if self._id(item) in target_ids)
                self._add_chunk(index, chunk, layout, report_ids, missing_only=True)

    def _chunks_of(self, group: list[dict[str, Any]]) -> list[tuple[list[dict[str, Any]], GridLayout]]:
        return plan_grid_chunks(group, self._aspect_ratio, allow_large_grid=self._allow_large_grid)

    def _append(
        self,
        index: int,
        chunk: list[dict[str, Any]],
        layout: GridLayout,
        report_ids: tuple[str, ...],
        action: GridChunkAction,
        grid: GridGeneration | None = None,
        *,
        reference_count: int | None = None,
    ) -> None:
        scene_ids = tuple(self._id(item) for item in chunk)
        self._chunks.append(
            GridChunkPlan(
                group_index=index,
                scenes=tuple(chunk),
                scene_ids=scene_ids,
                report_ids=report_ids,
                layout=layout,
                action=action,
                reference_count=reference_count,
                max_reference_images=self._image_limit[0],
                grid=grid if grid is not None else self._latest.get(scene_ids),
            )
        )

    def _add_chunk(
        self,
        index: int,
        chunk: list[dict[str, Any]],
        layout: GridLayout,
        report_ids: tuple[str, ...],
        *,
        missing_only: bool,
    ) -> None:
        if not report_ids:
            self._append(index, chunk, layout, report_ids, GridChunkAction.SKIPPED)
            return
        scene_ids = tuple(self._id(item) for item in chunk)
        members = set(scene_ids)
        for record in self._in_flight:
            if tuple(record.scene_ids) == scene_ids:
                self._append(index, chunk, layout, report_ids, GridChunkAction.IN_FLIGHT, record)
                return
        conflicting = [record for record in self._in_flight if members & set(record.scene_ids)]
        if conflicting:
            grid_ids = [record.id for record in conflicting]
            problem = GenerationProblem(
                code=GenerationProblemCode.ACTIVE_TASK_CONFLICT,
                detail=f"Grid {grid_ids} is generating and overlaps shots in this grid; submit after it finishes",
                action=GenerationAction.WAIT_FOR_TASK,
                params={"grid_ids": grid_ids},
            )
            self._block_chunk(index, chunk, layout, report_ids, problem)
            return
        latest = self._latest.get(scene_ids)
        if (
            missing_only
            and latest is not None
            and latest.status == "completed"
            and latest.split_at is None
            and self._composite_splittable(latest)
        ):
            self._append(index, chunk, layout, report_ids, GridChunkAction.UNSPLIT, latest)
            return
        self._admission_items.extend(chunk)
        # One grid composite covers the whole chunk: if any shot has a reference gap, this image cannot be produced
        admission = admit_storyboard_items(self._catalog, chunk)
        if not admission.admitted:
            for scene_id in report_ids:
                problems = reference_admission_problems(admission, unit_id=scene_id)
                self._blocked.append(self._blocked_scene(scene_id, problems[0]))
            self._append(index, chunk, layout, report_ids, GridChunkAction.BLOCKED)
            return
        # The grid composite's prompt is assembled from each cell's image_prompt; if any cell is pending generation,
        # the whole image cannot be produced
        pending_ids = pending_grid_prompt_ids(chunk, self._id_field)
        if pending_ids:
            problem = GenerationProblem(
                code=GenerationProblemCode.UNIT_REQUEST_INVALID,
                detail=f"image_prompt of grouped shots {pending_ids} is not filled in; the grid cannot be generated",
                action=GenerationAction.FIX_INPUT,
                params={"pending_ids": pending_ids},
            )
            self._block_chunk(index, chunk, layout, report_ids, problem)
            return
        try:
            count = check_grid_image_limit(
                self._project,
                self._script,
                self._project_path,
                [str(item[self._id_field]) for item in chunk],
                self._image_limit,
            )
        except ImageCapabilityError as exc:
            self._block_chunk(index, chunk, layout, report_ids, limit_problem(exc))
            return
        self._append(index, chunk, layout, report_ids, GridChunkAction.GENERATE, reference_count=count)

    def _composite_splittable(self, grid: GridGeneration) -> bool:
        """Whether the grid composite can be split; same convention as splitting: registered in the artifact manifest
        and usable; an image on disk does not count.
        """

        if not grid.grid_image_path:
            return False
        key = grid_artifact_key(self._episode, grid.id)
        return self._resolver.compare(key, artifact_path=grid.grid_image_path).usable

    def _block_chunk(
        self,
        index: int,
        chunk: list[dict[str, Any]],
        layout: GridLayout,
        report_ids: tuple[str, ...],
        problem: GenerationProblem,
    ) -> None:
        for scene_id in report_ids:
            self._blocked.append(self._blocked_scene(scene_id, problem))
        self._append(index, chunk, layout, report_ids, GridChunkAction.BLOCKED)

    def _blocked_scene(self, scene_id: str, problem: GenerationProblem) -> BlockedScene:
        """Carry the old image path and status registered for this shot: downstream uses it to tell "the old image is
        still there" from "there never was one".
        """

        key = ArtifactKey.episode_storyboard(self._episode, scene_id)
        path = self._storyboard_paths.get(scene_id)
        status, _blocker = observe_artifact_status(resolver=self._resolver, key=key, artifact_path=path)
        return BlockedScene(scene_id, problem, key, path, status)

    def _blocked_state(self, state: GenerationTargetState, problem: GenerationProblem) -> BlockedScene:
        return BlockedScene(state.unit_id, problem, state.artifact_key, state.artifact_path, state.status)


__all__ = [
    "GRID_IN_FLIGHT_STATUSES",
    "ActiveGridTaskProbe",
    "BlockedScene",
    "GridChunkAction",
    "GridChunkPlan",
    "GridSubmissionPlan",
    "GridSubmissionSection",
    "GridSubmissionTask",
    "commit_grid_submission",
    "ensure_grid_submittable",
    "grid_artifact_key",
    "grid_artifact_path",
    "grid_is_in_flight",
    "grid_submission_section",
    "plan_grid_submission",
    "queue_active_grid_tasks",
]
