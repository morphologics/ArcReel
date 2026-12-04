"""Declarations of the generation batch, active task, single-task control and project cost tools."""

from __future__ import annotations

from server.agent_toolset.declaration import BLOCKED, Exempt, ToolDeclaration
from server.tool_runtime import (
    CancelTaskRequest,
    GenerationBatchToolRequest,
    NoArguments,
    ProjectCostRequest,
    RetryTaskDownloadRequest,
    cancel_generation_batch,
    cancel_task,
    cancel_task_summary,
    get_generation_batch,
    get_project_cost,
    get_project_cost_summary,
    list_active_tasks,
    list_active_tasks_summary,
    retry_task_download,
    retry_task_download_summary,
)

GET_GENERATION_BATCH = ToolDeclaration(
    name="get_generation_batch",
    description=(
        "查询生成批次状态、poll_after_seconds 与是否终结 done；done=true 时附终态 generation_result。"
        "批次不存在或不属于本项目返回 generation_batch_not_found。只读。"
    ),
    request_model=GenerationBatchToolRequest,
    migration=Exempt("Read-only: batch state lives in the task queue, not in project artifacts; batches submitted before the migration failed must still be queryable."),
    domain_key="generation_batch",
    handler=get_generation_batch,
)

CANCEL_GENERATION_BATCH = ToolDeclaration(
    name="cancel_generation_batch",
    description=(
        "取消批次中仍在排队的成员任务，返回 cancelled / skipped_running / skipped_terminal；"
        "运行中任务不可取消，重复调用安全。"
    ),
    request_model=GenerationBatchToolRequest,
    migration=Exempt("Only withdraws queued tasks and writes no project artifacts; when migration fails, previously submitted batches must still be cancellable to stop losses."),
    domain_key="generation_batch_cancellation",
    handler=cancel_generation_batch,
)

RETRY_TASK_DOWNLOAD = ToolDeclaration(
    name="retry_task_download",
    description=(
        "接续下载供应商侧已完成但取件失败（artifact_download_failed）的任务产物：严格仅接续取件，绝不新建付费生成。"
        "强制校验 task_id 归属当前项目；立即交由运行期下载器异步落盘，稍后刷新 get_workflow_plan 确认结果。"
    ),
    request_model=RetryTaskDownloadRequest,
    migration=BLOCKED,
    domain_key="task_download_retry",
    handler=retry_task_download,
    summary=retry_task_download_summary,
)

LIST_ACTIVE_TASKS = ToolDeclaration(
    name="list_active_tasks",
    description="查询当前项目所有排队中与执行中的活跃任务快照（含在途文本流进度与集/分镜位置）。只读。",
    request_model=NoArguments,
    migration=Exempt("Read-only: active tasks live in the task queue, not in project artifacts; in-flight tasks must still be inspectable when migration fails."),
    domain_key="active_tasks",
    handler=list_active_tasks,
    summary=list_active_tasks_summary,
)

CANCEL_TASK = ToolDeclaration(
    name="cancel_task",
    description=(
        "取消归属当前项目的单个排队任务（强制校验任务归属目标项目，拒绝跨项目 task_id）；"
        "沿用既有可取消状态约束，运行中任务不可取消。"
    ),
    request_model=CancelTaskRequest,
    migration=Exempt("Only withdraws queued tasks and writes no project artifacts; queued tasks must still be cancellable to limit losses when migration fails."),
    domain_key="task_cancellation",
    handler=cancel_task,
    summary=cancel_task_summary,
)

GET_PROJECT_COST = ToolDeclaration(
    name="get_project_cost",
    description=(
        "查询当前项目费用估算与使用记录：view=estimate（默认）返回预估与实际费用汇总；"
        "view=usage 分页返回当前项目 API 调用与计费明细（支持 usage_view / provider / model / media_type / status / since / until / cursor 筛选）。只读。"
    ),
    request_model=ProjectCostRequest,
    migration=Exempt("Read-only: queries cost estimates and billing records; writes no project artifacts and issues no write credentials."),
    domain_key="project_cost",
    handler=get_project_cost,
    summary=get_project_cost_summary,
)

GENERATION_BATCH_TOOLS = (
    GET_GENERATION_BATCH,
    CANCEL_GENERATION_BATCH,
    RETRY_TASK_DOWNLOAD,
    LIST_ACTIVE_TASKS,
    CANCEL_TASK,
    GET_PROJECT_COST,
)

__all__ = [
    "CANCEL_GENERATION_BATCH",
    "CANCEL_TASK",
    "GENERATION_BATCH_TOOLS",
    "GET_GENERATION_BATCH",
    "GET_PROJECT_COST",
    "LIST_ACTIVE_TASKS",
    "RETRY_TASK_DOWNLOAD",
]
