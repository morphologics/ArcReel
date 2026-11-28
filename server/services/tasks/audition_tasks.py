"""Audition pictures (YouReel G27): one picture from the caller's own prompt, reference images, model, ratio and size.

A client that designs an asset elsewhere (YouReel Director's Auditions) tries several pictures before one becomes the
sheet. Each try is its own resource ``auditions/{id}.png`` with its own version history: it never writes the asset's
sheet, its description or the artifact manifest, so nothing in the project is stale or replaced by a try. The call
is recorded like any generation (usage, request snapshot, generation record), so cost and errors stay with it. Making
one the sheet is the client's next step (the sheet upload route).

试镜图（YouReel G27）：按调用方自己的提示词、参考图、模型、画幅与尺寸出一张图。

在别处设计资产的客户端（YouReel Director 的试镜）会先试几张，再选一张作资产图。每次尝试是独立资源
``auditions/{id}.png``，有自己的版本历史：不写资产图、描述与产物清单，项目里不会因尝试而过期或被替换。
调用照常记账（用量、请求快照、生成记录），费用与错误随之保留。选定一张作资产图是客户端的下一步（资产图上传路由）。
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

from lib.db.base import DEFAULT_USER_ID
from lib.generation.generation_queue import ensure_dispatch_provider
from lib.infra.path_safety import PathTraversalError, safe_join
from lib.project.project_manager import get_project_manager
from lib.project.resource_paths import AUDITION_RESOURCE_TYPE
from server.services.tasks.formal_image_commit import get_aspect_ratio
from server.services.tasks.generation_context import ImageLaneRequest, resolve_generation_context

AUDITION_TASK_TYPE = "audition"
#: an audition id: the caller's own name for the try (Director: its picture node), one file-name segment
AUDITION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
#: the most reference images a request may name; the model's own limit trims further at generation
MAX_AUDITION_REFERENCES = 16
_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})


def resolve_audition_references(project_path: Path, paths: list[str]) -> list[Path]:
    """Project-relative reference image paths → files inside the project; ``ValueError`` names the first bad one.

    项目相对的参考图路径 → 项目内的文件；``ValueError`` 指出第一处不成立的路径。"""
    if len(paths) > MAX_AUDITION_REFERENCES:
        raise ValueError(f"at most {MAX_AUDITION_REFERENCES} reference images")
    files: list[Path] = []
    for rel in paths:
        try:
            file = safe_join(project_path, rel, must_exist=True, require_file=True)
        except (PathTraversalError, FileNotFoundError, ValueError) as exc:
            raise ValueError(f"reference image not in the project: {rel}") from exc
        if file.suffix.lower() not in _IMAGE_SUFFIXES:
            raise ValueError(f"reference image is not a picture: {rel}")
        files.append(file)
    return files


async def execute_audition_task(
    project_name: str,
    resource_id: str,
    payload: dict[str, Any],
    *,
    user_id: str = DEFAULT_USER_ID,
    task_id: str | None = None,
    claimed_provider_id: str | None = None,
) -> dict[str, Any]:
    """Generate one audition picture as a new version of ``auditions/{resource_id}.png``.

    生成一张试镜图，作为 ``auditions/{resource_id}.png`` 的新版本。"""
    if not AUDITION_ID.match(resource_id):
        raise ValueError(f"invalid audition id: {resource_id!r}")
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("an audition needs a prompt")

    def _load() -> tuple[dict[str, Any], Path, list[Path]]:
        pm = get_project_manager()
        _project = pm.load_project(project_name)
        _project_path = Path(pm.get_project_path(project_name))
        # checked again here: a reference may have been deleted since the request was queued
        # 此处再查一次：入队之后参考图可能已被删除
        _refs = resolve_audition_references(_project_path, list(payload.get("reference_images") or []))
        return _project, _project_path, _refs

    project, project_path, references = await asyncio.to_thread(_load)
    context = await resolve_generation_context(
        project_name,
        payload,
        project=project,
        project_path=project_path,
        user_id=user_id,
        image=ImageLaneRequest(generation_type="i2i" if references else "t2i"),
    )
    ensure_dispatch_provider(claimed_provider_id, context.image.provider_model.provider_id)

    warnings: list[dict[str, Any]] = []
    limit = context.image.max_reference_images
    if limit and len(references) > limit:
        # the model takes fewer: the first ones go (the caller orders them by importance)
        # 模型收得更少：按调用方给的顺序保留前几张
        warnings.append({"code": "audition_references_trimmed", "params": {"sent": limit, "given": len(references)}})
        references = references[:limit]

    aspect_ratio = str(payload.get("aspect_ratio") or "") or get_aspect_ratio(project, "characters")
    image_size = str(payload.get("image_size") or "") or context.image.resolution
    output_path, version = await context.generator.generate_image_async(
        prompt=prompt,
        resource_type=AUDITION_RESOURCE_TYPE,
        resource_id=resource_id,
        reference_images=references,
        aspect_ratio=aspect_ratio,
        image_size=image_size,
        task_id=task_id,
        source="audition",
    )
    result: dict[str, Any] = {
        "version": version,
        "file_path": output_path.relative_to(project_path).as_posix(),
        "resource_type": AUDITION_RESOURCE_TYPE,
        "resource_id": resource_id,
        "image_size": image_size,
        "aspect_ratio": aspect_ratio,
    }
    # the provider's reported cost, when its definition reads one (extract.cost_usd): kept in the version record
    # 供应商回报的费用（定义里写了 extract.cost_usd 时）：记在版本记录里
    versions = getattr(context.generator, "versions", None)
    record = await asyncio.to_thread(_version_record, versions, resource_id, version) if versions is not None else {}
    if record.get("provider_cost_usd") is not None:
        result["provider_cost_usd"] = record["provider_cost_usd"]
    if warnings:
        result["warnings"] = warnings
    return result


def _version_record(versions: Any, resource_id: str, version: int) -> dict[str, Any]:
    info = versions.get_versions(AUDITION_RESOURCE_TYPE, resource_id)
    return next((item for item in info.get("versions") or [] if item.get("version") == version), {})
