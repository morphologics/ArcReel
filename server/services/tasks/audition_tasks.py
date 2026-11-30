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
from arcreel_market_core.video_backend_contract import DEFAULT_VIDEO_POLL_TIMEOUT_SECONDS
from lib.artifacts.video_visual_provenance import resolve_video_aspect_ratio
from lib.generation.video_request_facts import DEFAULT_PLANNED_DURATION_SECONDS
from lib.project.resource_paths import AUDITION_RESOURCE_TYPE, AUDITION_VIDEO_RESOURCE_TYPE
from server.services.tasks.formal_image_commit import get_aspect_ratio
from server.services.tasks.generation_context import ImageLaneRequest, VideoLaneRequest, resolve_generation_context

AUDITION_TASK_TYPE = "audition"
#: an audition video (YouReel Director): one video try, ``auditions/{id}.mp4``, never a shot's video
AUDITION_VIDEO_TASK_TYPE = "audition_video"
#: an audition id: the caller's own name for the try (Director: its picture node), one file-name segment
AUDITION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
#: the most reference images a request may name; the model's own limit trims further at generation
MAX_AUDITION_REFERENCES = 16
_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})
#: a provider-side media UUID (8-4-4-4-12 hex), e.g. a clip uploaded to Runware's media storage
_MEDIA_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def is_input_video_reference(value: str) -> bool:
    """Whether ``value`` can be an audition video's ``input_video``: a media UUID or an https URL (with a host and no
    whitespace). It is passed to the model as is, so a project path or a data URI is refused."""
    from urllib.parse import urlsplit

    if _MEDIA_UUID.match(value):
        return True
    if any(ch.isspace() for ch in value):
        return False
    parts = urlsplit(value)
    return parts.scheme == "https" and bool(parts.hostname)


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
    versions = getattr(context.generator, "versions", None)
    record = await asyncio.to_thread(_version_record, versions, resource_id, version) if versions is not None else {}
    if record.get("provider_cost_usd") is not None:
        result["provider_cost_usd"] = record["provider_cost_usd"]
    if warnings:
        result["warnings"] = warnings
    return result


def _version_record(
    versions: Any, resource_id: str, version: int, resource_type: str = AUDITION_RESOURCE_TYPE
) -> dict[str, Any]:
    info = versions.get_versions(resource_type, resource_id)
    return next((item for item in info.get("versions") or [] if item.get("version") == version), {})


def resolve_audition_frame(project_path: Path, rel: str | None, name: str) -> Path | None:
    """A project-relative start / end picture of an audition video → its file in the project (None when not given);
    ``ValueError`` when it is outside the project, missing or not a picture."""
    if not rel:
        return None
    try:
        file = safe_join(project_path, rel, must_exist=True, require_file=True)
    except (PathTraversalError, FileNotFoundError, ValueError) as exc:
        raise ValueError(f"{name} not in the project: {rel}") from exc
    if file.suffix.lower() not in _IMAGE_SUFFIXES:
        raise ValueError(f"{name} is not a picture: {rel}")
    return file


def _nearest(allowed: tuple[int, ...], wanted: int) -> int:
    # the closest allowed length; on a tie the shorter one (cheaper)
    return min(allowed, key=lambda value: (abs(value - wanted), value))


async def execute_audition_video_task(
    project_name: str,
    resource_id: str,
    payload: dict[str, Any],
    *,
    user_id: str = DEFAULT_USER_ID,
    task_id: str | None = None,
    claimed_provider_id: str | None = None,
    poll_timeout_seconds: int = DEFAULT_VIDEO_POLL_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Generate one audition video as a new version of ``auditions/{resource_id}.mp4``.

    Like an audition picture: the caller's own prompt, frames and settings; nothing in the project (shot video,
    script, manifest) is written, so nothing becomes stale. No execution checkpoint is kept, so a restart while the
    provider works fails the task (restart_lost / resume_unsupported) instead of resuming it."""
    if not AUDITION_ID.match(resource_id):
        raise ValueError(f"invalid audition id: {resource_id!r}")
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("an audition needs a prompt")

    # a video edit: the clip as a provider-side media reference, passed to the model's definition as is
    input_video = str(payload.get("input_video") or "").strip() or None
    if input_video is not None and not is_input_video_reference(input_video):
        raise ValueError("input_video must be a media UUID or an https URL")

    def _load() -> tuple[dict[str, Any], Path, Path | None, Path | None, list[Path]]:
        pm = get_project_manager()
        _project = pm.load_project(project_name)
        _project_path = Path(pm.get_project_path(project_name))
        # checked again here: a picture may have been deleted since the request was queued
        _start = resolve_audition_frame(_project_path, payload.get("start_image"), "start image")
        _end = resolve_audition_frame(_project_path, payload.get("end_image"), "end image")
        _refs = resolve_audition_references(_project_path, list(payload.get("reference_images") or []))
        return _project, _project_path, _start, _end, _refs

    project, project_path, start_image, end_image, references = await asyncio.to_thread(_load)
    if end_image is not None and start_image is None:
        raise ValueError("an end image needs a start image")
    context = await resolve_generation_context(
        project_name,
        payload,
        project=project,
        project_path=project_path,
        user_id=user_id,
        # i2v with a start picture, r2v with reference pictures only; without either no bucket (text-to-video and
        # edits are checked by the generator's capability gate)
        video=VideoLaneRequest(
            generation_type="i2v" if start_image is not None else ("r2v" if references else None)
        ),
    )
    ensure_dispatch_provider(claimed_provider_id, context.video.provider_model.provider_id)

    warnings: list[dict[str, Any]] = []
    duration = int(payload.get("duration_seconds") or 0) or None
    director_call = payload.get("director_call")
    if director_call is not None:
        from lib.director_hook import allowed_durations, parse_call

        call = parse_call(director_call, media="video")
        allowed = allowed_durations(call)
        wanted = duration or DEFAULT_PLANNED_DURATION_SECONDS
        if allowed and wanted not in allowed:
            # the model takes only these lengths: the closest one
            picked = _nearest(allowed, wanted)
            if duration is not None:
                warnings.append(
                    {"code": "audition_duration_adjusted", "params": {"given": duration, "sent": picked}}
                )
            duration = picked
        if end_image is not None and call.capabilities.get("last_frame") is False:
            # the model has no end-frame slot: the try still runs from the start picture
            warnings.append({"code": "audition_end_image_dropped", "params": {}})
            end_image = None
        limit = call.max_reference_images
        if references and limit and len(references) > limit:
            # the model takes fewer: the most important ones (the request lists them first)
            warnings.append({"code": "audition_references_trimmed", "params": {"sent": limit, "given": len(references)}})
            references = references[:limit]
    duration = duration or DEFAULT_PLANNED_DURATION_SECONDS

    aspect_ratio = str(payload.get("aspect_ratio") or "") or resolve_video_aspect_ratio(project, "videos")
    resolution = str(payload.get("resolution") or "") or context.video.resolution
    extra: dict[str, Any] = {}
    if payload.get("generate_audio") is not None:
        extra["generate_audio"] = bool(payload["generate_audio"])
    if references:
        extra["reference_images"] = references
    if input_video is not None:
        extra["input_video"] = input_video
    output_path, version, _video_ref, _video_uri = await context.generator.generate_video_async(
        prompt=prompt,
        resource_type=AUDITION_VIDEO_RESOURCE_TYPE,
        resource_id=resource_id,
        start_image=start_image,
        end_image=end_image,
        aspect_ratio=aspect_ratio,
        duration_seconds=duration,
        resolution=resolution,
        poll_timeout_seconds=poll_timeout_seconds,
        task_id=task_id,
        formal_output=False,   # an audition never becomes the shot's video
        warnings=warnings,
        source="audition",
        **extra,
    )
    result: dict[str, Any] = {
        "version": version,
        "file_path": output_path.relative_to(project_path).as_posix(),
        "resource_type": AUDITION_VIDEO_RESOURCE_TYPE,
        "resource_id": resource_id,
        "duration_seconds": duration,
        "aspect_ratio": aspect_ratio,
        "resolution": resolution,
    }
    versions = getattr(context.generator, "versions", None)
    record = (
        await asyncio.to_thread(_version_record, versions, resource_id, version, AUDITION_VIDEO_RESOURCE_TYPE)
        if versions is not None
        else {}
    )
    if record.get("provider_cost_usd") is not None:
        result["provider_cost_usd"] = record["provider_cost_usd"]
    if warnings:
        result["warnings"] = warnings
    return result
