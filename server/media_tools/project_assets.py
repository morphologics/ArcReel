"""Project asset and character derivative management tools (delete, list derivatives, rename derivatives)."""

from __future__ import annotations

import asyncio
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from lib.generation.asset_admission import AssetResourceBusy
from lib.i18n import _ as i18n_message
from lib.infra.api_errors import NotFoundError
from lib.project.asset_rename import (
    AssetRenameConflictError,
    AssetRenameFileCollisionError,
    AssetRenameHistoryCollisionError,
    AssetRenameNotFoundError,
)
from lib.project.asset_types import ASSET_SPECS, ProjectAssetNameConflictError, resolve_asset_key
from lib.project.project_change_hints import project_change_source
from server.media_tools.context import tool_error, tool_problem
from server.services.project.asset_identity import (
    delete_character_derivative_service,
    delete_project_asset,
    list_character_derivatives_async,
    rename_character_derivative_service,
)
from server.tool_runtime import CallerContext, ProjectScope, Services, ToolOutcome, ToolRequest, migration_gate

ProjectAssetType = Literal["character", "scene", "prop", "product"]


class DeleteAssetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    asset_type: ProjectAssetType = Field(description="资产类型：character / scene / prop / product")
    name: str = Field(min_length=1, description="要删除的资产名（删除角色衍生时填角色本体名）")
    derivative_name: str | SkipJsonSchema[None] = Field(
        default=None,
        description="可选：要删除的角色衍生名（仅 asset_type=character 时允许；省略时删除整个本体资产）",
    )
    dry_run: bool = Field(
        default=False,
        description="true 时仅预览影响（如按集引用数）并校验目标存在，不改动任何数据",
    )

    @model_validator(mode="after")
    def _validate_derivative_scope(self) -> Self:
        if self.derivative_name is not None:
            if not self.derivative_name.strip():
                raise ValueError("derivative_name must not be blank")
            if self.asset_type != "character":
                raise ValueError("derivative_name is supported only with asset_type='character'")
        return self


class DeleteAssetEpisodeRef(BaseModel):
    episode: int
    references: int


class DeleteAssetResult(BaseModel):
    asset_type: str
    name: str
    derivative_name: str | None = None
    dry_run: bool = False
    moved_to_trash: bool = False
    references: int | None = None
    episodes: list[DeleteAssetEpisodeRef] = Field(default_factory=list)


class ListCharacterDerivativesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    character_name: str | SkipJsonSchema[None] = Field(
        default=None,
        description="可选角色本体名；省略时列出全部拥有衍生的角色及其衍生列表与资产图状态",
    )


class CharacterDerivativeInfo(BaseModel):
    name: str
    description: str = ""
    character_sheet: str = ""
    stale: bool = False
    artifact_status: str = "missing"


class CharacterDerivativesGroup(BaseModel):
    character_name: str
    derivatives: list[CharacterDerivativeInfo]


class ListCharacterDerivativesResult(BaseModel):
    characters: list[CharacterDerivativesGroup]


class RenameCharacterDerivativeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    character_name: str = Field(min_length=1, description="角色本体名")
    old_name: str = Field(min_length=1, description="现有衍生名")
    new_name: str = Field(min_length=1, description="新衍生名（须在同一角色名下唯一且路径安全）")


class RenameCharacterDerivativeResult(BaseModel):
    character_name: str
    old_name: str
    new_name: str


async def delete_asset(
    request: ToolRequest[DeleteAssetRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[DeleteAssetResult]:
    value = request.value
    spec = ASSET_SPECS[value.asset_type]
    try:
        if value.derivative_name is not None:
            if value.dry_run:
                try:
                    preview = await asyncio.to_thread(
                        services.projects.preview_asset_derivative_deletion,
                        scope.project_name,
                        "character",
                        value.name,
                        value.derivative_name,
                    )
                except (KeyError, NotFoundError):
                    return tool_problem(
                        f"Character derivative '{value.name}/{value.derivative_name}' does not exist; call list_character_derivatives first to check the name",
                        code="asset_derivative_not_found",
                        action="list_character_derivatives",
                        params={"character_name": value.name, "derivative_name": value.derivative_name},
                    )
                owner_key, derivative_key = preview.name.split("/", 1)
                return ToolOutcome(
                    value=DeleteAssetResult(
                        asset_type="character",
                        name=owner_key,
                        derivative_name=derivative_key,
                        dry_run=True,
                        moved_to_trash=False,
                        references=preview.references,
                        episodes=[
                            DeleteAssetEpisodeRef(episode=item.episode, references=item.references)
                            for item in preview.episodes
                        ],
                    )
                )

            try:
                owner_key, derivative_key = await delete_character_derivative_service(
                    services.projects,
                    scope.project_name,
                    value.name,
                    value.derivative_name,
                    change_source="worker",
                    session_factory=services.sessions,
                )
            except KeyError:
                return tool_problem(
                    f"Character '{value.name}' does not exist; call get_project_content first to check the character name",
                    code="asset_not_found",
                    action="get_project_content",
                    params={"asset_type": "character", "name": value.name},
                )
            except NotFoundError:
                return tool_problem(
                    f"Character derivative '{value.name}/{value.derivative_name}' does not exist; call list_character_derivatives first to check the derivative name",
                    code="asset_derivative_not_found",
                    action="list_character_derivatives",
                    params={"character_name": value.name, "derivative_name": value.derivative_name},
                )
            except AssetResourceBusy as exc:
                return tool_problem(i18n_message(exc.key), code=exc.key)
            return ToolOutcome(
                value=DeleteAssetResult(
                    asset_type="character",
                    name=owner_key,
                    derivative_name=derivative_key,
                    dry_run=False,
                    moved_to_trash=True,
                )
            )

        if value.dry_run:
            try:
                preview = await asyncio.to_thread(
                    services.projects.preview_asset_deletion,
                    scope.project_name,
                    spec.bucket_key,
                    value.name,
                )
            except KeyError:
                return tool_problem(
                    f"{spec.label_zh} '{value.name}' does not exist; call get_project_content first to check the asset name",
                    code="asset_not_found",
                    action="get_project_content",
                    params={"asset_type": value.asset_type, "name": value.name},
                )
            except ProjectAssetNameConflictError as exc:
                return tool_problem(str(exc), code="asset_name_conflict")
            return ToolOutcome(
                value=DeleteAssetResult(
                    asset_type=value.asset_type,
                    name=preview.name,
                    dry_run=True,
                    moved_to_trash=False,
                    references=preview.references,
                    episodes=[
                        DeleteAssetEpisodeRef(episode=item.episode, references=item.references)
                        for item in preview.episodes
                    ],
                )
            )

        def _canonical_name() -> str | None:
            project = services.projects.load_project(scope.project_name)
            return resolve_asset_key(project.get(spec.bucket_key), value.name)

        canonical_name = await asyncio.to_thread(_canonical_name)
        if canonical_name is None:
            return tool_problem(
                f"{spec.label_zh} '{value.name}' does not exist; call get_project_content first to check the asset name",
                code="asset_not_found",
                action="get_project_content",
                params={"asset_type": value.asset_type, "name": value.name},
            )
        try:
            with project_change_source("worker"):
                await delete_project_asset(
                    services.projects,
                    scope.project_name,
                    spec.bucket_key,
                    canonical_name,
                    session_factory=services.sessions,
                )
        except KeyError:
            return tool_problem(
                f"{spec.label_zh} '{value.name}' does not exist",
                code="asset_not_found",
                action="get_project_content",
                params={"asset_type": value.asset_type, "name": value.name},
            )
        except ProjectAssetNameConflictError as exc:
            return tool_problem(str(exc), code="asset_name_conflict")
        except AssetResourceBusy as exc:
            return tool_problem(i18n_message(exc.key), code=exc.key)
        return ToolOutcome(
            value=DeleteAssetResult(
                asset_type=value.asset_type,
                name=canonical_name,
                dry_run=False,
                moved_to_trash=True,
            )
        )
    except FileNotFoundError as exc:
        return tool_problem(f"Project not found or no project.json: {exc}", code="project_not_found")
    except Exception as exc:
        return tool_error("delete_asset", exc)


async def list_character_derivatives(
    request: ToolRequest[ListCharacterDerivativesRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[ListCharacterDerivativesResult]:
    try:
        if problem := await migration_gate(scope, services):
            return ToolOutcome(problem=problem)
        raw = await list_character_derivatives_async(
            services.projects,
            scope.project_name,
            character_name=request.value.character_name,
        )
    except KeyError:
        return tool_problem(
            f"Character '{request.value.character_name}' does not exist; call get_project_content first to check the character name",
            code="asset_not_found",
            action="get_project_content",
            params={"character_name": request.value.character_name},
        )
    except FileNotFoundError as exc:
        return tool_problem(f"Project not found or no project.json: {exc}", code="project_not_found")
    except Exception as exc:
        return tool_error("list_character_derivatives", exc)

    groups = [
        CharacterDerivativesGroup(
            character_name=owner,
            derivatives=[
                CharacterDerivativeInfo(
                    name=name,
                    description=str(item.get("description") or ""),
                    character_sheet=str(item.get("character_sheet") or ""),
                    stale=bool(item.get("stale")),
                    artifact_status=str(item.get("artifact_status") or "missing"),
                )
                for name, item in derivatives.items()
            ],
        )
        for owner, derivatives in raw.items()
    ]
    return ToolOutcome(value=ListCharacterDerivativesResult(characters=groups))


async def rename_character_derivative(
    request: ToolRequest[RenameCharacterDerivativeRequest],
    scope: ProjectScope,
    _caller: CallerContext,
    services: Services,
) -> ToolOutcome[RenameCharacterDerivativeResult]:
    value = request.value
    try:
        character_name, old_name, new_name = await rename_character_derivative_service(
            services.projects,
            scope.project_name,
            value.character_name,
            value.old_name,
            value.new_name,
            change_source="worker",
            session_factory=services.sessions,
        )
    except AssetRenameNotFoundError:
        return tool_problem(
            f"Character derivative '{value.character_name}/{value.old_name}' does not exist; call list_character_derivatives first to check the derivative name",
            code="asset_derivative_not_found",
            action="list_character_derivatives",
            params={"character_name": value.character_name, "old_name": value.old_name},
        )
    except KeyError:
        return tool_problem(
            f"Character '{value.character_name}' does not exist; call get_project_content first to check the character name",
            code="asset_not_found",
            action="get_project_content",
            params={"character_name": value.character_name},
        )
    except AssetRenameConflictError as exc:
        return tool_problem(
            f"The target derivative name '{exc.conflict_name}' already exists under character '{value.character_name}'",
            code="asset_derivative_already_exists",
            params={"conflict_name": exc.conflict_name},
        )
    except AssetRenameFileCollisionError as exc:
        return tool_problem(
            f"Target derivative image file conflict: {exc.destination.name}",
            code="asset_rename_file_conflict",
            params={"filename": exc.destination.name},
        )
    except AssetRenameHistoryCollisionError as exc:
        return tool_problem(
            f"Target derivative version history conflict: {exc.resource_id}",
            code="asset_rename_history_conflict",
            params={"resource_id": exc.resource_id},
        )
    except ValueError as exc:
        return tool_problem(f"Invalid derivative name: {exc}", code="asset_derivative_invalid_name")
    except AssetResourceBusy as exc:
        return tool_problem(i18n_message(exc.key), code=exc.key)
    except FileNotFoundError as exc:
        return tool_problem(f"Project not found or no project.json: {exc}", code="project_not_found")
    except Exception as exc:
        return tool_error("rename_character_derivative", exc)

    return ToolOutcome(
        value=RenameCharacterDerivativeResult(
            character_name=character_name,
            old_name=old_name,
            new_name=new_name,
        )
    )


def delete_asset_summary(value: DeleteAssetResult) -> str:
    target = f"{value.asset_type}/{value.name}" + (f"/{value.derivative_name}" if value.derivative_name else "")
    if value.dry_run:
        refs = f" ({value.references} references)" if value.references is not None else ""
        return f"Deletion preview {target}{refs}: no data changed"
    return f"✅ Moved {target} to the project trash"


def rename_character_derivative_summary(value: RenameCharacterDerivativeResult) -> str:
    return f"✅ Renamed derivative '{value.old_name}' of character '{value.character_name}' to '{value.new_name}'"


__all__ = [
    "CharacterDerivativeInfo",
    "CharacterDerivativesGroup",
    "DeleteAssetEpisodeRef",
    "DeleteAssetRequest",
    "DeleteAssetResult",
    "ListCharacterDerivativesRequest",
    "ListCharacterDerivativesResult",
    "ProjectAssetType",
    "RenameCharacterDerivativeRequest",
    "RenameCharacterDerivativeResult",
    "delete_asset",
    "delete_asset_summary",
    "list_character_derivatives",
    "rename_character_derivative",
    "rename_character_derivative_summary",
]
