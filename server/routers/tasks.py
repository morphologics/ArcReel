"""
Task queue and SSE routes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel

from lib.db.repositories.task_repo import TaskNotCancellableError
from lib.edit_timeline.errors import edit_timeline_message
from lib.generation.generation_queue import get_generation_queue
from lib.generation.generation_result import decode_generation_problem
from lib.generation.generation_worker import WorkerStoppingError
from lib.generation.task_failure import parse_failure, render_failure
from lib.i18n import render_message
from lib.i18n.display_names import DisplayNames
from lib.infra.api_errors import BadRequestError, ConflictError, NotFoundError, ServiceUnavailableError
from lib.project.project_manager import get_project_manager
from server.i18n import DisplayNamesCatalog, Translator
from server.routers.usage import utc_query_instant
from server.services.project.episode_item_refs import with_episode_item_refs

router = APIRouter()

TASK_LOOKUP_LIMIT = 200


class TaskLookupRequest(BaseModel):
    task_ids: list[str]
    project_name: str | None = None

_UPDATED_SINCE_DESCRIPTION = (
    "Incremental sync: only tasks changed at or after this moment (ISO 8601, UTC if no time zone; inclusive, dedupe "
    "by task_id). Pass the previous answer's server_time"
)


def get_task_queue():
    return get_generation_queue()


def _render_warnings(warnings: Any, translate: Callable[..., str], names: DisplayNames) -> list[str]:
    """Render the ``{key, params}`` entries of ``result.warnings`` as text in the current language.

    Malformed entries are skipped rather than raising: warnings are purely informational, and a malformed entry
    should not make the whole task list 500. Unknown keys fall back to the key itself via ``lib.i18n``, also without
    raising.
    """
    if not isinstance(warnings, list):
        return []
    texts: list[str] = []
    for warning in cast(list[Any], warnings):
        if not isinstance(warning, dict):
            continue
        entry = cast(dict[str, Any], warning)
        key = entry.get("key")
        if not isinstance(key, str):
            continue
        params = entry.get("params")
        try:
            text = (
                render_message(key, cast(dict[str, Any], params), translate, names)
                if isinstance(params, dict)
                else translate(key)
            )
        except TypeError:
            # params containing reserved words (such as "locale") is malformed but valid JSON, and the translation
            # call itself fails; skip that entry rather than making the whole task list 500, consistent with the
            # tolerance of this function's other branches.
            continue
        texts.append(text)
    return texts


def _localize_task(task: dict[str, Any], translate: Callable[..., str], names: DisplayNames) -> dict[str, Any]:
    """Return ``task`` with its stored failure reason and warnings rendered for the request locale.

    Known structured codes become localized text while their machine ``error_code`` and
    ``error_params`` remain available to API consumers, and the stored server text moves to
    ``error_detail``; raw exception text and legacy rows pass through unchanged without
    ``error_detail`` (see ``lib.generation.task_failure.render_failure``). Generation
    warnings stored as ``result.warnings`` (``{key, params}`` entries written by the
    reference-video pipeline) are rendered in place into a list of strings, mirroring
    how ``error_message`` is rendered. Provider and model IDs render as display names from
    ``names`` in the localized text only; ``error_params`` and ``error_detail`` keep them.
    Internal execution checkpoints are stripped at this API serialization boundary. The input dict is never mutated — a rendered copy
    is returned when necessary — so dicts owned by the queue layer stay locale-neutral
    and cannot be polluted across requests.
    """
    localized = (
        {key: value for key, value in task.items() if key != "execution_checkpoint_json"}
        if "execution_checkpoint_json" in task
        else task
    )
    message = localized.get("error_message")
    if message:
        failure = parse_failure(message)
        problem = decode_generation_problem(message)
        if problem is not None:
            params = dict(problem.params)
            issues = params.get("issues")
            if isinstance(issues, list):
                params["units"] = "、".join(
                    dict.fromkeys(
                        str(issue["unit_id"]) for issue in issues if isinstance(issue, dict) and issue.get("unit_id")
                    )
                )
            key = problem.code
            message = edit_timeline_message(problem.code, params)
            if message is not None:
                key, params = message
            translated = render_message(key, params, translate, names)
            localized = {**localized, "error_code": problem.code, "error_params": problem.params}
            if translated != key:
                localized = {**localized, "error_message": translated, "error_detail": problem.detail}
            else:
                localized = {**localized, "error_message": problem.detail}
        elif failure is None:
            localized = {**localized, "error_message": render_failure(message, translate, names)}
        else:
            code, params = failure
            localized = {
                **localized,
                "error_code": code,
                "error_params": params,
                "error_message": render_failure(message, translate, names),
                "error_detail": message,
            }
    result = localized.get("result")
    if isinstance(result, dict):
        result_dict = cast(dict[str, Any], result)
        if result_dict.get("warnings"):
            rendered = _render_warnings(result_dict["warnings"], translate, names)
            localized = {**localized, "result": {**result_dict, "warnings": rendered}}
    return localized


async def _with_resource_refs(tasks: list[dict[str, Any]], translate: Callable[..., str]) -> list[dict[str, Any]]:
    """Attach ``resource_ref``: the title and air position of the episode the entry belongs to, so the UI shows "Title
    · S01".
    """
    return await asyncio.to_thread(
        with_episode_item_refs,
        tasks,
        id_field="resource_id",
        ref_field="resource_ref",
        projects=get_project_manager(),
        translate=translate,
    )


async def _list_tasks(
    _t: Callable[..., str],
    names: DisplayNames,
    *,
    project_name: str | None,
    status: str | None,
    task_type: str | None,
    resource_id: str | None,
    source: str | None,
    batch_id: str | None,
    updated_since: datetime | None,
    page: int,
    page_size: int,
) -> dict[str, Any]:
    # Taken before the read, so a change committed while it runs is in the next ``updated_since`` window.
    server_time = datetime.now(UTC).isoformat()
    result = await get_task_queue().list_tasks(
        project_name=project_name,
        status=status,
        task_type=task_type,
        resource_id=resource_id,
        source=source,
        batch_id=batch_id,
        updated_since=utc_query_instant(updated_since),
        page=page,
        page_size=page_size,
    )
    result["items"] = await _with_resource_refs(
        [_localize_task(task, _t, names) for task in result.get("items", [])], _t
    )
    result["server_time"] = server_time
    return result


@router.get("/tasks/stats")
async def get_task_stats(project_name: str | None = None):
    queue = get_task_queue()
    stats = await queue.get_task_stats(project_name=project_name)
    return {"stats": stats}


@router.get("/tasks")
async def list_tasks(
    _t: Translator,
    names: DisplayNamesCatalog,
    project_name: str | None = None,
    status: str | None = None,
    task_type: str | None = None,
    resource_id: str | None = None,
    source: str | None = Query(
        default=None, description="Client label that created the task (webui, mcp, embedded, or an X-Client value)"
    ),
    batch_id: str | None = Query(default=None, description="Only member tasks of this generation batch"),
    updated_since: datetime | None = Query(default=None, description=_UPDATED_SINCE_DESCRIPTION),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
):
    return await _list_tasks(
        _t,
        names,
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


@router.get("/projects/{project_name}/tasks")
async def list_project_tasks(
    project_name: str,
    _t: Translator,
    names: DisplayNamesCatalog,
    status: str | None = None,
    task_type: str | None = None,
    resource_id: str | None = None,
    source: str | None = Query(
        default=None, description="Client label that created the task (webui, mcp, embedded, or an X-Client value)"
    ),
    batch_id: str | None = Query(default=None, description="Only member tasks of this generation batch"),
    updated_since: datetime | None = Query(default=None, description=_UPDATED_SINCE_DESCRIPTION),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
):
    return await _list_tasks(
        _t,
        names,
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


@router.get("/tasks/active")
async def get_active_tasks(
    request: Request, _t: Translator, names: DisplayNamesCatalog, project_name: str | None = None
):
    worker = getattr(request.app.state, "generation_worker", None)
    queue = worker.queue if worker is not None else get_task_queue()
    items, truncated = await queue.get_active_snapshot(project_name=project_name)
    if worker is not None:
        for row in items:
            if row["status"] == "running" and (progress := worker.text_progress.get(row["task_id"])):
                row["progress"] = progress
    return {
        "items": await _with_resource_refs([_localize_task(item, _t, names) for item in items], _t),
        "truncated": truncated,
    }


@router.get("/projects/{project_name}/tasks/active")
async def get_project_active_tasks(project_name: str, request: Request, _t: Translator, names: DisplayNamesCatalog):
    return await get_active_tasks(request, _t, names, project_name)


@router.post("/tasks/lookup")
async def lookup_tasks(body: TaskLookupRequest, _t: Translator, names: DisplayNamesCatalog):
    task_ids = list(dict.fromkeys(body.task_ids))
    if len(task_ids) > TASK_LOOKUP_LIMIT:
        raise BadRequestError("task_lookup_too_many_ids", limit=TASK_LOOKUP_LIMIT)
    tasks_by_id = await get_task_queue().get_tasks_by_id(task_ids, project_name=body.project_name)
    items = [_localize_task(tasks_by_id[task_id], _t, names) for task_id in task_ids if task_id in tasks_by_id]
    return {
        "items": await _with_resource_refs(items, _t),
        "missing_ids": [task_id for task_id in task_ids if task_id not in tasks_by_id],
    }


@router.get("/tasks/{task_id}/cancel-preview")
async def cancel_preview(task_id: str, _t: Translator, names: DisplayNamesCatalog):
    queue = get_task_queue()
    try:
        preview = await queue.get_cancel_preview(task_id)
    except TaskNotCancellableError as e:
        raise ConflictError("task_running_not_cancellable", id=task_id) from e
    except ValueError as e:
        raise BadRequestError("task_not_found", id=task_id) from e
    [task, *cascaded] = await _with_resource_refs(
        [_localize_task(task, _t, names) for task in [preview["task"], *preview["cascaded"]]], _t
    )
    return {**preview, "task": task, "cascaded": cascaded}


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(task_id: str, _t: Translator, names: DisplayNamesCatalog):
    queue = get_task_queue()
    try:
        result = await queue.cancel_task(task_id)
    except TaskNotCancellableError as e:
        raise ConflictError("task_running_not_cancellable", id=task_id) from e
    except ValueError as e:
        raise BadRequestError("task_not_found", id=task_id) from e
    # Final-state tasks (including failed ones) are returned to the caller as is; their error_message has the same
    # source as list/detail/SSE, and without localization this one exit would leak raw [code] {params}.
    for key in ("cancelled", "skipped_terminal"):
        result[key] = await _with_resource_refs([_localize_task(task, _t, names) for task in result.get(key, [])], _t)
    return result


@router.post("/tasks/{task_id}/retry-download")
async def retry_artifact_download(task_id: str, request: Request, _t: Translator, names: DisplayNamesCatalog):
    worker = getattr(request.app.state, "generation_worker", None)
    if worker is None:
        raise BadRequestError("task_retry_download_unavailable", id=task_id)
    try:
        task = await worker.retry_artifact_download(task_id)
    except WorkerStoppingError as exc:
        raise ServiceUnavailableError("task_retry_download_server_stopping") from exc
    except ValueError as exc:
        raise BadRequestError("task_retry_download_unavailable", id=task_id) from exc
    [task] = await _with_resource_refs([_localize_task(task, _t, names)], _t)
    return {"task": task}


@router.get("/projects/{project_name}/tasks/cancel-all-preview")
async def cancel_all_preview(project_name: str):
    queue = get_task_queue()
    queued_count = await queue.get_cancel_all_preview(project_name)
    return {"queued_count": queued_count}


@router.post("/projects/{project_name}/tasks/cancel-all")
async def cancel_all_queued(project_name: str):
    queue = get_task_queue()
    return await queue.cancel_all_queued(project_name)


@router.get("/tasks/{task_id}")
async def get_task(
    task_id: str,
    _t: Translator,
    names: DisplayNamesCatalog,
):
    queue = get_task_queue()
    task = await queue.get_task(task_id)
    if not task:
        raise NotFoundError("task_not_found", id=task_id)
    [localized] = await _with_resource_refs([_localize_task(task, _t, names)], _t)
    return {"task": localized}
