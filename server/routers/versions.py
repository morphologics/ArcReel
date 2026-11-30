"""
Version management API routes

Handles version queries and restore requests.
"""

import asyncio
import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter

logger = logging.getLogger(__name__)

from lib.artifacts.artifact_activation import (
    forget_current_resource_artifact,
    forget_unbound_grid_artifacts,
    forget_unbound_storyboard_artifacts,
    register_current_resource_artifact,
)
from lib.artifacts.artifact_version_provenance import parse_image_version_basis
from lib.artifacts.asset_reference_snapshots import restore_reference_image
from lib.artifacts.formal_write import project_metadata_lock
from lib.artifacts.version_generation import attach_version_generations
from lib.artifacts.version_manager import MANUAL_UPLOAD_VERSION_SOURCE, VersionManager
from lib.generation.asset_admission import AssetTarget, idle_asset_write
from lib.db import async_session_factory
from lib.db.repositories.usage_repo import UsageRepository
from lib.infra.api_errors import BadRequestError, NotFoundError
from lib.infra.async_thread import run_sync_transaction
from lib.material.work_files import local_work_files
from lib.project.asset_derivatives import DerivativeSheetTarget, derivative_artifact_id, split_derivative_artifact_id
from lib.project.project_change_hints import project_change_source
from lib.project.project_manager import get_project_manager
from lib.project.resource_paths import CHARACTER_DERIVATIVE_RESOURCE_TYPE, resource_relative_path
from lib.script.grid.grid_access import ensure_grid_writable
from server.services.currency.artifact_version_restore import (
    is_typed_media_restore_resource,
    is_typed_media_version_restorable,
)
from server.services.currency.typed_media_restore import resolve_media_file, restore_typed_media_resource
from server.services.presentation.presentation_read_model import is_presentation_version_available
from server.services.tasks.derivative_sheet_tasks import point_derivative_at_sheet

router = APIRouter()

# Resource types restorable through this route (API surface policy). Path shapes are delegated to
# lib.project.resource_paths; this route only allows the types that have a post-restore metadata sync branch.
# Restoring grids only swaps back the grid composite file and resets the grid record's split state; it does not
# trigger a split or touch any storyboard image -- grid split is done explicitly by the grid split endpoint.
_RESTORABLE_RESOURCE_TYPES = frozenset(
    {
        "storyboards",
        "videos",
        "audio",
        "characters",
        "scenes",
        "props",
        "products",
        "reference_videos",
        "grids",
        CHARACTER_DERIVATIVE_RESOURCE_TYPE,
    }
)


def get_version_manager(project_name: str) -> VersionManager:
    """Get the project's version manager"""
    project_path = get_project_manager().get_project_path(project_name)
    return VersionManager(project_path)


def _resolve_resource_path(
    resource_type: str,
    resource_id: str,
    project_path: Path,
) -> tuple[Path, str]:
    """Return (current_file_absolute, relative_file_path); raise a domain exception when the resource type is not
    restorable or the ID is out of range.
    """
    if resource_type not in _RESTORABLE_RESOURCE_TYPES:
        raise BadRequestError("unsupported_resource_type", resource_type=resource_type)
    return resolve_media_file(resource_type, resource_id, project_path)


def _sync_grid_record(
    project_path: Path,
    resource_id: str,
    *,
    on_commit: Callable[[], None] | None = None,
    on_miss: Callable[[], None] | None = None,
) -> None:
    """Reset the grid record after restoring the grid composite: the content has been swapped back to a historical
    version, so the old grid split results no longer match the current image.

    Only touches the grid record itself (split_at / failure state), without syncing the script or shots -- grid
    split is done explicitly by the split endpoint; frame_chain is kept as is. Skip when the record is
    missing/corrupt: the composite file was restored successfully, and the record is best-effort.

    Restore itself has no in-flight gate (same as storyboard image restore); for the reset convention see
    ``GridGeneration.mark_composite_replaced``: while generation is in flight the in-flight state is kept, otherwise
    the record would falsely report idle.
    """
    from lib.script.grid.grid_manager import GridManager

    manager = GridManager(project_path)
    manager.update_formal(
        resource_id,
        lambda grid: grid.mark_composite_replaced(),
        on_commit=on_commit,
        on_miss=on_miss,
        ignore_invalid=True,
    )


_RESOURCE_TO_ASSET_TYPE: dict[str, str] = {
    "characters": "character",
    "scenes": "scene",
    "props": "prop",
    "products": "product",
}
# Asset sheets, derivative asset sheets and storyboard images: when restoring to a manual upload record, re-register
# by the uploaded bytes.
_UPLOAD_CLAIMED_RESOURCE_TYPES = frozenset(
    {*_RESOURCE_TO_ASSET_TYPE, CHARACTER_DERIVATIVE_RESOURCE_TYPE, "storyboards"}
)


def _commit_non_typed_restore_claim(
    *,
    resource_type: str,
    resource_id: str,
    file_path: str,
    project_path: Path,
    record: Mapping[str, Any] | None,
    owner_present: bool,
) -> None:
    """Apply the claim half of a non-typed restore inside its metadata locks."""

    if not owner_present:
        if resource_type == "storyboards":
            forget_unbound_storyboard_artifacts(project_path, resource_id)
        elif resource_type == "grids":
            forget_unbound_grid_artifacts(project_path, resource_id)
        else:
            forget_current_resource_artifact(
                project_path,
                resource_type=resource_type,
                resource_id=resource_id,
            )
        return

    if resource_type in _UPLOAD_CLAIMED_RESOURCE_TYPES and (record or {}).get("source") == MANUAL_UPLOAD_VERSION_SOURCE:
        # Restoring to an asset sheet or derivative asset sheet brought in as a finished product (uploaded by the
        # author or applied from the asset library), or to a storyboard image uploaded by the author: the selected
        # record is already this manual upload record, so the planner projects the basis from the uploaded bytes, and
        # forgets it if no projection is possible.
        register_current_resource_artifact(
            project_path,
            resource_type=resource_type,
            resource_id=resource_id,
        )
        return

    try:
        basis = parse_image_version_basis(resource_type, resource_id, record or {})
    except (TypeError, ValueError):
        basis = None
    if basis is None:
        forget_current_resource_artifact(
            project_path,
            resource_type=resource_type,
            resource_id=resource_id,
        )
        return
    register_current_resource_artifact(
        project_path,
        resource_type=resource_type,
        resource_id=resource_id,
        artifact_path=file_path,
        basis=basis,
    )


def _restore_non_typed_version(
    *,
    versions: VersionManager,
    resource_type: str,
    project_name: str,
    resource_id: str,
    version: int,
    current_file: Path,
    file_path: str,
    project_path: Path,
) -> dict[str, Any]:
    """Restore metadata → version bytes/pointer → claim in canonical lock order.

    Asset rename, grid split, formal generation, and typed restore all acquire
    script/file/project locks before the versions lock. Non-typed restore enters
    the same metadata transaction first so none of those paths can form an ABBA
    cycle while their nested rollback scopes remain intact.
    """

    restored: list[dict[str, Any]] = []

    def _restore(*, owner_present: bool) -> None:
        def _commit_claim(record: dict[str, Any]) -> None:
            _commit_non_typed_restore_claim(
                resource_type=resource_type,
                resource_id=resource_id,
                file_path=file_path,
                project_path=project_path,
                record=record,
                owner_present=owner_present,
            )

        restored.append(
            versions.restore_version(
                resource_type=resource_type,
                resource_id=resource_id,
                version=version,
                current_file=current_file,
                on_restore=_commit_claim,
            )
        )

    if resource_type == "storyboards":
        scripts_dir = project_path / "scripts"
        script_names = [path.name for path in sorted(scripts_dir.glob("*.json"))] if scripts_dir.exists() else []
        with project_change_source("webui"):
            get_project_manager().update_scene_asset_across_scripts(
                project_name,
                script_names,
                resource_id,
                "storyboard_image",
                file_path,
                on_commit=lambda: _restore(owner_present=True),
                on_miss=lambda: _restore(owner_present=False),
            )
    elif resource_type == CHARACTER_DERIVATIVE_RESOURCE_TYPE:
        owner_key, derivative_key = split_derivative_artifact_id(resource_id)
        try:
            with project_change_source("webui"):
                point_derivative_at_sheet(
                    project_name=project_name,
                    target=DerivativeSheetTarget(owner_key=owner_key, derivative_key=derivative_key),
                    on_commit=lambda _project_file: _restore(owner_present=True),
                    project_manager=get_project_manager(),
                )
        except KeyError:
            with project_metadata_lock(project_path):
                _restore(owner_present=False)
    elif (asset_type := _RESOURCE_TO_ASSET_TYPE.get(resource_type)) is not None:
        try:
            with project_change_source("webui"):
                get_project_manager()._update_asset_sheet(
                    asset_type,
                    project_name,
                    resource_id,
                    file_path,
                    on_commit=lambda _project_file: _restore(owner_present=True),
                )
        except KeyError:
            with project_metadata_lock(project_path):
                _restore(owner_present=False)
    elif resource_type == "grids":
        _sync_grid_record(
            project_path,
            resource_id,
            on_commit=lambda: _restore(owner_present=True),
            on_miss=lambda: _restore(owner_present=False),
        )
    else:
        with project_metadata_lock(project_path):
            _restore(owner_present=True)

    if len(restored) != 1:
        raise RuntimeError("non-typed restore metadata transaction skipped version selection")
    return restored[0]


@router.get("/projects/{project_name}/versions/{resource_type}/{resource_id}")
async def get_versions(
    project_name: str,
    resource_type: str,
    resource_id: str,
):
    """
    获取资源的所有版本列表

    Args:
        project_name: 项目名称
        resource_type: 资源类型 (storyboards, videos, characters, scenes, props)
        resource_id: 资源 ID
    """
    return await read_resource_versions(project_name, resource_type, resource_id)


@router.get("/projects/{project_name}/versions/character-derivative/{owner_name}/{derivative_name}")
async def get_derivative_versions(
    project_name: str,
    owner_name: str,
    derivative_name: str,
):
    """获取一个角色衍生资产图的版本列表。

    衍生的资源 id 是 ``本体名/衍生名``，塞不进通用版本路由的单段路径参数，故单列两段路径。
    """
    return await read_resource_versions(
        project_name,
        CHARACTER_DERIVATIVE_RESOURCE_TYPE,
        derivative_artifact_id(owner_name, derivative_name),
    )


@router.post("/projects/{project_name}/versions/character-derivative/{owner_name}/{derivative_name}/restore/{version}")
async def restore_derivative_version(
    project_name: str,
    owner_name: str,
    derivative_name: str,
    version: int,
):
    """把一个角色衍生资产图切回指定历史版本。"""
    return await restore_resource_version(
        project_name,
        CHARACTER_DERIVATIVE_RESOURCE_TYPE,
        derivative_artifact_id(owner_name, derivative_name),
        version,
    )


async def read_resource_versions(project_name: str, resource_type: str, resource_id: str) -> dict[str, Any]:
    """Read implementation of the version list. Routes whose resource id is hierarchical (character derivatives) cannot
    use a single-segment path parameter, so they share this function.
    """
    try:

        def _sync():
            vm = get_version_manager(project_name)
            versions_info = vm.get_versions(resource_type, resource_id)
            for record in versions_info.get("versions", []):
                if isinstance(record, dict):
                    record["restorable"] = is_typed_media_version_restorable(resource_type, record)
                    record["presentation_available"] = is_presentation_version_available(resource_type, record)
            return {"resource_type": resource_type, "resource_id": resource_id, **versions_info}

        result = await asyncio.to_thread(_sync)
        await _attach_generations(project_name, resource_type, resource_id, result.get("versions", []))
        return result

    except ValueError as e:
        # Bad requests such as an invalid project name / corrupt versions.json; str(e) may contain paths, log only
        logger.warning("invalid version query request: %s", e)
        raise BadRequestError("request_invalid") from e


async def _attach_generations(
    project_name: str, resource_type: str, resource_id: str, versions: list[dict[str, Any]]
) -> None:
    """Model and cost of each generated version, from the usage ledger; the list still loads when that fails."""
    if not versions:
        return
    try:
        output_path = resource_relative_path(resource_type, resource_id)
        async with async_session_factory() as session:
            calls = await UsageRepository(session).list_successful_calls_for_output(project_name, output_path)
    except Exception:
        logger.warning("failed to read version generation records %s/%s/%s", project_name, resource_type, resource_id, exc_info=True)
        calls = []
    attach_version_generations(versions, calls)


# ==================== 版本还原 ====================


@router.post("/projects/{project_name}/versions/{resource_type}/{resource_id}/restore/{version}")
async def restore_version(
    project_name: str,
    resource_type: str,
    resource_id: str,
    version: int,
):
    """
    切换到指定版本

    会将指定版本复制到当前路径，并把当前版本指针切换到该版本。

    Args:
        project_name: 项目名称
        resource_type: 资源类型
        resource_id: 资源 ID
        version: 要还原的版本号
    """
    return await restore_resource_version(project_name, resource_type, resource_id, version)


async def _locate_version_work_file(
    project_name: str, resource_type: str, resource_id: str, version: int
) -> tuple[Path, str | None]:
    """定位待还原快照，调用方在取回与整个还原期间登记使用。"""

    def _locate() -> tuple[Path, str | None]:
        project_path = get_project_manager().get_project_path(project_name)
        records = get_version_manager(project_name).get_versions(resource_type, resource_id)["versions"]
        record = next((item for item in records if item.get("version") == version), None)
        file = record.get("file") if isinstance(record, dict) else None
        return project_path, file if isinstance(file, str) else None

    return await asyncio.to_thread(_locate)


_SINGLE_REFERENCE_RESOURCES = {"characters": "character", "props": "prop"}


@router.post("/projects/{project_name}/versions/{resource_type}/{resource_id}/reference-image/{version}")
async def restore_version_reference_image(
    project_name: str,
    resource_type: str,
    resource_id: str,
    version: int,
):
    """Make a character's or prop's reference image the one its sheet version ``version`` was made from.

    ``reference``: restored, cleared (the version had none), unchanged, or unavailable (an older version whose
    reference image was replaced before versions kept a copy).
    """
    asset_type = _SINGLE_REFERENCE_RESOURCES.get(resource_type)
    if asset_type is None:
        raise BadRequestError("unsupported_resource_type", resource_type=resource_type)

    def _sync():
        vm = get_version_manager(project_name)
        record = next(
            (r for r in vm.get_versions(resource_type, resource_id).get("versions", []) if r.get("version") == version),
            None,
        )
        if record is None:
            raise NotFoundError("version_not_found", version=version)
        with project_change_source("webui"):
            outcome = restore_reference_image(get_project_manager(), project_name, asset_type, resource_id, record)
        return {"success": True, "reference": outcome}

    try:
        return await run_sync_transaction(_sync)
    except KeyError as e:
        raise NotFoundError(f"{asset_type}_not_found", name=resource_id) from e
    except ValueError as e:
        logger.warning("invalid reference image restore request: %s", e)
        raise BadRequestError("request_invalid") from e


async def restore_resource_version(
    project_name: str,
    resource_type: str,
    resource_id: str,
    version: int,
) -> dict[str, Any]:
    """Implementation of version restore. Routes whose resource id is hierarchical (character derivatives) cannot use a
    single-segment path parameter, so they share this function.
    """
    try:
        if is_typed_media_restore_resource(resource_type):
            vm = await asyncio.to_thread(get_version_manager, project_name)
            with project_change_source("webui"):
                return await restore_typed_media_resource(
                    project_manager=get_project_manager(),
                    versions=vm,
                    project_name=project_name,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    version=version,
                )

        def _sync():
            # Restore is also a grid composite write path (swap back a historical composite + reset the grid record),
            # sharing the admission check with regenerate/split/upload; miss it here and a banned project could bypass
            # via restore.
            if resource_type == "grids":
                ensure_grid_writable(get_project_manager().load_project(project_name))

            vm = get_version_manager(project_name)
            project_path = get_project_manager().get_project_path(project_name)
            current_file, file_path = _resolve_resource_path(resource_type, resource_id, project_path)

            result = _restore_non_typed_version(
                versions=vm,
                resource_type=resource_type,
                project_name=project_name,
                resource_id=resource_id,
                version=version,
                current_file=current_file,
                file_path=file_path,
                project_path=project_path,
            )

            asset_fingerprints: dict[str, int] = {}
            if current_file.exists():
                asset_fingerprints[file_path] = current_file.stat().st_mtime_ns

            return {
                "success": True,
                **result,
                "file_path": file_path,
                "asset_fingerprints": asset_fingerprints,
            }

        targets = []
        if resource_type == CHARACTER_DERIVATIVE_RESOURCE_TYPE:
            owner, derivative = split_derivative_artifact_id(resource_id)
            targets.append(AssetTarget("character", owner, "derivative_image", derivative))
        elif (asset_type := _RESOURCE_TO_ASSET_TYPE.get(resource_type)) is not None:
            targets.append(AssetTarget(asset_type, resource_id, "image"))
        async with idle_asset_write(project_name, *targets):
            project_path, file = await _locate_version_work_file(project_name, resource_type, resource_id, version)
            async with local_work_files(project_path, [file] if file is not None else []):
                return await run_sync_transaction(_sync)

    except ValueError as e:
        # Bad requests such as an invalid project name / out-of-range resource_id; str(e) may contain paths, log only
        logger.warning("invalid version restore request: %s", e)
        raise BadRequestError("request_invalid") from e
