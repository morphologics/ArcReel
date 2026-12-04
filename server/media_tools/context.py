"""Result construction, generation result hooks and request field types shared by media tool handlers."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import AfterValidator, Field

from lib.generation.asset_admission import AssetResourceBusy
from lib.generation.generation_batch import GenerationBatchReadModel
from lib.generation.generation_result import GenerationBatchResult, render_generation_result
from lib.i18n import _ as translate
from lib.infra.schema_guards import is_str
from server.agent_toolset.envelope import json_value
from server.tool_runtime import ToolOutcome, ToolProblem


def tool_error(name: str, exc: BaseException, log: list[str] | None = None) -> ToolOutcome[Any]:
    """Return a typed handler failure for host adapters to encode."""
    if isinstance(exc, AssetResourceBusy):
        return tool_problem(translate(exc.key), code=exc.key)
    msg = f"{name} failed: {exc}"
    text = "\n".join([msg, *log]) if log else msg
    return ToolOutcome(problem=ToolProblem("internal_error", text))


def tool_problem(
    detail: str,
    *,
    code: str = "invalid_request",
    action: str | None = None,
    params: dict[str, Any] | None = None,
) -> ToolOutcome[Any]:
    return ToolOutcome(problem=ToolProblem(code, detail, action=action, params=params))


def generation_result_outcome(
    result: GenerationBatchResult,
    log: list[str] | None = None,
    **extra: Any,
) -> ToolOutcome[Any]:
    """Return one generation batch contract for host adapters to encode.

    ``generation_result`` is the machine-readable payload; the text block is a
    rendering of the same fields, so no consumer has to parse it to decide
    whether to retry.
    """
    payload: dict[str, Any] = {
        "generation_result": result,
        "summary": render_generation_result(result, log=log or ()),
        **extra,
    }
    return ToolOutcome(value=payload)


def generation_batch_submission_outcome(result: GenerationBatchReadModel) -> ToolOutcome[GenerationBatchReadModel]:
    return ToolOutcome(value=result)


type GenerationToolValue = GenerationBatchReadModel | dict[str, Any]
"""生成类工具的成功值：远程即返的批次句柄，或 :func:`generation_result_outcome` 给出的终态结果。"""


def generation_structured(value: GenerationToolValue) -> dict[str, Any]:
    """Structured result of a generation tool's success value.

    The batch handle goes under ``generation_batch``; terminal results flatten ``generation_result`` and
    accompanying fields at the top level, where ``generation_result`` has the same shape as the generation result
    attached to the batch terminal-state query. ``summary`` is only summary text.
    """
    if isinstance(value, GenerationBatchReadModel):
        return {"generation_batch": json_value(value)}
    payload = json_value(value)
    payload.pop("summary", None)
    return payload


def generation_summary(value: GenerationToolValue) -> str | None:
    return None if isinstance(value, GenerationBatchReadModel) else value.get("summary")


def generation_is_error(value: GenerationToolValue) -> bool:
    """A terminal result that is not all successful is a failure; admission awaiting user confirmation is not a
    failure, nor is a batch handle.
    """
    if isinstance(value, GenerationBatchReadModel):
        return False
    result = value.get("generation_result")
    admission = value.get("batch_admission")
    return (
        isinstance(result, GenerationBatchResult)
        and not result.ok
        and not (isinstance(admission, dict) and admission.get("decision") == "confirmation_required")
    )


def validate_script_filename(value: str) -> str:
    """Reject any agent-provided ``script`` arg that is not a bare basename.

    Agents must reference scripts by filename only (e.g. ``episode_1.json``);
    the project root is bound by the caller's ``ProjectScope`` and the ``scripts/``
    subdir is fixed inside ``ProjectManager.load_script``. Any path separator —
    including a ``scripts/`` prefix or ``..`` segments — is rejected.
    """
    if not is_str(value) or not value:
        raise ValueError("script filename cannot be empty")
    if "/" in value or "\\" in value or value in (".", ".."):
        raise ValueError(f"script must be a bare filename; path separators are not allowed: {value!r}")
    return value


ScriptFilename = Annotated[str, AfterValidator(validate_script_filename)]
"""剧本纯文件名；带路径分隔符或为空时请求校验失败。"""

RequestedIds = Annotated[list[str], Field(min_length=1)]
"""显式点名的目标 ID；空数组无效——省略参数才表示只补缺失项。"""
