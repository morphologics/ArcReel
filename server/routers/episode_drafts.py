"""Web endpoints for an episode's drafts: list, read, manual-fix save (adopted once violations reach zero), AI repair,
and discard.

Four kinds of draft (the script plan drafts of reference-to-video, drama and narration, and the prompt authoring
draft of reference-to-video) share this set of endpoints; ``doc_type`` values match the Agent draft tools. Routes
only forward to ``EpisodeDraftService``; AI repair goes through ``server.tool_runtime.repair_draft`` just like the
Agent, submitted as a queued text task that returns the generation batch immediately, with task progress shown
through task events.

一集草稿的 Web 端点：列出、读取、手修保存（违约清零即采用）、AI 修复与丢弃。

四种草稿（参考生视频、剧情演绎、旁白/解说的脚本规划草稿，参考生视频的提示词编写草稿）共用这组端点，
``doc_type`` 取值同 Agent 草稿工具。路由只转发给 ``EpisodeDraftService``；AI 修复与 Agent 同走
``server.tool_runtime.repair_draft``，以排队文本任务提交后立即返回生成批次，任务进度经任务事件呈现。
"""

import logging
from typing import Annotated, Any, NoReturn

from fastapi import APIRouter, Body
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from lib.infra.api_errors import BadRequestError, ConflictError, NotFoundError, UnprocessableError
from lib.project.project_change_hints import project_change_source
from lib.project.project_manager import get_project_manager
from server.agent_toolset.envelope import json_value
from server.auth import CurrentUser
from server.client_identity import RequestClient
from server.draft_workflow import DraftWorkflowError
from server.i18n import DisplayNamesCatalog, Translator
from server.routers.script_review import localize_draft_view
from server.services.project.episode_drafts import EpisodeDraftService
from server.text_generation import MAX_INSTRUCTIONS_LEN
from server.tool_runtime import (
    CallerContext,
    ProjectScope,
    RepairDraftRequest,
    Services,
    ToolProblem,
    ToolRequest,
    repair_draft,
)

logger = logging.getLogger(__name__)

router = APIRouter()

_CONFLICT_KEYS: dict[str, str] = {
    "revision_conflict": "draft_revision_conflict",
    "formal_revision_conflict": "draft_formal_revision_conflict",
    "draft_agent_owned": "draft_agent_owned",
    "script_plan_confirmed": "script_review_script_plan_confirmed",
}


def _raise_draft_error(exc: DraftWorkflowError, episode: int) -> NoReturn:
    """Map draft command error codes to HTTP responses; the Agent-facing ``detail`` is only attached for diagnostics.

    把草稿命令的错误码映射为 HTTP 响应；Agent 面向的 ``detail`` 只作诊断附带。"""
    if exc.code == "draft_not_found":
        raise NotFoundError("draft_not_found", episode=episode) from exc
    if exc.code in _CONFLICT_KEYS:
        raise ConflictError(_CONFLICT_KEYS[exc.code]).with_diagnostic({"code": exc.code}) from exc
    if exc.code in {"invalid_request", "doc_type_not_applicable"}:
        raise BadRequestError("draft_doc_type_not_applicable").with_diagnostic({"code": exc.code}) from exc
    if exc.failure is not None:
        # Video model config problem: the draft was written back, the re-judge was blocked on config; use the problem
        # code to explain the reason and which setting to change.
        # 视频模型配置问题：草稿已写回，重判被挡在配置上，按问题码说清原因与该改的设置。
        failure = exc.failure
        raise UnprocessableError(failure.code, **failure.parameters()).with_diagnostic(
            {"code": failure.code, "params": failure.parameters()}
        ) from exc
    if exc.notice_key is not None:
        # The draft was written back but adoption was blocked by final script units: explain the reason and way out
        # using the UI's name for units; the error code is still draft_invalid.
        # 草稿已写回，采用被正式剧本单元挡下：按界面单元称呼说明原因与出路，错误码仍是 draft_invalid。
        raise UnprocessableError(exc.notice_key, **exc.notice_params).with_diagnostic({"code": exc.code}) from exc
    if exc.code == "draft_repair_failed":
        logger.warning("draft AI repair failed episode=%s: %s", episode, exc.detail)
        raise UnprocessableError("draft_repair_failed").with_diagnostic({"code": exc.code}) from exc
    # detail is Agent-facing and may carry server paths: it only goes to the log; the response carries only the error
    # code.
    # detail 面向 Agent，可能带服务端路径：只进日志，响应只带错误码。
    logger.warning("draft command failed episode=%s code=%s: %s", episode, exc.code, exc.detail)
    raise UnprocessableError("draft_save_failed").with_diagnostic({"code": exc.code}) from exc


class SaveDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: dict[str, Any] = Field(description="修改后的完整草稿正文")
    base_revision: str = Field(description="读取草稿时拿到的 revision")


class RepairDraftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_revision: str = Field(description="读取草稿时拿到的 revision")
    instructions: Annotated[str, Field(max_length=MAX_INSTRUCTIONS_LEN)] | None = Field(
        default=None, description="随修复传入的附加指令，不保存；空白视同未传"
    )


@router.get("/projects/{project_name}/episodes/{episode}/drafts")
async def list_episode_drafts(project_name: str, episode: int):
    """本集在场的草稿摘要。"""
    try:
        drafts = await EpisodeDraftService(get_project_manager()).list_drafts(project_name, episode)
    except FileNotFoundError as exc:
        raise NotFoundError("project_not_found", name=project_name) from exc
    return {"episode": episode, "drafts": drafts}


@router.get("/projects/{project_name}/episodes/{episode}/drafts/{doc_type}")
async def get_episode_draft(project_name: str, episode: int, doc_type: str, _t: Translator, names: DisplayNamesCatalog):
    """一份草稿的呈现视图：违约与降级提示逐条目定位；Agent 的可编辑草稿不带正文。"""
    try:
        view = await EpisodeDraftService(get_project_manager()).get_draft(project_name, episode, doc_type)
    except DraftWorkflowError as exc:
        _raise_draft_error(exc, episode)
    except FileNotFoundError as exc:
        raise NotFoundError("project_not_found", name=project_name) from exc
    return localize_draft_view(view, _t, names)


@router.put("/projects/{project_name}/episodes/{episode}/drafts/{doc_type}")
async def save_episode_draft(
    project_name: str,
    episode: int,
    doc_type: str,
    _t: Translator,
    names: DisplayNamesCatalog,
    req: SaveDraftRequest = Body(...),
):
    """手修保存：服务端全量重判，违约清零即采用为正式内容，否则返回刷新后的草稿视图。"""
    try:
        # The user's own save is broadcast as webui, so the frontend does not treat it as an external change to notify
        # about or jump to.
        # 用户自己的保存按 webui 广播，前端不当成外部改动去通知或跳转。
        with project_change_source("webui"):
            result = await EpisodeDraftService(get_project_manager()).save_draft(
                project_name, episode, doc_type, req.content, req.base_revision
            )
    except DraftWorkflowError as exc:
        _raise_draft_error(exc, episode)
    except FileNotFoundError as exc:
        raise NotFoundError("project_not_found", name=project_name) from exc
    result["draft"] = localize_draft_view(result["draft"], _t, names)
    return result


def _raise_repair_problem(problem: ToolProblem, episode: int) -> NoReturn:
    if problem.code == "generation_active_task_conflict":
        raise ConflictError("draft_repair_task_active").with_diagnostic(problem.params or {})
    if problem.code in {"draft_not_found", "invalid_request", "doc_type_not_applicable", *_CONFLICT_KEYS}:
        _raise_draft_error(DraftWorkflowError(problem.code, problem.detail), episode)
    # The rest are submission failures (task queue unavailable, etc.); the draft is untouched. / 其余是提交失败（任务队列不可用等），草稿未动。
    logger.warning("draft AI repair could not be submitted episode=%s code=%s: %s", episode, problem.code, problem.detail)
    raise UnprocessableError("draft_repair_failed").with_diagnostic({"code": problem.code})


@router.post("/projects/{project_name}/episodes/{episode}/drafts/{doc_type}/repair")
async def repair_episode_draft(
    project_name: str,
    episode: int,
    doc_type: str,
    user: CurrentUser,
    client: RequestClient,
    req: RepairDraftBody = Body(...),
):
    """提交 AI 修复，返回生成批次：只改违约所在的条目，修完照常重判，违约清零即采用。"""
    pm = get_project_manager()
    try:
        command = RepairDraftRequest.model_validate(
            {
                "episode_id": episode,
                "doc_type": doc_type,
                "base_revision": req.base_revision,
                "instructions": (req.instructions or "").strip() or None,
            }
        )
    except ValidationError as exc:
        raise BadRequestError("draft_doc_type_not_applicable") from exc
    outcome = await repair_draft(
        ToolRequest(command),
        ProjectScope(project_name=project_name, data_root=pm.data_root),
        CallerContext(user_id=user.id, source="webui", client=client),
        Services.defaults(pm),
    )
    if outcome.problem is not None:
        _raise_repair_problem(outcome.problem, episode)
    return {"batch": json_value(outcome.value)}


@router.delete("/projects/{project_name}/episodes/{episode}/drafts/{doc_type}")
async def discard_episode_draft(project_name: str, episode: int, doc_type: str, base_revision: str = ""):
    """丢弃草稿，回到正式内容。"""
    try:
        with project_change_source("webui"):
            return await EpisodeDraftService(get_project_manager()).discard_draft(
                project_name, episode, doc_type, base_revision
            )
    except DraftWorkflowError as exc:
        _raise_draft_error(exc, episode)
    except FileNotFoundError as exc:
        raise NotFoundError("project_not_found", name=project_name) from exc
