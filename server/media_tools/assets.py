"""Host-neutral tools for asset sheet status inspection and image generation.

``get_asset_sheet_status`` replaces both the bare HTTP bypass
``GET /projects/{project_name}/asset-sheets/status`` and the legacy string-only
``list_pending_assets`` tool: by default it covers the entire project (distinct from
``get_workflow_plan``'s target-episode-referenced subset), while supporting optional
``episode_id`` / ``type`` / ``only_pending`` / ``include_derivative_references`` filters.
``generate_assets`` addresses one asset by its qualified ``<type>/<name>`` unit ID
(a derivative is ``character/<owner>/<derivative>``).
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from lib.artifacts.artifact_activation import active_artifact_currency_resolver
from lib.generation.generation_result import (
    GenerationResultBuilder,
    normalize_requested_ids,
    record_batch_outcomes,
)
from lib.project.asset_types import ASSET_SPECS
from server.episode_params import PositiveEpisode
from server.media_tools.context import (
    GenerationToolValue,
    RequestedIds,
    generation_batch_submission_outcome,
    generation_result_outcome,
    tool_error,
    tool_problem,
)
from server.services.admission.asset_sheet_batch import (
    ASSET_BATCH_OPERATION,
    AssetBatchEpisodeNotFound,
    AssetSheetScope,
    active_asset_unit_ids,
    collect_asset_sheet_statuses,
    load_asset_sheet_batch_plan,
)
from server.tool_runtime import (
    CallerContext,
    ProjectScope,
    Services,
    ToolOutcome,
    ToolRequest,
    migration_gate,
    submit_media_generation,
)

ALL_TYPES: tuple[str, ...] = tuple(ASSET_SPECS.keys())

AssetType = Literal["character", "scene", "prop", "product"]
if get_args(AssetType) != ALL_TYPES:
    raise RuntimeError("AssetType must match the asset types in ASSET_SPECS one for one")

_EPISODE_ID_DESCRIPTION = "集 ID；仅覆盖该集正式脚本引用的资产（含衍生及其本体）"


class AssetSheetStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: AssetType | SkipJsonSchema[None] = Field(
        default=None,
        description="按资产类型过滤（character / scene / prop / product）；省略时覆盖全部类型",
    )
    episode_id: PositiveEpisode | SkipJsonSchema[None] = Field(
        default=None,
        description="可选集 ID；省略时查询全项目资产（与 get_workflow_plan 仅报目标集引用资产区分），给出时仅覆盖该集引用资产",
    )
    only_pending: bool = Field(
        default=False,
        description="为 true 时仅返回尚未就绪（missing / blocked 或生成中）的资产条目",
    )
    include_derivative_references: bool = Field(
        default=False,
        description="为 true 时为角色衍生行附加 referenced（是否被全项目剧本引用）",
    )


class AssetSheetStatusSummary(BaseModel):
    total: int
    current: int
    stale: int
    missing: int
    blocked: int
    generating: int
    description_missing: int


class AssetSheetStatusResult(BaseModel):
    scope: Literal["project", "episode"]
    episode_id: int | None = None
    asset_type: AssetType | None = None
    only_pending: bool = False
    summary: AssetSheetStatusSummary
    assets: list[dict[str, Any]]


async def get_asset_sheet_status(
    request: ToolRequest[AssetSheetStatusRequest],
    scope: ProjectScope,
    caller: CallerContext,
    services: Services,
) -> ToolOutcome[AssetSheetStatusResult]:
    """Query the asset-sheet state of the whole project (or one episode); replaces the bare HTTP /asset-sheets/status and list_pending_assets."""
    try:
        problem = await migration_gate(scope, services)
        if problem is not None:
            return ToolOutcome(problem=problem)

        value = request.value
        scoped_units, scoped_rows = await asyncio.to_thread(
            collect_asset_sheet_statuses,
            services.projects,
            scope.project_name,
            asset_type=value.type,
            episode_id=value.episode_id,
            include_derivative_references=value.include_derivative_references,
        )
        generating = await active_asset_unit_ids(
            services.queue,
            project_name=scope.project_name,
            units=scoped_units,
            user_id=caller.user_id,
        )
        for row in scoped_rows:
            row["generating"] = row["unit_id"] in generating

        summary = AssetSheetStatusSummary(
            total=len(scoped_rows),
            current=sum(1 for r in scoped_rows if r["status"] == "current"),
            stale=sum(1 for r in scoped_rows if r["status"] == "stale"),
            missing=sum(1 for r in scoped_rows if r["status"] == "missing"),
            blocked=sum(1 for r in scoped_rows if r["status"] == "blocked"),
            generating=sum(1 for r in scoped_rows if r["generating"]),
            description_missing=sum(1 for r in scoped_rows if r["description_missing"]),
        )
        returned_rows = (
            [r for r in scoped_rows if r["status"] in {"missing", "blocked"} or r["generating"]]
            if value.only_pending
            else scoped_rows
        )
        return ToolOutcome(
            value=AssetSheetStatusResult(
                scope="episode" if value.episode_id is not None else "project",
                episode_id=value.episode_id,
                asset_type=value.type,
                only_pending=value.only_pending,
                summary=summary,
                assets=returned_rows,
            )
        )
    except AssetBatchEpisodeNotFound as exc:
        return tool_problem(
            f"{exc}; check the episode IDs in episodes[].episode with get_project_content first",
            code="episode_not_found",
            action="check_episode_id",
            params={"episode_id": exc.episode_id},
        )
    except Exception as exc:
        return tool_error("get_asset_sheet_status", exc)


def asset_sheet_status_summary(result: AssetSheetStatusResult) -> str:
    s = result.summary
    scope_label = (
        f"Assets referenced by episode id={result.episode_id}" if result.scope == "episode" else "Project-wide assets"
    )
    type_label = f" ({ASSET_SPECS[result.asset_type].label_zh})" if result.asset_type else ""
    pending_note = f"; showing only the {len(result.assets)} pending" if result.only_pending else ""
    return (
        f"{scope_label}{type_label}, asset sheet status: {s.total} in total "
        f"(current {s.current}, stale {s.stale}, missing {s.missing}, blocked {s.blocked}, generating {s.generating}, "
        f"no description {s.description_missing}){pending_note}"
    )


class GenerateAssetsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: AssetType | SkipJsonSchema[None] = Field(default=None, description="资产类型；省略则覆盖全部类型")
    names: RequestedIds | SkipJsonSchema[None] = Field(
        default=None,
        description="要生成的资产名列表（衍生写作 本体/衍生）；须配合 type，与 all / episode_id 互斥；省略则只补缺图",
    )
    all: bool = Field(
        default=False,
        description="扫描所选类型的全部缺图资产；与 names 互斥",
    )
    episode_id: PositiveEpisode | SkipJsonSchema[None] = Field(
        default=None,
        description=f"{_EPISODE_ID_DESCRIPTION}；不能与 type / names 同时使用",
    )

    @model_validator(mode="after")
    def _names_need_one_type(self) -> Self:
        if self.names is not None and self.type is None:
            raise ValueError("names must be used together with type")
        if self.names is not None and self.all:
            raise ValueError("all and names are mutually exclusive and cannot be used together")
        if self.episode_id is not None and (self.type is not None or self.names is not None):
            raise ValueError("episode_id cannot be used together with type / names")
        return self


async def generate_assets(
    request: ToolRequest[GenerateAssetsRequest],
    scope: ProjectScope,
    caller: CallerContext,
    services: Services,
) -> ToolOutcome[GenerationToolValue]:
    try:
        value = request.value
        names = normalize_requested_ids(value.names, field="names")
        project, plan = await load_asset_sheet_batch_plan(
            services.projects,
            services.queue,
            project_name=scope.project_name,
            scope=AssetSheetScope(
                asset_type=value.type,
                episode_id=value.episode_id,
                names=tuple(names) if names is not None else None,
            ),
            user_id=caller.user_id,
        )
        submitted = await submit_media_generation(
            scope=scope,
            caller=caller,
            services=services,
            operation=ASSET_BATCH_OPERATION,
            preflight=plan.preflight,
            pending_ids=plan.target_ids,
            specs=plan.task_specs(source=caller.task_source),
            states=dict(plan.states),
            dependencies=plan.dependencies,
        )
        successes, failures = submitted.successes, submitted.failures
        if successes is None or failures is None:
            return generation_batch_submission_outcome(submitted.batch)

        builder = GenerationResultBuilder.from_preflight(plan.preflight)

        def record_outcomes() -> None:
            resolver = active_artifact_currency_resolver(
                services.projects.get_project_path(scope.project_name), project
            )
            record_batch_outcomes(
                builder,
                successes=successes,
                failures=failures,
                states=plan.states,
                resolver=resolver,
                fallback_path=lambda unit_id: plan.units[unit_id].default_sheet_path,
                dependencies=plan.dependencies,
            )

        await asyncio.to_thread(record_outcomes)
        return generation_result_outcome(builder.build(), batch_id=submitted.batch.batch_id)
    except AssetBatchEpisodeNotFound as exc:
        return tool_problem(str(exc), code="episode_not_found", params={"episode_id": exc.episode_id})
    except Exception as exc:
        return tool_error(ASSET_BATCH_OPERATION, exc)


__all__ = [
    "ALL_TYPES",
    "AssetSheetStatusRequest",
    "AssetSheetStatusResult",
    "AssetSheetStatusSummary",
    "AssetType",
    "GenerateAssetsRequest",
    "asset_sheet_status_summary",
    "generate_assets",
    "get_asset_sheet_status",
]
