"""Project directory shapes written by older code, shared by migration and read-side tests.

For the list of shapes see "Known old shapes" in ``docs/agents/project-migrations.md``. The built directory
stops at the version given by the ``schema_version`` argument; ``advance_project_schema`` advances it step by
step along the migration chain to a given version, simulating an already upgraded installation.
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, Literal

from lib.artifacts.artifact_manifest import (
    ArtifactBasis,
    ArtifactBasisDescriptor,
    ArtifactKey,
    ArtifactManifestEntry,
    ProjectArtifactManifestAdapter,
    compose_video_artifact_basis,
)
from lib.artifacts.artifact_planner import TargetStatePlanner
from lib.artifacts.artifact_version_provenance import IMAGE_ARTIFACT_BASIS_FIELD
from lib.artifacts.version_manager import VERSION_CONTENT_DIGEST, VersionManager
from lib.artifacts.video_artifact_facts import VideoArtifactCurrencyFacts
from lib.artifacts.visual_artifact_provenance import build_storyboard_video_artifact_visual_basis
from lib.project import project_trash
from lib.project.project_migrations.legacy_audio import legacy_prepared_basis
from lib.project.project_migrations.runner import MIGRATORS
from lib.project.source_revision import SourceScope, compute_source_revision
from lib.script.grid.models import GridGeneration, build_frame_chain
from lib.script.script_review import content_fingerprint
from lib.speech.narration_config import TtsSynthesisSettings, tts_group_fields
from lib.speech.speech_artifact_provenance import (
    SelectedMediaEvidence,
    build_video_duration_basis,
    build_video_speech_basis,
)
from lib.speech.speech_composition import admit_script_unit
from lib.speech.speech_presentation import (
    PresentationMedia,
    materialize_speech_presentation,
    presentation_artifact_paths,
)

_LEGACY_SNAPSHOT_TIMESTAMP = "20260302T145652"


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _legacy_video_version_record(
    resource_type: str,
    resource_id: str,
    *,
    version: int = 1,
    prompt: str = "Action: 环顾四周\nCamera_Motion: Pan Right\n",
    duration_seconds: int | str = 4,
) -> dict[str, Any]:
    """An old-style video version record: without any typed source fields."""

    return {
        "version": version,
        "file": f"versions/{resource_type}/{resource_id}_v{version}_{_LEGACY_SNAPSHOT_TIMESTAMP}.mp4",
        "prompt": prompt,
        "created_at": "2026-03-02T14:56:52Z",
        "duration_seconds": duration_seconds,
    }


def _write_legacy_video(project_dir: Path, resource_type: str, resource_id: str, record: dict[str, Any]) -> None:
    content = f"provider-video-{resource_id}".encode()
    current = (
        project_dir
        / resource_type
        / (f"scene_{resource_id}.mp4" if resource_type == "videos" else f"{resource_id}.mp4")
    )
    current.parent.mkdir(parents=True, exist_ok=True)
    current.write_bytes(content)
    snapshot = project_dir / record["file"]
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(content)


def _write_versions(project_dir: Path, buckets: dict[str, dict[str, dict[str, Any]]]) -> None:
    resource_types = (
        "storyboards",
        "end_frames",
        "videos",
        "characters",
        "scenes",
        "props",
        "products",
        "grids",
        "reference_videos",
        "audio",
    )
    data: dict[str, Any] = {resource_type: buckets.get(resource_type, {}) for resource_type in resource_types}
    _write_json(project_dir / "versions" / "versions.json", data)


def write_legacy_storyboard_project(
    root: Path,
    name: str = "legacy-storyboard",
    *,
    schema_version: int = 7,
    unit_ids: tuple[str, ...] = ("E1S1", "E1S2"),
) -> Path:
    """Old project on the narration + storyboard route: storyboard images + videos complete, version records in
    the old shape.
    """

    project_dir = root / name
    project_dir.mkdir(parents=True)
    _write_json(
        project_dir / "project.json",
        {
            "schema_version": schema_version,
            "title": "旧项目",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "source_kind": "novel",
            "source_language": "中文",
            "style": "写实",
            "style_description": "电影感",
            "aspect_ratio": "9:16",
            "grid_storyboard": False,
            "characters": {},
            "scenes": {},
            "props": {},
            "products": {},
            "episodes": [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
        },
    )
    segments = []
    for index, unit_id in enumerate(unit_ids, start=1):
        segments.append(
            {
                "segment_id": unit_id,
                "episode": 1,
                "duration_seconds": 4,
                "novel_text": f"第{index}段旁白。",
                "characters_in_segment": [],
                "scenes": [],
                "props": [],
                "image_prompt": {"scene": f"画面 {index}"},
                "video_prompt": {"action": f"动作 {index}", "camera_motion": "Pan Right"},
                "transition_to_next": "fade" if index == 1 else "cut",
                "generated_assets": {
                    "storyboard_image": f"storyboards/scene_{unit_id}.png",
                    "video_clip": f"videos/scene_{unit_id}.mp4",
                    "status": "completed",
                },
            }
        )
    _write_json(
        project_dir / "scripts" / "episode_1.json",
        {"episode": 1, "title": "第一集", "content_mode": "narration", "segments": segments},
    )
    (project_dir / "source").mkdir()
    (project_dir / "source" / "1-7-0227.txt").write_text("第一段旁白。第二段旁白。", encoding="utf-8")
    drafts = project_dir / "drafts" / "episode_1"
    drafts.mkdir(parents=True)
    draft_name = "step1_segments.md" if schema_version < 10 else "script_plan_segments.md"
    (drafts / draft_name).write_text("# 分段\n\n1. 第一段旁白。\n2. 第二段旁白。\n", encoding="utf-8")
    videos: dict[str, dict[str, Any]] = {}
    for index, unit_id in enumerate(unit_ids):
        (project_dir / "storyboards").mkdir(exist_ok=True)
        (project_dir / "storyboards" / f"scene_{unit_id}.png").write_bytes(f"storyboard-{unit_id}".encode())
        record = _legacy_video_version_record("videos", unit_id, duration_seconds="4" if index == 0 else 4)
        _write_legacy_video(project_dir, "videos", unit_id, record)
        videos[unit_id] = {"current_version": 1, "versions": [record]}
    _write_versions(project_dir, {"videos": videos})
    _mark_asset_inventory_current(project_dir)
    return project_dir


def write_legacy_retired_flash_lite_project(root: Path, *, provider_id: str) -> Path:
    """A schema 16 project still writes the Flash-Lite preview ID in the default and simple-tier text backend fields."""

    project_dir = write_legacy_storyboard_project(
        root,
        name=f"legacy-retired-flash-lite-{provider_id}",
    )
    advance_project_schema(project_dir, to_version=16)
    project_path = project_dir / "project.json"
    project = json.loads(project_path.read_text(encoding="utf-8"))
    retired = f"{provider_id}/gemini-3.1-flash-lite-preview"
    project.update(
        {
            "default_text_backend": retired,
            "text_backend_simple": retired,
            "text_backend_complex": "gemini-aistudio/gemini-3-flash-preview",
        }
    )
    _write_json(project_path, project)
    return project_dir


def write_legacy_retired_model_references_project(root: Path) -> Path:
    """schema 17 项目的图片字段引用已改名的 Gemini 图片 preview ID，视频字段引用已下线而没有后继的模型。

    ``model_settings`` 按旧 ID 存了分辨率；其中一个后继 ID 下另有设置。
    """

    project_dir = write_legacy_storyboard_project(root, name="legacy-retired-model-references")
    advance_project_schema(project_dir, to_version=17)
    project_path = project_dir / "project.json"
    project = json.loads(project_path.read_text(encoding="utf-8"))
    project.update(
        {
            "default_image_backend": "gemini-aistudio/gemini-3.1-flash-image-preview",
            "image_provider_i2i": "gemini-vertex/gemini-3-pro-image-preview",
            "video_backend": "openai/sora-2",
            "model_settings": {
                "gemini-aistudio/gemini-3.1-flash-image-preview": {"resolution": "4K"},
                "gemini-vertex/gemini-3-pro-image-preview": {"resolution": "2K"},
                "gemini-vertex/gemini-3-pro-image": {"resolution": "1K"},
            },
        }
    )
    _write_json(project_path, project)
    return project_dir


def write_legacy_bare_provider_project(root: Path, *, schema_version: int = 19) -> Path:
    """项目模型字段只写了内置供应商、没写模型（升级前运行时按目录默认模型补全）。

    视频默认写裸 ``ark``，图片文生图桶是缺模型的脏值 ``openai/``，复杂档文本写裸 ``grok``；视频参考生桶写
    没有视频推荐的 ``openai``，配音写自定义供应商的裸 id，图片默认是完整的 ``provider/model``。
    """

    project_dir = write_legacy_storyboard_project(root, name=f"legacy-bare-provider-v{schema_version}")
    if schema_version > 7:
        advance_project_schema(project_dir, to_version=schema_version)
    project_path = project_dir / "project.json"
    project = json.loads(project_path.read_text(encoding="utf-8"))
    project.update(
        {
            "video_backend": "ark",
            "image_provider_t2i": "openai/",
            "text_backend_complex": " grok ",
            "video_provider_r2v": "openai",
            "audio_backend": "custom-3",
            "default_image_backend": "openai/gpt-image-2",
        }
    )
    _write_json(project_path, project)
    return project_dir


def write_legacy_timeline_agent_turn_project(root: Path) -> Path:
    """Edit timeline revisions of a schema 17 project still carry the Agent turn field (one revision each for
    create and edit).
    """

    project_dir = write_legacy_storyboard_project(root, name="legacy-timeline-agent-turn")
    advance_project_schema(project_dir, to_version=17)
    clip = {"id": "c1", "unit_id": "E1S1", "source_volume": 1.0}
    _write_json(
        project_dir / "edit_timelines" / "episode_1" / "tl-0000abcd.json",
        {
            "schema_version": 1,
            "id": "tl-0000abcd",
            "episode": 1,
            "name": "初剪",
            "created_at": "2026-09-01T00:00:00Z",
            "next_clip_number": 2,
            "revisions": [
                {
                    "number": 1,
                    "author": {"kind": "arcreel_agent"},
                    "summary": "按脚本新建",
                    "agent_turn": "user-entry-1",
                    "created_at": "2026-09-01T00:00:00Z",
                    "content": {"clips": [clip]},
                },
                {
                    "number": 2,
                    "parent": 1,
                    "author": {"kind": "creator", "user_id": "u1"},
                    "summary": "调整音量",
                    "agent_turn": None,
                    "created_at": "2026-09-02T00:00:00Z",
                    "content": {"clips": [{**clip, "source_volume": 0.6}]},
                    "changed_clip_ids": ["c1"],
                },
            ],
        },
    )
    return project_dir


def write_legacy_item_id_reuse_project(root: Path, name: str = "legacy-item-id-reuse") -> Path:
    """Schema 18 project: new entries only avoid IDs existing in the script, while deleted entries left larger IDs
    elsewhere.

    The script has E1S1, E1S2; the deleted E1S5 survives only in version history, E1S7 is in a project trash
    deletion record, and an edit timeline clip still references the deleted E1S9. Before the upgrade, appending
    at the end of the script would take E1S3, inheriting the history of these old IDs.
    """

    project_dir = write_legacy_storyboard_project(root, name=name)
    advance_project_schema(project_dir, to_version=18)
    removed_image = project_dir / "storyboards" / "scene_E1S5.png"
    removed_image.write_bytes(b"removed-E1S5")
    VersionManager(project_dir).add_version("storyboards", "E1S5", "删掉的分镜", source_file=removed_image)
    removed_image.unlink()
    trashed_audio = project_dir / "audio" / "segment_E1S7.wav"
    trashed_audio.parent.mkdir(parents=True, exist_ok=True)
    trashed_audio.write_bytes(b"removed-E1S7")
    project_trash.record_deletion(
        project_dir,
        {"kind": "script_entry", "id": "E1S7", "episode": 1, "script_file": "episode_1.json", "item_kind": "segments"},
        ["audio/segment_E1S7.wav"],
    )
    _write_json(
        project_dir / "edit_timelines" / "episode_1" / "tl-00000e19.json",
        {
            "schema_version": 1,
            "id": "tl-00000e19",
            "episode": 1,
            "name": "初剪",
            "created_at": "2026-09-01T00:00:00Z",
            "next_clip_number": 3,
            "revisions": [
                {
                    "number": 1,
                    "author": {"kind": "creator", "user_id": "u1"},
                    "summary": "按脚本新建",
                    "created_at": "2026-09-01T00:00:00Z",
                    "content": {
                        "clips": [
                            {"id": "c1", "unit_id": "E1S1", "source_volume": 1.0},
                            {"id": "c2", "unit_id": "E1S9", "source_volume": 1.0},
                        ]
                    },
                }
            ],
        },
    )
    return project_dir


def write_legacy_episode_id_remnants_project(
    root: Path,
    name: str = "legacy-episode-id-remnants",
    *,
    schema_version: int = 7,
    record_remnant: Literal["version_history", "grid"] | None = None,
    asset_named_like_an_item: bool = False,
) -> Path:
    """A project from when episode numbers were still "ledger max + 1": the ledger has only episode 1 left, and
    larger episode numbers survive only as leftovers on disk.

    Reset and replanning used to roll back and reuse episode numbers; episodes cleared from the ledger left draft
    directories (``drafts/episode_5/``), source backups (``source/_episode_6.txt.bak``) and media files
    (``videos/scene_E8S01.mp4``).
    ``asset_named_like_an_item`` also adds a character whose name looks like an entry ID
    (``E12345678901234567A1``): the sheet, version snapshots and version history all carry that name.
    """

    project_dir = write_legacy_storyboard_project(root, name, schema_version=schema_version)
    (project_dir / "drafts" / "episode_5").mkdir(parents=True)
    (project_dir / "drafts" / "episode_5" / "notes.txt").write_text("旧草稿", encoding="utf-8")
    (project_dir / "source" / "_episode_6.txt.bak").write_text("旧集原文", encoding="utf-8")
    (project_dir / "videos" / "scene_E8S01.mp4").write_bytes(b"orphan-video")
    if record_remnant == "version_history":
        versions_file = project_dir / "versions" / "versions.json"
        versions = json.loads(versions_file.read_text(encoding="utf-8")) if versions_file.exists() else {}
        versions.setdefault("videos", {})["E41S01"] = {"current_version": 1, "versions": []}
        _write_json(versions_file, versions)
    elif record_remnant == "grid":
        _write_json(project_dir / "grids" / "grid_old.json", {"episode": 41, "scene_ids": ["E41S01"]})
    if asset_named_like_an_item:
        asset = "E12345678901234567A1"
        snapshot = f"versions/characters/{asset}_v1_20250101T000000.png"
        (project_dir / "characters").mkdir(exist_ok=True)
        (project_dir / "characters" / f"{asset}.png").write_bytes(b"asset-sheet")
        (project_dir / "versions" / "characters").mkdir(parents=True, exist_ok=True)
        (project_dir / snapshot).write_bytes(b"asset-sheet")
        versions_file = project_dir / "versions" / "versions.json"
        versions = json.loads(versions_file.read_text(encoding="utf-8")) if versions_file.exists() else {}
        versions.setdefault("characters", {})[asset] = {
            "current_version": 1,
            "versions": [{"version": 1, "file": snapshot, "created_at": "2025-01-01T00:00:00"}],
        }
        _write_json(versions_file, versions)
    return project_dir


LEGACY_CHAPTER_TEN = "第十章开头。第十章中段。第十章结尾。"
LEGACY_CHAPTER_TWO = "第二章全文。"


def write_legacy_episode_sources_project(
    root: Path,
    name: str = "legacy-episode-sources",
    *,
    schema_version: int = 15,
    pre_split: bool = False,
    legacy_split: bool = False,
    edited_outside: bool = False,
    content_mode: str = "narration",
    source_kind: str = "novel",
) -> Path:
    """A project whose whole source is determined by sorting ``source/`` file names, and whose episode files without
    ledger entries are registered at read time.

    ``content_mode`` and the project-level ``source_kind`` are written into ``project.json`` as is (the source
    file type shape of schema <= 15).

    Default shape: ``<chapter 10>.txt`` sorts before ``<chapter 2>.txt`` by file name, the ledger cuts two
    episodes, ``planning_cursor`` stops in the middle of ``<chapter 10>.txt``, and there is also an
    ``episode_7.txt`` with no ledger entry. With ``pre_split=True``, ``source/`` has only ``episode_1.txt`` /
    ``episode_2.txt`` split by the user, and the ledger is empty.

    ``legacy_split=True``: two episodes cut by the old split flow; the ledger entries have no ``source_range``,
    no source fingerprint and no cursor, and ``source/`` keeps ``_remaining.txt``; there is also an episode 3
    entry with no episode file. ``edited_outside=True``: ``<chapter 10>.txt`` was changed outside the service
    after its fingerprint was recorded.
    """

    project_dir = root / name
    source_dir = project_dir / "source"
    source_dir.mkdir(parents=True)
    project: dict[str, Any] = {
        "schema_version": schema_version,
        "title": "旧分集项目",
        "content_mode": content_mode,
        "generation_mode": "storyboard",
        "source_kind": source_kind,
        "source_language": "zh",
        "style": "写实",
        "aspect_ratio": "9:16",
        "characters": {},
        "scenes": {},
        "props": {},
        "products": {},
        "episodes": [],
    }
    if pre_split:
        (source_dir / "episode_1.txt").write_text("用户拆好的第一集。", encoding="utf-8")
        (source_dir / "episode_2.txt").write_text("用户拆好的第二集。", encoding="utf-8")
    else:
        (source_dir / "第10章.txt").write_text(LEGACY_CHAPTER_TEN, encoding="utf-8")
        (source_dir / "第2章.txt").write_text(LEGACY_CHAPTER_TWO, encoding="utf-8")
        first_end = LEGACY_CHAPTER_TEN.index("第十章中段")
        second_end = LEGACY_CHAPTER_TEN.index("第十章结尾")
        ranges = [(1, 0, first_end), (2, first_end, second_end)]
        for episode, start, end in ranges:
            (source_dir / f"episode_{episode}.txt").write_text(LEGACY_CHAPTER_TEN[start:end], encoding="utf-8")
            entry: dict[str, Any] = {
                "episode": episode,
                "title": f"第{episode}集",
                "script_file": f"scripts/episode_{episode}.json",
                "ledger_status": "planned",
            }
            if not legacy_split:
                entry["source_range"] = {"source_file": "source/第10章.txt", "start": start, "end": end}
            project["episodes"].append(entry)
        (source_dir / "episode_7.txt").write_text("另放进来的一集。", encoding="utf-8")
        if legacy_split:
            (source_dir / "_remaining.txt").write_text(LEGACY_CHAPTER_TEN[second_end:], encoding="utf-8")
            project["episodes"].append(
                {"episode": 3, "title": "第3集", "script_file": "scripts/episode_3.json", "ledger_status": "planned"}
            )
        else:
            project["planning_cursor"] = {"source_file": "source/第10章.txt", "offset": second_end}
            project["source_fingerprints"] = {
                "source/第10章.txt": hashlib.sha256(LEGACY_CHAPTER_TEN.encode("utf-8")).hexdigest()
            }
        if edited_outside:
            (source_dir / "第10章.txt").write_text(f"{LEGACY_CHAPTER_TEN}补写的一句。", encoding="utf-8")
    _write_json(project_dir / "project.json", project)
    return project_dir


def write_legacy_tts_narration_project(
    root: Path,
    name: str = "legacy-tts-narration",
    *,
    settings: tuple[TtsSynthesisSettings, ...] = (
        TtsSynthesisSettings("dashscope", "qwen3-tts-flash", "Cherry", None),
        TtsSynthesisSettings("dashscope", "qwen3-tts-flash", "Ethan", 1.2),
    ),
    raised_video_duration_seconds: int | None = None,
) -> Path:
    """Adds narration audio on top of ``write_legacy_storyboard_project``: one selected audio version per shot, with
    full TTS settings.

    ``project.json`` follows the old rule: no narration delivery mode, the audio backend is a bare provider, and
    voice and speech rate are "left empty to follow the global default".
    The i-th shot's narration is synthesized with ``settings[i]``, and ``created_at`` increases in shot order.
    When ``raised_video_duration_seconds`` is set, it stops at schema 13, the video request is raised a tier by
    the narration lower bound, and the planned duration is still 4 seconds.
    """

    unit_ids = tuple(f"E1S{index}" for index in range(1, len(settings) + 1))
    project_dir = write_legacy_storyboard_project(root, name, unit_ids=unit_ids)
    project_path = project_dir / "project.json"
    project = json.loads(project_path.read_text(encoding="utf-8"))
    project["audio_backend"] = "dashscope"
    _write_json(project_path, project)
    script_path = project_dir / "scripts" / "episode_1.json"
    script = json.loads(script_path.read_text(encoding="utf-8"))
    versions = VersionManager(project_dir)
    for index, (segment, synthesis) in enumerate(zip(script["segments"], settings, strict=True), start=1):
        unit_id = segment["segment_id"]
        audio_path = f"audio/segment_{unit_id}.wav"
        segment["generated_assets"]["narration_audio"] = audio_path
        speech = {key: value for key, value in segment.items() if key != "transition_to_next"}
        basis = ArtifactBasisDescriptor.from_basis(
            legacy_prepared_basis(admit_script_unit("segments", speech).preparation, synthesis)
        )
        audio = project_dir / audio_path
        audio.parent.mkdir(exist_ok=True)
        audio.write_bytes(f"tts-{unit_id}".encode())
        versions.add_version(
            "audio",
            unit_id,
            segment["novel_text"],
            source_file=audio,
            artifact_episode=1,
            artifact_audio_basis=basis.to_dict(),
            execution_script_file="episode_1.json",
            tts_actual_duration_seconds=3.0,
            tts_provider_id=synthesis.provider_id,
            tts_model_id=synthesis.model_id,
            tts_voice=synthesis.voice,
            tts_speed=synthesis.speed,
            tts_basis_digest=basis.digest,
        )
        metadata_path = project_dir / "versions" / "versions.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["audio"][unit_id]["versions"][-1]["created_at"] = f"2026-04-0{index}T10:00:00Z"
        # Version records from 0.33 and earlier have no content fingerprint (backfilled by v17->v18).
        metadata["audio"][unit_id]["versions"][-1].pop(VERSION_CONTENT_DIGEST)
        _write_json(metadata_path, metadata)
    _write_json(script_path, script)
    if raised_video_duration_seconds is not None:
        advance_project_schema(project_dir, to_version=13)
        project = json.loads(project_path.read_bytes())
        project.update(tts_group_fields(settings[-1]))
        _write_json(project_path, project)
        metadata_path = project_dir / "versions" / "versions.json"
        metadata = json.loads(metadata_path.read_bytes())
        adapter = ProjectArtifactManifestAdapter(project_dir)
        for unit_id in unit_ids:
            metadata["audio"][unit_id]["versions"][0]["tts_actual_duration_seconds"] = (
                raised_video_duration_seconds - 2.0
            )
            record = metadata["videos"][unit_id]["versions"][0]
            facts = VideoArtifactCurrencyFacts.from_dict(record["artifact_video_currency"])
            duration = build_video_duration_basis(raised_video_duration_seconds)
            facts = replace(
                facts,
                request_duration_seconds=raised_video_duration_seconds,
                duration_tiers=(4, raised_video_duration_seconds),
                duration_basis=duration,
                video_basis=compose_video_artifact_basis(
                    visual=facts.visual_basis, speech=facts.speech_basis, duration=duration
                ),
            )
            record.update(
                artifact_video_currency=facts.to_dict(),
                execution_checkpoint_schema_version=3,
                execution_duration_seconds=raised_video_duration_seconds,
                duration_seconds=raised_video_duration_seconds,
                execution_narration={"delivery": "use_tts"},
            )
            adapter.put_entry(
                ArtifactKey.episode_video(1, unit_id),
                ArtifactManifestEntry(f"videos/scene_{unit_id}.mp4", facts.video_basis.digest),
            )
        _write_json(metadata_path, metadata)
    return project_dir


def write_legacy_unregistrable_asset_sheet_project(root: Path, *, missing_product_reference: bool = False) -> Path:
    """Old sheets with a missing original image, an empty description, and derivatives depending on an
    unregistrable base look.
    """

    project_dir = write_legacy_storyboard_project(root, "legacy-asset-sheet-unregistrable-input")
    project_path = project_dir / "project.json"
    project = json.loads(project_path.read_text(encoding="utf-8"))
    project["characters"] = {
        "张三": {
            "description": "主角",
            "reference_image": "characters/refs/张三.png",
            "character_sheet": "characters/张三.png",
            "derivatives": {
                "劲装": {"description": "换上劲装", "character_sheet": "characters/derivatives/张三/劲装.png"}
            },
        },
        "李四": {
            "description": "配角",
            "character_sheet": "characters/李四.png",
            "derivatives": {
                "便装": {"description": "换上便装", "character_sheet": "characters/derivatives/李四/便装.png"}
            },
        },
    }
    project["scenes"] = {"祠堂": {"description": "", "scene_sheet": "scenes/祠堂.png"}}
    for relative in (
        "characters/张三.png",
        "characters/derivatives/张三/劲装.png",
        "characters/李四.png",
        "characters/derivatives/李四/便装.png",
        "scenes/祠堂.png",
    ):
        (project_dir / relative).parent.mkdir(parents=True, exist_ok=True)
        (project_dir / relative).write_bytes(f"sheet-{relative}".encode())
    if missing_product_reference:
        project["characters"]["张三"].pop("reference_image")
        project["products"]["茶"] = {
            "description": "冷泡茶",
            "product_sheet": "products/茶.png",
            "reference_images": ["products/refs/茶_1.png"],
        }
        (project_dir / "products").mkdir()
        (project_dir / "products/茶.png").write_bytes(b"tea sheet")
    revision = compute_source_revision(project_dir, project, SourceScope(kind="all")).revision
    project["workflow"] = {"asset_inventory": {"scope": {"kind": "all", "files": []}, "source_revision": revision}}
    _write_json(project_path, project)
    return project_dir


def write_legacy_reference_video_project(
    root: Path,
    name: str = "legacy-reference",
    *,
    schema_version: int = 7,
    unit_ids: tuple[str, ...] = ("E1U01", "E1U02"),
    with_legacy_audio: bool = False,
    style: str = "写实",
    style_description: str = "电影感",
    split_unit_text: bool = False,
) -> Path:
    """Old project on the drama + reference_video route: video units output directly, version records in the old
    shape.
    """

    project_dir = root / name
    project_dir.mkdir(parents=True)
    _write_json(
        project_dir / "project.json",
        {
            "schema_version": schema_version,
            "title": "旧参考生视频项目",
            "content_mode": "drama",
            "generation_mode": "reference_video",
            "source_kind": "novel",
            "source_language": "中文",
            "style": style,
            "style_description": style_description,
            "aspect_ratio": "9:16",
            "default_duration": 8,
            "characters": {},
            "scenes": {},
            "props": {},
            "products": {},
            "episodes": [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
        },
    )
    units = []
    for index, unit_id in enumerate(unit_ids, start=1):
        assets: dict[str, Any] = {"video_clip": f"reference_videos/{unit_id}.mp4", "status": "completed"}
        if with_legacy_audio:
            assets["narration_audio"] = f"audio/segment_{unit_id}.wav"
        units.append(
            {
                "unit_id": unit_id,
                "duration_seconds": 8,
                "text": f"第{index}个单元的画面描述。",
                "transition_to_next": "dissolve" if index == 1 else "cut",
                "generated_assets": assets,
            }
        )
    if split_unit_text:
        for unit in units:
            text = unit.pop("text")
            unit["shots"] = [{"shot_id": f"{unit['unit_id']}S1", "text": text}]
            unit["references"] = []
    _write_json(
        project_dir / "scripts" / "episode_1.json",
        {"episode": 1, "title": "第一集", "content_mode": "drama", "video_units": units},
    )
    (project_dir / "source").mkdir()
    (project_dir / "source" / "原著.txt").write_text("原著正文。", encoding="utf-8")
    drafts = project_dir / "drafts" / "episode_1"
    drafts.mkdir(parents=True)
    draft_name = "step1_reference_units.md" if schema_version < 10 else "script_plan_reference_units.md"
    (drafts / draft_name).write_text("# 单元\n\n1. 第一个单元。\n2. 第二个单元。\n", encoding="utf-8")
    videos: dict[str, dict[str, Any]] = {}
    audio: dict[str, dict[str, Any]] = {}
    for unit_id in unit_ids:
        record = _legacy_video_version_record("reference_videos", unit_id, duration_seconds=8)
        _write_legacy_video(project_dir, "reference_videos", unit_id, record)
        videos[unit_id] = {"current_version": 1, "versions": [record]}
        if with_legacy_audio:
            wav = project_dir / "audio" / f"segment_{unit_id}.wav"
            wav.parent.mkdir(parents=True, exist_ok=True)
            wav.write_bytes(f"tts-{unit_id}".encode())
            snapshot_rel = f"versions/audio/{unit_id}_v1_{_LEGACY_SNAPSHOT_TIMESTAMP}.wav"
            snapshot = project_dir / snapshot_rel
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            snapshot.write_bytes(wav.read_bytes())
            audio[unit_id] = {
                "current_version": 1,
                "versions": [
                    {
                        "version": 1,
                        "file": snapshot_rel,
                        "prompt": "旁白",
                        "created_at": "2026-03-02T14:56:52Z",
                    }
                ],
            }
    _write_versions(project_dir, {"reference_videos": videos, "audio": audio})
    _mark_asset_inventory_current(project_dir)
    return project_dir


def write_legacy_ad_reference_video_project(root: Path, *, converted: bool = False) -> Path:
    """Old shot index of a schema 6 ad, or the interrupted shape where shots were converted but the project version
    was not yet committed.
    """

    project_dir = write_legacy_reference_video_project(root, schema_version=6)
    project_path = project_dir / "project.json"
    project = json.loads(project_path.read_bytes())
    project["content_mode"] = "ad"
    project["target_duration"] = 16
    project.pop("default_duration")
    _write_json(project_path, project)
    script_path = project_dir / "scripts" / "episode_1.json"
    script = json.loads(script_path.read_bytes())
    script["content_mode"] = "ad"
    units = script.pop("video_units")
    script["duration_seconds"] = 16
    if converted:
        script["video_units"] = [
            {**unit, "text": f"镜头{index}；缓慢转动", "note": None} for index, unit in enumerate(units, start=1)
        ]
    else:
        script["shots"] = [
            {
                "shot_id": f"E1S{index}",
                "duration_seconds": 8,
                "image_prompt": {"scene": f"镜头{index}"},
                "video_prompt": {"action": "缓慢转动"},
                "transition_to_next": unit["transition_to_next"],
            }
            for index, unit in enumerate(units, start=1)
        ]
        script["reference_units"] = [
            {
                "unit_id": unit["unit_id"],
                "shot_ids": [f"E1S{index}"],
                "generated_assets": unit["generated_assets"],
            }
            for index, unit in enumerate(units, start=1)
        ]
    _write_json(script_path, script)
    return project_dir


def write_legacy_style_project(
    root: Path,
    name: str = "legacy-style",
    *,
    schema_version: int = 7,
    style: str = "画风：写实电影感",
    style_description: str = "淡彩",
    style_template_id: str | None = None,
) -> Path:
    """An old project whose style value is still in the legacy shape: sheets, grids and single storyboard images
    are complete, with all four kinds of visual basis present.

    ``style`` takes a value with the "art style:" prefix or a short label like ``Photographic``; when
    ``style_template_id`` is None the field is not written, which is exactly the precondition for short-label
    resolution. Grids and single storyboard images exist together because the style value is normalized in only
    two kinds of basis, and both sides must be assertable.
    """

    project_dir = root / name
    project_dir.mkdir(parents=True)
    project: dict[str, Any] = {
        "schema_version": schema_version,
        "title": "旧风格项目",
        "content_mode": "narration",
        "generation_mode": "storyboard",
        "source_kind": "novel",
        "source_language": "中文",
        "style": style,
        "style_description": style_description,
        "aspect_ratio": "9:16",
        "grid_storyboard": True,
        "characters": {"阿离": {"description": "银发旅人", "character_sheet": "characters/阿离.png"}},
        "scenes": {"雨巷": {"description": "湿漉石板路", "scene_sheet": "scenes/雨巷.png"}},
        "props": {},
        "products": {},
        "episodes": [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
    }
    if style_template_id is not None:
        project["style_template_id"] = style_template_id
    _write_json(project_dir / "project.json", project)

    grid_id = "grid_123456789abc"
    grid_members = ("E1S01", "E1S02")
    segments: list[dict[str, Any]] = [
        {
            "segment_id": resource_id,
            "episode": 1,
            "duration_seconds": 4,
            "novel_text": f"{resource_id} 的旁白。",
            "characters_in_segment": [],
            "scenes": [],
            "props": [],
            "image_prompt": {"scene": f"{resource_id} 的画面", "composition": {"shot_type": "Medium Shot"}},
            "video_prompt": {"action": f"{resource_id} 的动作"},
            "transition_to_next": "cut",
            "generated_assets": {
                "storyboard_image": f"storyboards/scene_{resource_id}.png",
                "grid_id": grid_id,
                "grid_cell_index": index,
            },
        }
        for index, resource_id in enumerate(grid_members)
    ]
    segments.append(
        {
            "segment_id": "E1S03",
            "episode": 1,
            "duration_seconds": 4,
            "novel_text": "第三段旁白。",
            "segment_break": True,
            "characters_in_segment": [],
            "scenes": [],
            "props": [],
            "image_prompt": {
                "scene": "巷口回望",
                "composition": {"shot_type": "Wide Shot", "lighting": "夜色", "ambiance": "清冷"},
            },
            "video_prompt": {"action": "回望"},
            "transition_to_next": "fade",
            "generated_assets": {"storyboard_image": "storyboards/scene_E1S03.png", "status": "completed"},
        }
    )
    _write_json(
        project_dir / "scripts" / "episode_1.json",
        {"episode": 1, "title": "第一集", "content_mode": "narration", "segments": segments},
    )
    _write_json(
        project_dir / "drafts" / "episode_1" / "script_plan_segments.json", {"segments": [{"novel_text": "雨夜"}]}
    )
    (project_dir / "source").mkdir()
    (project_dir / "source" / "episode_1.txt").write_text("雨夜", encoding="utf-8")

    grid = GridGeneration(
        id=grid_id,
        episode=1,
        script_file="episode_1.json",
        scene_ids=list(grid_members),
        grid_image_path=f"grids/{grid_id}.png",
        rows=2,
        cols=2,
        cell_count=4,
        frame_chain=build_frame_chain(list(grid_members), 2, 2),
        status="completed",
        prompt="grid",
        provider="provider",
        model="model",
        grid_size="grid_4",
        created_at="2026-01-01T00:00:00Z",
        split_at="2026-01-01T00:01:00Z",
        video_aspect_ratio="9:16",
    )
    _write_json(project_dir / "grids" / f"{grid.id}.json", grid.to_dict())
    (project_dir / "grids" / f"{grid.id}.png").write_bytes(b"composite")
    (project_dir / "storyboards").mkdir()
    for resource_id in (*grid_members, "E1S03"):
        (project_dir / "storyboards" / f"scene_{resource_id}.png").write_bytes(resource_id.encode())
    (project_dir / "characters").mkdir()
    (project_dir / "characters" / "阿离.png").write_bytes(b"character-sheet")
    (project_dir / "scenes").mkdir()
    (project_dir / "scenes" / "雨巷.png").write_bytes(b"scene-sheet")
    _write_versions(project_dir, {})
    _mark_asset_inventory_current(project_dir)
    return project_dir


def write_legacy_named_reference_bases_project(root: Path, name: str = "legacy-named-references") -> Path:
    """Schema 18 project: the bases of storyboard images, grids and split-cell shots record asset names (not
    recorded from v19).

    On top of :func:`write_legacy_style_project`, make all three cell shots reference the character
    "A-Li", pointing at it with ``@[...]`` in the frame description, and the grid record freezes the same
    character sheet; advance along the migration chain to v18, and the manifest registers by the name-recording
    rule of that time. Then, by the v18 rule, write one selected version record (frozen basis) for the grid and
    E1S03, and two versions for E1S01, with version 2 selected.
    """

    project_dir = write_legacy_style_project(root, name, style="写实电影感")
    script_path = project_dir / "scripts" / "episode_1.json"
    script = json.loads(script_path.read_text(encoding="utf-8"))
    for segment in script["segments"]:
        segment["characters_in_segment"] = ["阿离"]
        segment["image_prompt"]["scene"] = f"@[阿离]站在{segment['segment_id']}的雨巷里"
    _write_json(script_path, script)
    grid_path = next((project_dir / "grids").glob("grid_*.json"))
    grid = json.loads(grid_path.read_text(encoding="utf-8"))
    grid["reference_images"] = [{"path": "characters/阿离.png", "name": "阿离", "ref_type": "character"}]
    _write_json(grid_path, grid)
    advance_project_schema(project_dir, to_version=18)

    project_bytes = (project_dir / "project.json").read_bytes()
    planner = TargetStatePlanner(project_dir, project_bytes=project_bytes)
    planner.plan()
    versions_path = project_dir / "versions" / "versions.json"
    versions = json.loads(versions_path.read_text(encoding="utf-8"))
    for bucket, resource_id, key, source in (
        ("grids", grid["id"], ArtifactKey.episode_grid(1, grid["id"]), f"grids/{grid['id']}.png"),
        ("storyboards", "E1S03", ArtifactKey.episode_storyboard(1, "E1S03"), "storyboards/scene_E1S03.png"),
        ("storyboards", "E1S01", ArtifactKey.episode_storyboard(1, "E1S01"), "storyboards/scene_E1S01.png"),
    ):
        records = []
        for version in range(1, 3 if resource_id == "E1S01" else 2):
            snapshot = f"versions/{bucket}/{resource_id}_v{version}_20260101T000000.png"
            (project_dir / snapshot).parent.mkdir(parents=True, exist_ok=True)
            (project_dir / snapshot).write_bytes((project_dir / source).read_bytes())
            records.append(
                {
                    "version": version,
                    "file": snapshot,
                    "prompt": resource_id,
                    "created_at": f"2026-01-0{version}T00:00:00Z",
                    IMAGE_ARTIFACT_BASIS_FIELD: planner.bases[key].to_evidence_dict(),
                }
            )
        versions[bucket][resource_id] = {"current_version": len(records), "versions": records}
    _write_json(versions_path, versions)
    return project_dir


ScriptPlanVariantName = Literal["drama", "narration", "reference_video"]

#: Retired entry fingerprint and episode fingerprint: the sample only requires the fields to be present; the
#: values do not matter.
_LEGACY_ENTRY_REVISION = "sha256-legacy-entry-revision"
_LEGACY_SCRIPT_REVISION = "sha256-legacy-script-revision"


def _legacy_plan_entry(variant: ScriptPlanVariantName, episode: int, index: int) -> dict[str, Any]:
    if variant == "reference_video":
        return {
            "unit_id": f"E{episode}U{index:02d}",
            "text": f"第{episode}集第{index}个单元的画面。",
            "duration_seconds": 8,
            "source_text": f"第{episode}集第{index}段原文。",
        }
    if variant == "narration":
        return {
            "segment_id": f"E{episode}S{index:02d}",
            "novel_text": f"第{episode}集第{index}段旁白。",
            "duration_seconds": 4,
            "segment_break": False,
            "characters_in_segment": [],
            "scenes": [],
            "props": [],
        }
    return {
        "scene_id": f"E{episode}S{index:02d}",
        "duration_seconds": 8,
        "segment_break": False,
        "characters_in_scene": [],
        "scenes": [],
        "props": [],
        "scene_description": f"第{episode}集第{index}镜的视觉改编。",
        "utterances": [{"kind": "voiceover", "speaker": None, "text": f"第{episode}集第{index}句旁白。"}],
        "source_text": f"第{episode}集第{index}段原文。",
    }


def _legacy_script_entry(
    variant: ScriptPlanVariantName, plan_entry: dict[str, Any], *, authored: bool, with_revisions: bool
) -> dict[str, Any]:
    """One entry in an existing final script: ``authored=False`` is the old shape where both sides of the visual
    layer are empty and there is no pending-authoring marker.
    """

    entry = dict(plan_entry)
    if variant == "reference_video":
        # Old reference units carry no source text.
        entry.pop("source_text")
    else:
        if variant == "drama":
            # Old drama shots carry no visual adaptation description.
            entry.pop("scene_description")
        entry["image_prompt"] = {"scene": "画面", "composition": {"shot_type": "Medium Shot"}} if authored else None
        entry["video_prompt"] = {"action": "动作"} if authored else None
    if with_revisions:
        entry["script_plan_entry_revision"] = _LEGACY_ENTRY_REVISION
    entry["transition_to_next"] = "cut"
    return entry


def write_legacy_script_plan_project(
    root: Path,
    name: str = "legacy-script-plan",
    *,
    variant: ScriptPlanVariantName,
    schema_version: int = 14,
    source_kind: str = "novel",
) -> Path:
    """A script plan project written in the entry-fingerprint era; each of the three episodes is an old shape to be
    consolidated in v15.

    ``source_kind`` is the project-level source file type (the schema <= 15 shape; v15->v16 moved it to the source
    file record).

    - Episode 1: confirmed; the final script carries entry fingerprints and an episode fingerprint; the 2nd
      entry's visual layer is empty without a pending-authoring marker; drama shots lack the visual adaptation
      description, and reference units lack source text.
    - Episode 2: confirmed; the bound final script is not on disk yet (in the old version prompt authoring
      produced it, and confirmation itself did not convert to a final script).
    - Episode 3: has a final script and a script plan, no confirmation record (grandfather episode).

    When ``schema_version < 10``, drafts, confirmation records and the episode fingerprint use the pre-v9 old
    names, and entry fingerprints are not written (they did not exist yet); the artifact manifest is backfilled
    by the v7->v8 activation on the chain.
    """

    content_mode = "narration" if variant == "narration" else "drama"
    generation_mode = "reference_video" if variant == "reference_video" else "storyboard"
    legacy_names = schema_version < 10
    plan_filename = {
        "drama": "normalized_script.json",
        "narration": "segments.json",
        "reference_video": "reference_units.json",
    }[variant]
    plan_filename = f"{'step1' if legacy_names else 'script_plan'}_{plan_filename}"
    review_field = "step1_review" if legacy_names else "script_plan_review"
    metadata_field = "step1_revision" if legacy_names else "script_plan_revision"
    with_revisions = schema_version >= 14
    items_key = {"drama": "scenes", "narration": "segments", "reference_video": "units"}[variant]
    script_items_key = "video_units" if variant == "reference_video" else items_key

    project_dir = root / name
    project_dir.mkdir(parents=True)
    episodes: list[dict[str, Any]] = []
    for episode in (1, 2, 3):
        plan_entries = [_legacy_plan_entry(variant, episode, index) for index in (1, 2)]
        plan: dict[str, Any] = {items_key: plan_entries}
        if variant == "drama":
            plan["title"] = f"规划第{episode}集"
        plan_path = project_dir / "drafts" / f"episode_{episode}" / plan_filename
        _write_json(plan_path, plan)
        (project_dir / "source").mkdir(exist_ok=True)
        (project_dir / "source" / f"episode_{episode}.txt").write_text(f"第{episode}集原文。", encoding="utf-8")
        script_file = f"scripts/episode_{episode}.json"
        ledger: dict[str, Any] = {"episode": episode, "title": f"第{episode}集", "script_file": script_file}
        if episode in (1, 2):
            ledger[review_field] = {
                "fingerprint": content_fingerprint(plan_path),
                "confirmed_at": "2026-01-01T00:00:00Z",
            }
        if episode in (1, 3):
            script: dict[str, Any] = {
                "episode": episode,
                "title": f"第{episode}集",
                "content_mode": content_mode,
                script_items_key: [
                    _legacy_script_entry(variant, entry, authored=index == 0, with_revisions=with_revisions)
                    for index, entry in enumerate(plan_entries)
                ],
                "metadata": {metadata_field: content_fingerprint(plan_path)},
            }
            _write_json(project_dir / script_file, script)
        episodes.append(ledger)
    project: dict[str, Any] = {
        "schema_version": schema_version,
        "title": "旧脚本规划项目",
        "content_mode": content_mode,
        "generation_mode": generation_mode,
        "source_kind": source_kind,
        "source_language": "中文",
        "style": "写实",
        "style_description": "电影感",
        "aspect_ratio": "9:16",
        "default_duration": 8,
        "characters": {},
        "scenes": {},
        "props": {},
        "products": {},
        "episodes": episodes,
    }
    _write_json(project_dir / "project.json", project)
    _write_versions(project_dir, {})
    _mark_asset_inventory_current(project_dir)
    return project_dir


def write_legacy_drama_storyboard_project(
    root: Path,
    name: str = "legacy-drama-storyboard",
    *,
    schema_version: int = 7,
) -> Path:
    """Drama project whose ``project.json`` has no ``aspect_ratio`` field; the first shot of episode 1 already has a
    storyboard image.

    Script plan and final script shapes are the same as ``write_legacy_script_plan_project(variant="drama")``.
    """

    project_dir = write_legacy_script_plan_project(root, name, variant="drama", schema_version=schema_version)
    project_path = project_dir / "project.json"
    project = json.loads(project_path.read_text(encoding="utf-8"))
    project.pop("aspect_ratio")
    _write_json(project_path, project)
    script_path = project_dir / "scripts" / "episode_1.json"
    script = json.loads(script_path.read_text(encoding="utf-8"))
    first = script["scenes"][0]
    storyboard = f"storyboards/scene_{first['scene_id']}.png"
    first["generated_assets"] = {"storyboard_image": storyboard, "status": "completed"}
    _write_json(script_path, script)
    (project_dir / storyboard).parent.mkdir(parents=True, exist_ok=True)
    (project_dir / storyboard).write_bytes(f"storyboard-{first['scene_id']}".encode())
    return project_dir


def _mark_asset_inventory_current(project_dir: Path) -> None:
    """Old projects have all run whole-book asset extraction: ``project.json`` keeps an asset inventory marker
    consistent with the source at that time.
    """

    project_path = project_dir / "project.json"
    project = json.loads(project_path.read_text(encoding="utf-8"))
    revision = compute_source_revision(project_dir, project, SourceScope(kind="all")).revision
    project["workflow"] = {"asset_inventory": {"scope": {"kind": "all", "files": []}, "source_revision": revision}}
    _write_json(project_path, project)


def write_undescribed_style_bases_project(
    root: Path,
    name: str,
    *,
    route: Literal["grid", "reference_video"],
    style: str = "写实电影感",
    style_description: str = "胶片颗粒，低饱和",
    schema_version: Literal[12, 13] = 13,
) -> Path:
    """A custom style project stopped at v12 or v13: the bases of grids, split-cell shots or reference videos do not
    include the style description.

    Version records from 0.27 on freeze typed bases, and basis construction then did not record
    ``style_description``: the project runs the migration chain with an empty description to register all
    artifacts, then the description is written, giving exactly the manifest and version records left at that
    time. The sample stopped at v12 represents projects left by 0.27-0.29; both have the same on-disk shape,
    differing only in ``schema_version``. Bases of sheets and single storyboard images always recorded the
    description, so built the same way they are already stale before migration - the description appeared after
    they were registered. ``style`` may take a legacy style value, combined with the description being added.
    """

    if route == "grid":
        project_dir = write_legacy_style_project(root, name, style=style, style_description="")
    else:
        project_dir = write_legacy_reference_video_project(root, name, style=style, style_description="")
    advance_project_schema(project_dir, to_version=13)
    project_path = project_dir / "project.json"
    project = json.loads(project_path.read_text(encoding="utf-8"))
    project["style_description"] = style_description
    project["schema_version"] = schema_version
    _write_json(project_path, project)
    return project_dir


def bind_episode_script_to_filename(project_dir: Path, episode: int, filename: str) -> None:
    """SSE index sync used to register any ``scripts/*.json`` with an ``episode`` integer as an episode binding
    (schema <= 14).

    Rename the episode's script to ``scripts/<filename>`` and rebind; the manifest registration of that
    episode's script points to the new file name accordingly.
    """

    script_file = f"scripts/{filename}"
    project_path = project_dir / "project.json"
    project = json.loads(project_path.read_text(encoding="utf-8"))
    ledger = next(entry for entry in project["episodes"] if entry["episode"] == episode)
    source = project_dir / ledger["script_file"]
    if source.is_file():
        source.rename(project_dir / script_file)
    ledger["script_file"] = script_file
    _write_json(project_path, project)
    adapter = ProjectArtifactManifestAdapter(project_dir)
    key = ArtifactKey.episode_script(episode)
    entry = adapter.get_entry(key)
    if entry is not None:
        adapter.put_entry(key, ArtifactManifestEntry(artifact_path=script_file, basis_digest=entry.basis_digest))


def _load_json_object(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _ledger_entry(project: dict[str, Any], episode: int) -> dict[str, Any]:
    return next(entry for entry in project["episodes"] if entry["episode"] == episode)


def add_duplicate_ledger_entry(project_dir: Path, episode: int, filename: str) -> None:
    """Old SSE index sync registered by the episode number the script claimed, so the same episode number could be
    registered multiple times (schema <= 14).

    Copy the episode's script to ``scripts/<filename>`` and register another ledger entry with the same number
    bound to the copy.
    """

    project_path = project_dir / "project.json"
    project = _load_json_object(project_path)
    entry = _ledger_entry(project, episode)
    copy_rel = f"scripts/{filename}"
    (project_dir / copy_rel).write_bytes((project_dir / entry["script_file"]).read_bytes())
    project["episodes"].append({**entry, "script_file": copy_rel})
    _write_json(project_path, project)


def share_episode_script(project_dir: Path, episode: int, *, with_episode: int) -> None:
    """Old sync created entries by the episode number the script claimed: after the script's episode number was
    changed and synced again, two episode numbers were bound to the same script.

    Register ``with_episode`` in the ledger, bound to ``episode``'s script file.
    """

    project_path = project_dir / "project.json"
    project = _load_json_object(project_path)
    entry = _ledger_entry(project, episode)
    project["episodes"].append(
        {"episode": with_episode, "title": f"第{with_episode}集", "script_file": entry["script_file"]}
    )
    _write_json(project_path, project)


def set_script_episode(project_dir: Path, episode: int, value: int | None) -> None:
    """Old sync and save both accepted scripts with no top-level episode number, or one not matching the binding;
    ``None`` means deleting the field.
    """

    project = _load_json_object(project_dir / "project.json")
    script_path = project_dir / _ledger_entry(project, episode)["script_file"]
    script = _load_json_object(script_path)
    if value is None:
        script.pop("episode", None)
    else:
        script["episode"] = value
    _write_json(script_path, script)


def add_colliding_asset_name(project_dir: Path, bucket: str, name: str) -> str:
    """Before the asset name comparison coordinate system (trim both ends, Unicode NFC) was introduced, two assets
    with the same normalized name could be registered.

    Add an asset to ``bucket`` differing from ``name`` only by a trailing space, and return the new name.
    """

    project_path = project_dir / "project.json"
    project = _load_json_object(project_path)
    colliding = f"{name} "
    project[bucket][colliding] = {"description": "同名的另一份"}
    _write_json(project_path, project)
    return colliding


def add_asset_names_differing_only_in_case(project_dir: Path, bucket: str, sheet_field: str, name: str) -> str:
    """The old version could register two assets differing only by case in the same asset table.

    Append ``name`` and its all-uppercase variant to the end of ``bucket``, each with a sheet (on a
    case-insensitive file system the two images land in the same file), and return the variant name.
    """

    project_path = project_dir / "project.json"
    project = _load_json_object(project_path)
    variant = name.upper()
    for asset_name, content in ((name, b"original"), (variant, b"variant")):
        sheet = f"{bucket}/{asset_name}.png"
        project[bucket][asset_name] = {"description": f"{asset_name} 的描述", sheet_field: sheet}
        (project_dir / sheet).parent.mkdir(parents=True, exist_ok=True)
        (project_dir / sheet).write_bytes(content)
    _write_json(project_path, project)
    return variant


def write_legacy_shared_reference_project(root: Path, *, padded_names: bool = False) -> Path:
    """Cross-asset sharing in schema 5: characters share images and audio, and a same-named product also references
    the character's image.
    """
    project_dir = root / "demo"
    owner, borrower = (" Alice ", " Bob ") if padded_names else ("Alice", "Bob")
    image, audio = f"characters/refs/{owner}.png", f"characters/refs_audio/{owner}.wav"
    _write_json(
        project_dir / "project.json",
        {
            "schema_version": 5,
            "title": "旧共用参考文件项目",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "characters": {
                owner: {"description": "owner", "reference_image": image, "reference_audio": audio},
                borrower: {"description": "borrower", "reference_image": image, "reference_audio": audio},
            },
            "scenes": {},
            "props": {},
            "products": {borrower: {"description": "product", "reference_images": [image]}},
            "episodes": [],
        },
    )
    for rel, content in ((image, b"image"), (audio, b"audio")):
        path = project_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return project_dir


def write_legacy_dangling_alias_reference_project(root: Path, *, absolute: bool = False) -> Path:
    project_dir = write_legacy_shared_reference_project(root / "real" / "projects")
    alias = root / "alias"
    alias.symlink_to(project_dir.parent, target_is_directory=True)
    aliased_project = alias / project_dir.name
    project_path = project_dir / "project.json"
    project = _load_json_object(project_path)
    project["schema_version"] = 19
    reference = f"../../alias/{project_dir.name}/characters/refs/Alice.png"
    project["characters"]["Bob"]["reference_image"] = str(aliased_project / reference) if absolute else reference
    project["products"] = {}
    _write_json(project_path, project)
    return aliased_project


def share_a_sheet_with_an_occupied_copy_target(project_dir: Path) -> None:
    """Bob 的资产图借用 Alice，Bob 的原图仍引用将被资产图副本占用的落点。"""
    project_path = project_dir / "project.json"
    project = _load_json_object(project_path)
    project["characters"] = {
        "Alice": {"description": "Alice", "character_sheet": "characters/Alice.png"},
        "Bob": {
            "description": "Bob",
            "character_sheet": "characters/Alice.png",
            "reference_image": "characters/Bob.png",
        },
    }
    for rel, content in (("characters/Alice.png", b"Alice-sheet"), ("characters/Bob.png", b"Bob-reference")):
        path = project_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    _write_json(project_path, project)


def share_a_sheet_with_a_missing_reference_and_occupied_target(project_dir: Path) -> None:
    """缺失原图指向资产图副本落点，原图自己的规范落点又被孤立文件占用。"""
    share_a_sheet_with_an_occupied_copy_target(project_dir)
    (project_dir / "characters/Bob.png").unlink()
    target = project_dir / "characters/refs/Bob.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"orphan-reference")


def share_reference_files_with_occupied_targets(project_dir: Path, directory: str) -> None:
    """参考图或音频副本的落点仍被资产图引用，音频落点还同时被原图引用。"""
    project_path = project_dir / "project.json"
    project = _load_json_object(project_path)
    field = "reference_image" if directory == "refs" else "reference_audio"
    source, target = f"characters/{directory}/Alice.png", f"characters/{directory}/Bob.png"
    project["characters"] = {
        "Alice": {"description": "Alice", field: source},
        "Bob": {"description": "Bob", "character_sheet": target, field: source},
    }
    if directory == "refs_audio":
        project["characters"]["Bob"]["reference_image"] = target
    for rel, content in ((source, b"Alice-reference"), (target, b"Bob-sheet")):
        path = project_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    _write_json(project_path, project)


def share_reference_files(project_dir: Path) -> dict[str, bytes]:
    """Old asset PATCH accepted any path, so reference images and reference audio could point to files under
    another asset's name.

    Character "A-Li" has a reference image and reference audio under its own name; the newly added character
    "A-Qing" points both fields at these two files; "A-Qing" also has an unreferenced reference image under its
    own name. Product "coffee" has original image 1, and the original image list of the newly added product
    "tea" points to it. Returns each file's content.
    """

    project_path = project_dir / "project.json"
    project = _load_json_object(project_path)
    contents = {
        "characters/refs/阿离.png": b"ali-image",
        "characters/refs_audio/阿离.wav": b"ali-voice",
        "characters/refs/阿青.png": b"qing-stray",
        "products/refs/咖啡_1.png": b"coffee-1",
    }
    for rel, content in contents.items():
        (project_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (project_dir / rel).write_bytes(content)
    shared = {"reference_image": "characters/refs/阿离.png", "reference_audio": "characters/refs_audio/阿离.wav"}
    project["characters"]["阿离"].update(shared)
    project["characters"]["阿青"] = {"description": "青衣少年", "character_sheet": "", **shared}
    project["products"]["咖啡"]["reference_images"] = ["products/refs/咖啡_1.png"]
    project["products"]["茶"] = {
        "description": "冷泡茶",
        "product_sheet": "",
        "reference_images": ["products/refs/咖啡_1.png"],
    }
    _write_json(project_path, project)
    return contents


def share_asset_sheets(project_dir: Path) -> dict[str, bytes]:
    """Old asset PATCH accepted any path, so the sheet field could also point to an image under another asset's name.

    Character "A-Li" has a reference image under its own name; the sheet of the newly added character "A-Qing"
    points to it, and "A-Qing" also has an unreferenced sheet under its own name.
    When written before v8, the full v7->v8 activation registers "A-Qing"'s sheet by this shared path (no other
    registration for the same path).
    Returns the reference image's content (the sample uses a project with character "A-Li", such as
    ``write_legacy_storyboard_project``).
    """

    project_path = project_dir / "project.json"
    project = _load_json_object(project_path)
    reference = "characters/refs/阿离.png"
    (project_dir / reference).parent.mkdir(parents=True, exist_ok=True)
    (project_dir / reference).write_bytes(b"ali-image")
    (project_dir / "characters/阿青.png").write_bytes(b"qing-stray")
    project["characters"]["阿离"]["reference_image"] = reference
    project["characters"]["阿青"] = {"description": "青衣少年", "character_sheet": reference}
    _write_json(project_path, project)
    return {reference: b"ali-image"}


def share_derivative_sheet(project_dir: Path) -> str:
    """Old PATCH allowed a base-look sheet to point to another asset's derivative image."""
    project_path = project_dir / "project.json"
    project = _load_json_object(project_path)
    derivative = "characters/derivatives/阿离/雨衣.png"
    project["characters"]["阿离"]["derivatives"] = {"雨衣": {"description": "穿雨衣", "character_sheet": derivative}}
    project["characters"]["阿青"] = {"description": "青衣少年", "character_sheet": derivative}
    _write_json(project_path, project)
    (project_dir / derivative).parent.mkdir(parents=True, exist_ok=True)
    (project_dir / derivative).write_bytes(b"raincoat")
    return derivative


def repoint_registered_asset_sheet(project_dir: Path) -> dict[str, bytes]:
    """A sheet repointed via PATCH after registration to an image under another asset's name: the sheet of scene
    "rainy alley" is repointed to the sheet of prop "umbrella".

    "rainy alley"'s own image and registration stay in place, and the registration reads as missing because the
    path does not match; two entries declare the same image, and the planner before repointing refuses the whole
    project.
    Returns both images' content before repointing (the sample uses a project with scene "rainy alley" and prop
    "umbrella" with existing manifest registrations).
    """

    project_path = project_dir / "project.json"
    project = _load_json_object(project_path)
    contents = {rel: (project_dir / rel).read_bytes() for rel in ("scenes/雨巷.png", "props/伞.png")}
    project["scenes"]["雨巷"]["scene_sheet"] = "props/伞.png"
    _write_json(project_path, project)
    return contents


def refer_to_asset_in_episode(project_dir: Path, episode: int, field: str, name: str) -> None:
    """When two assets differing only by case coexist, scripts and drafts may write either one's name.

    Make the first shot of the episode's script write ``name`` in the reference array ``field`` and in the ``@``
    mention of the frame description; the same reference array in the first segment of the script plan draft
    writes it too (the script shape is a commentary shot like ``write_legacy_storyboard_project``).
    """

    project = _load_json_object(project_dir / "project.json")
    script_path = project_dir / _ledger_entry(project, episode)["script_file"]
    script = _load_json_object(script_path)
    segment = script["segments"][0]
    segment.setdefault(field, []).append(name)
    segment["image_prompt"] = f"@[{name}]{segment.get('image_prompt') or ''}"
    _write_json(script_path, script)
    draft_path = project_dir / "drafts" / f"episode_{episode}" / "script_plan_segments.json"
    draft = _load_json_object(draft_path)
    draft["segments"][0].setdefault(field, []).append(name)
    _write_json(draft_path, draft)


def break_script_item_ids(project_dir: Path, episode: int) -> None:
    """Scripts saved in degraded mode can have duplicate or missing entry ids.

    Append after the first entry an entry with the same id (different prompt) and an entry with no id and no
    artifacts.
    """

    project = _load_json_object(project_dir / "project.json")
    script_path = project_dir / _ledger_entry(project, episode)["script_file"]
    script = _load_json_object(script_path)
    kind = next(key for key in ("segments", "scenes", "shots", "video_units") if key in script)
    id_field = {"segments": "segment_id", "scenes": "scene_id", "shots": "shot_id", "video_units": "unit_id"}[kind]
    first = script[kind][0]
    duplicate = {**first, "image_prompt": "另一镜"}
    missing = {key: value for key, value in first.items() if key != id_field}
    missing["generated_assets"] = {}
    script[kind] = [first, duplicate, missing]
    _write_json(script_path, script)


def duplicate_legacy_ad_ids(project_dir: Path) -> None:
    """Duplicate IDs in the old shot index of a schema 6 ad: the second shot and the second unit reuse the first
    one's ID.
    """

    script_path = project_dir / "scripts" / "episode_1.json"
    script = _load_json_object(script_path)
    script["shots"][1]["shot_id"] = script["shots"][0]["shot_id"]
    script["reference_units"][1]["unit_id"] = script["reference_units"][0]["unit_id"]
    script["reference_units"][1]["shot_ids"] = []
    _write_json(script_path, script)


def blank_reference_unit_shots(project_dir: Path, unit_id: str) -> None:
    """The v8 unit model only requires at least one shot and does not require shots to have text: after joining
    back the text is empty, yet the duration is not 0.
    """

    script_path = project_dir / "scripts" / "episode_1.json"
    script = _load_json_object(script_path)
    unit = next(unit for unit in script["video_units"] if unit["unit_id"] == unit_id)
    unit.pop("text", None)
    unit["shots"] = [{"shot_id": f"{unit_id}S1", "text": ""}]
    unit["references"] = []
    _write_json(script_path, script)


def write_unreadable_grid_record(project_dir: Path, grid_id: str = "grid_0123456789ab") -> Path:
    """A single grid record is corrupt (not valid JSON)."""

    record = project_dir / "grids" / f"{grid_id}.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_bytes(b"{not json")
    return record


def write_unreadable_script_plan_draft(project_dir: Path, episode: int, name: str) -> Path:
    """A single script plan draft is corrupt (not valid JSON)."""

    draft = project_dir / "drafts" / f"episode_{episode}" / name
    draft.parent.mkdir(parents=True, exist_ok=True)
    draft.write_bytes(b"{not json")
    return draft


def write_non_utf8_episode_source(project_dir: Path, episode: int, text: str) -> Path:
    """The episode source is not UTF-8 (GBK text not transcoded at upload)."""

    source = project_dir / "source" / f"episode_{episode}.txt"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(text.encode("gbk"))
    return source


def write_legacy_presentation_project(
    root: Path,
    name: str = "legacy-presentation",
    *,
    transition: str = "fade",
    schema_version: int = 7,
) -> Path:
    """Narration project whose only shot has a materialized post-production voiceover presentation model; both the
    script entry and the presentation model file carry a transition.

    The presentation model basis follows the rule of that time: the inputs include ``transition_to_next``. The
    video version record carries a typed source, the presentation model file proves itself, and the activation
    on the migration chain registers it and the subtitle draft based on that.
    """

    project_dir = root / name
    project_dir.mkdir(parents=True)
    _write_json(
        project_dir / "project.json",
        {
            "schema_version": schema_version,
            "title": "旧呈现模型项目",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "source_kind": "novel",
            "source_language": "中文",
            "style": "水墨",
            "style_description": "",
            "aspect_ratio": "9:16",
            "grid_storyboard": False,
            "characters": {},
            "scenes": {},
            "props": {},
            "products": {},
            "episodes": [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
        },
    )
    item: dict[str, Any] = {
        "segment_id": "E1S01",
        "duration_seconds": 4,
        "novel_text": "雨夜",
        "image_prompt": "阿离站在雨中",
        "video_prompt": "阿离转身",
        "characters_in_segment": [],
        "scenes": [],
        "props": [],
        "transition_to_next": transition,
        "generated_assets": {
            "storyboard_image": "storyboards/scene_E1S01.png",
            "video_clip": "videos/scene_E1S01.mp4",
        },
    }
    _write_json(
        project_dir / "scripts" / "episode_1.json",
        {"episode": 1, "title": "第一集", "content_mode": "narration", "segments": [item]},
    )
    (project_dir / "source").mkdir()
    (project_dir / "source" / "episode_1.txt").write_text("雨夜", encoding="utf-8")
    _write_json(
        project_dir / "drafts" / "episode_1" / "script_plan_segments.json", {"segments": [{"novel_text": "雨夜"}]}
    )
    storyboard = project_dir / "storyboards" / "scene_E1S01.png"
    storyboard.parent.mkdir(parents=True)
    storyboard.write_bytes(b"storyboard")
    video = project_dir / "videos" / "scene_E1S01.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"paid-video")

    preparation = admit_script_unit("segments", item).preparation
    visual = build_storyboard_video_artifact_visual_basis(
        resource_id="E1S01",
        visual_prompt=item["video_prompt"],
        storyboard_image=storyboard,
        end_frame_image=None,
        aspect_ratio="9:16",
    )
    speech = build_video_speech_basis(preparation)
    duration = build_video_duration_basis(4)
    facts = VideoArtifactCurrencyFacts(
        episode=1,
        request_duration_seconds=4,
        visual_basis=visual,
        speech_basis=speech,
        duration_basis=duration,
        video_basis=compose_video_artifact_basis(visual=visual, speech=speech, duration=duration),
        voice_style_speakers=(),
        duration_tiers=(4,),
        reference_image_limit=None,
        parent_version=0,
    )
    versions = VersionManager(project_dir)
    selected_version = versions.add_version(
        "videos",
        "E1S01",
        "paid",
        source_file=video,
        execution_checkpoint_schema_version=3,
        execution_duration_seconds=4,
        execution_request_digest="a" * 64,
        execution_script_file="episode_1.json",
        execution_provider_media=[],
        execution_generate_audio=True,
        artifact_video_currency=facts.to_dict(),
    )
    selected = next(
        record
        for record in versions.get_versions("videos", "E1S01")["versions"]
        if record["version"] == selected_version
    )
    media = PresentationMedia(
        artifact_path=selected["file"],
        version=selected_version,
        selection="current",
        currency="current",
        evidence=SelectedMediaEvidence.from_file(
            basis=facts.video_basis, path=project_dir / selected["file"], actual_duration_seconds=4.0
        ),
    )
    presentation = materialize_speech_presentation(
        preparation, variant="post_production", video=media, provider_audio_enabled=True
    )
    legacy_basis = legacy_transition_presentation_basis(
        variant="post_production",
        transition=transition,
        video=media.evidence.basis_input(),
        subtitle=ArtifactBasisDescriptor.from_basis(presentation.subtitle_basis).to_dict(),
        narration_audio=None,
        provider_audio_enabled=True,
    )
    subtitle_path, presentation_path = presentation_artifact_paths(1, "E1S01", "post_production")
    _write_json(project_dir / subtitle_path, presentation.subtitle_artifact_dict())
    _write_json(
        project_dir / presentation_path,
        {
            "episode": 1,
            "resource_type": "videos",
            "script_file": "episode_1.json",
            "transition_to_next": transition,
            "subtitle_artifact_path": subtitle_path,
            "presentation_artifact_path": presentation_path,
            "persisted": True,
            **presentation.to_dict(),
            "presentation_basis": ArtifactBasisDescriptor.from_basis(legacy_basis).to_dict(),
        },
    )
    _mark_asset_inventory_current(project_dir)
    return project_dir


def legacy_transition_presentation_basis(
    *,
    variant: str,
    transition: str,
    video: dict[str, object],
    subtitle: dict[str, object],
    narration_audio: dict[str, object] | None,
    provider_audio_enabled: bool,
) -> ArtifactBasis:
    """The basis schema <= 15 code computed for presentation models: inputs include the transition on the script
    entry.
    """

    return ArtifactBasis.build(
        "artifact-speech/presentation",
        kind_version=2,
        inputs={
            "variant": variant,
            "transition_to_next": transition,
            "video": video,
            "subtitle": subtitle,
            "narration_audio": narration_audio,
            "mix_policy": {
                "kind": "provider-original-plus-optional-tts",
                "version": 1,
                "provider_video_gain": 1.0,
                "narration_audio_gain": 1.0,
                "provider_audio_enabled": provider_audio_enabled,
            },
        },
    )


def add_legacy_manual_uploads(
    project_dir: Path,
    *,
    video_unit: str,
    storyboard_unit: str,
    storyboard_shape: Literal["blank-prompt", "missing-sheet", "generated-basis"] = "blank-prompt",
) -> None:
    """Write an uploaded video and an uploaded storyboard image the way schema <= 15 upload code did.

    The uploaded video selects only one ``manual_upload`` version record, not registered in the manifest; the
    uploaded storyboard image's registration is deleted when the prompt is empty or a referenced asset lacks an
    image, and when generation inputs hold the registration computed from generation inputs is kept.
    """

    versions_path = project_dir / "versions" / "versions.json"
    versions = json.loads(versions_path.read_text(encoding="utf-8"))
    uploads = {
        ("videos", video_unit): (f"videos/scene_{video_unit}.mp4", b"uploaded-video"),
        ("storyboards", storyboard_unit): (f"storyboards/scene_{storyboard_unit}.png", b"uploaded-storyboard"),
    }
    for (resource_type, unit_id), (artifact_path, content) in uploads.items():
        history = versions.setdefault(resource_type, {}).setdefault(unit_id, {"current_version": 0, "versions": []})
        version = len(history["versions"]) + 1
        snapshot = (
            f"versions/{resource_type}/{unit_id}_v{version}_{_LEGACY_SNAPSHOT_TIMESTAMP}{Path(artifact_path).suffix}"
        )
        for path in (project_dir / artifact_path, project_dir / snapshot):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        history["versions"].append(
            {
                "version": version,
                "file": snapshot,
                "prompt": "",
                "created_at": "2026-09-01T00:00:00Z",
                "source": "manual_upload",
                "original_filename": Path(artifact_path).name,
            }
        )
        history["current_version"] = version
    _write_json(versions_path, versions)

    script_path = project_dir / "scripts" / "episode_1.json"
    script = json.loads(script_path.read_text(encoding="utf-8"))
    for segment in script["segments"]:
        if segment["segment_id"] == storyboard_unit:
            if storyboard_shape == "blank-prompt":
                segment["image_prompt"] = ""
            elif storyboard_shape == "missing-sheet":
                segment["characters_in_segment"] = ["Alice"]
    _write_json(script_path, script)
    if storyboard_shape == "missing-sheet":
        project_path = project_dir / "project.json"
        project = json.loads(project_path.read_text(encoding="utf-8"))
        project["characters"]["Alice"] = {"description": "银发少女", "character_sheet": None}
        _write_json(project_path, project)
    adapter = ProjectArtifactManifestAdapter(project_dir)
    replacements: dict[ArtifactKey, ArtifactManifestEntry | None] = {ArtifactKey.episode_video(1, video_unit): None}
    if storyboard_shape != "generated-basis":
        replacements[ArtifactKey.episode_storyboard(1, storyboard_unit)] = None
    adapter.replace_entries_if_matches_atomically(
        expected={},
        replacements=replacements,
    )


def without_version_content_digests(versions: dict[str, Any]) -> dict[str, Any]:
    """Remove the content fingerprints the v17->v18 backfill added to version records, to assert that earlier
    migration steps did not rewrite the other fields.
    """

    return {
        resource_type: {
            resource_id: {
                **resource,
                "versions": [
                    {key: value for key, value in record.items() if key != VERSION_CONTENT_DIGEST}
                    for record in resource["versions"]
                ],
            }
            for resource_id, resource in bucket.items()
        }
        for resource_type, bucket in versions.items()
    }


def use_legacy_history(project_dir: Path) -> None:
    from lib.artifacts.version_manager import VersionManager

    manager = VersionManager(project_dir)
    if manager.sqlite.is_enabled():
        if not manager.versions_file.exists():
            manager.sqlite.export_json(manager.versions_file)
        manager.sqlite.path.unlink()


def read_version_history(project_dir: Path) -> dict:
    from lib.artifacts.version_manager import VersionManager

    with VersionManager(project_dir).locked_history() as history:
        return history


def advance_project_schema(project_dir: Path, *, to_version: int) -> None:
    """Advance the project step by step along the migration chain from the current ``schema_version`` to
    ``to_version``.
    """

    version = json.loads((project_dir / "project.json").read_text(encoding="utf-8"))["schema_version"]
    while version < to_version:
        MIGRATORS[version](project_dir)
        version += 1
    actual = json.loads((project_dir / "project.json").read_text(encoding="utf-8"))["schema_version"]
    if actual != to_version:
        raise AssertionError(f"schema advanced to {actual}, expected {to_version}")


__all__ = [
    "ScriptPlanVariantName",
    "add_legacy_manual_uploads",
    "advance_project_schema",
    "bind_episode_script_to_filename",
    "legacy_transition_presentation_basis",
    "refer_to_asset_in_episode",
    "repoint_registered_asset_sheet",
    "share_asset_sheets",
    "share_reference_files",
    "without_version_content_digests",
    "write_legacy_ad_reference_video_project",
    "write_legacy_bare_provider_project",
    "write_legacy_drama_storyboard_project",
    "write_legacy_episode_id_remnants_project",
    "write_legacy_item_id_reuse_project",
    "write_legacy_named_reference_bases_project",
    "write_legacy_presentation_project",
    "write_legacy_reference_video_project",
    "write_legacy_retired_flash_lite_project",
    "write_legacy_retired_model_references_project",
    "write_legacy_script_plan_project",
    "write_legacy_storyboard_project",
    "write_legacy_style_project",
    "write_legacy_timeline_agent_turn_project",
    "write_legacy_tts_narration_project",
    "write_undescribed_style_bases_project",
]


def reuse_item_id_across_episodes(project_dir: Path, item_id: str) -> None:
    """Old script ids were only deduplicated within the episode: a copied script can have entries with the same
    number as another episode, both claiming the same media file.

    Register episode 2 in the ledger with its script copied from episode 1; change the first entry of both
    episodes to ``item_id``, point the storyboard image reference to its canonical path, and place a storyboard
    image at that path on disk.
    """

    project_path = project_dir / "project.json"
    project = _load_json_object(project_path)
    first_path = project_dir / _ledger_entry(project, 1)["script_file"]
    first = _load_json_object(first_path)
    second = {**json.loads(json.dumps(first)), "episode": 2, "title": "第2集"}
    for script in (first, second):
        segment = script["segments"][0]
        segment["segment_id"] = item_id
        segment["generated_assets"]["storyboard_image"] = f"storyboards/scene_{item_id}.png"
    _write_json(first_path, first)
    _write_json(project_dir / "scripts" / "episode_2.json", second)
    (project_dir / "storyboards").mkdir(exist_ok=True)
    (project_dir / "storyboards" / f"scene_{item_id}.png").write_bytes(b"shared storyboard")
    project["episodes"].append({"episode": 2, "title": "第2集", "script_file": "scripts/episode_2.json"})
    _write_json(project_path, project)


def cross_bind_episode_scripts(project_dir: Path, filenames: dict[int, str], *, ledger_order: list[int]) -> None:
    """Old SSE index sync built bindings by the episode number the script claimed, so file names and episode numbers
    could cross (e.g. episode 1's script named ``episode_2.json``).

    Register episode 2 in the ledger (script copied from episode 1, entries renumbered for episode 2, without
    media), then rename each episode's script to ``scripts/<filenames[episode number]>`` and rebind, with the
    ledger ordered by ``ledger_order``; the manifest registration of episode 1's script points to the new file
    name accordingly.
    """

    project_path = project_dir / "project.json"
    project = _load_json_object(project_path)
    first_path = project_dir / _ledger_entry(project, 1)["script_file"]
    first = _load_json_object(first_path)
    second = {**json.loads(json.dumps(first)), "episode": 2, "title": "第2集"}
    for segment in second["segments"]:
        segment["segment_id"] = segment["segment_id"].replace("E1", "E2", 1)
        segment["generated_assets"] = {}
    first_path.unlink()
    for episode, script in ((1, first), (2, second)):
        _write_json(project_dir / "scripts" / filenames[episode], script)
    entries = {entry["episode"]: entry for entry in project["episodes"]}
    entries.setdefault(2, {"episode": 2, "title": "第2集"})
    for episode in (1, 2):
        entries[episode]["script_file"] = f"scripts/{filenames[episode]}"
    project["episodes"] = [entries[episode] for episode in ledger_order]
    _write_json(project_path, project)
    adapter = ProjectArtifactManifestAdapter(project_dir)
    key = ArtifactKey.episode_script(1)
    entry = adapter.get_entry(key)
    if entry is not None:
        adapter.put_entry(
            key, ArtifactManifestEntry(artifact_path=f"scripts/{filenames[1]}", basis_digest=entry.basis_digest)
        )


def _write_legacy_sheet_collision_project(root: Path, *, schema_version: int, missing_reference: bool = False) -> Path:
    project_dir = write_legacy_storyboard_project(root, schema_version=schema_version)
    share_a_sheet_with_an_occupied_copy_target(project_dir)
    if missing_reference:
        (project_dir / "characters/Bob.png").unlink()
        project_path = project_dir / "project.json"
        project = _load_json_object(project_path)
        project["characters"]["Bob"].pop("reference_image")
        project["products"]["茶"] = {
            "description": "冷泡茶",
            "reference_images": ["characters/Bob.png", "products/refs/茶_2.png"],
        }
        reference = project_dir / "products/refs/茶_2.png"
        reference.parent.mkdir(parents=True)
        reference.write_bytes(b"tea reference 2")
        _write_json(project_path, project)
    return project_dir


def _write_legacy_reference_copy_collision_project(root: Path, *, directory: str) -> Path:
    project_dir = write_legacy_storyboard_project(root, schema_version=18)
    share_reference_files_with_occupied_targets(project_dir, directory)
    return project_dir


def _write_legacy_storyboard_frame_project(root: Path) -> Path:
    project_dir = write_legacy_storyboard_project(root)
    script_path = project_dir / "scripts/episode_1.json"
    script = _load_json_object(script_path)
    first = script["segments"][0]
    first["generated_assets"]["storyboard_image"] = "scene_E1S1.png"
    first["generated_assets"]["video_uri"] = "empty.mp4"
    (project_dir / "videos/empty.mp4").write_bytes(b"")
    first["end_frame_image"] = "end_frames/scene_E1S1.png"
    first["generated_assets"]["storyboard_last_image"] = "storyboards/last_E1S1.png"
    for reference in (first["end_frame_image"], first["generated_assets"]["storyboard_last_image"]):
        path = project_dir / reference
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(reference.encode())
    _write_json(script_path, script)
    return project_dir


def _write_legacy_reference_thumbnail_project(root: Path) -> Path:
    project_dir = write_legacy_reference_video_project(root)
    script_path = project_dir / "scripts/episode_1.json"
    script = _load_json_object(script_path)
    for unit in script["video_units"]:
        unit_id = unit["unit_id"]
        reference = f"reference_videos/thumbnails/{unit_id}.jpg"
        unit["generated_assets"]["video_thumbnail"] = reference
        path = project_dir / reference
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"thumbnail-{unit_id}".encode())
    _write_json(script_path, script)
    return project_dir


def _write_modified_storyboard(root: Path, *, modify: Callable[[Path], object]) -> Path:
    project_dir = write_legacy_storyboard_project(root)
    modify(project_dir)
    return project_dir


def write_legacy_ad_duplicate_ids_project(root: Path) -> Path:
    project_dir = write_legacy_ad_reference_video_project(root)
    duplicate_legacy_ad_ids(project_dir)
    return project_dir


def _write_shared_asset_project(root: Path, *, modify: Callable[[Path], object]) -> Path:
    project_dir = write_legacy_style_project(root)
    project_path = project_dir / "project.json"
    project = _load_json_object(project_path)
    project["products"]["咖啡"] = {"description": "咖啡"}
    project["props"]["伞"] = {"description": "油纸伞", "prop_sheet": "props/伞.png"}
    prop = project_dir / "props/伞.png"
    prop.parent.mkdir()
    prop.write_bytes(b"umbrella")
    _write_json(project_path, project)
    advance_project_schema(project_dir, to_version=18)
    modify(project_dir)
    return project_dir


def write_legacy_quarantine_project(root: Path) -> Path:
    project_dir = write_legacy_storyboard_project(root, schema_version=5)
    project_file = project_dir / "project.json"
    project = json.loads(project_file.read_bytes())
    project["characters"] = {"Alice": {"description": "A"}, "ALICE": {"description": "B"}}
    project["metadata"] = {"updated_at": "2026-02-01T12:00:00Z"}
    _write_json(project_file, project)
    drafts = project_dir / "drafts" / "episode_1"
    drafts.mkdir(parents=True, exist_ok=True)
    for name, data in {
        "step1_normalized_script.invalid.json": b'{"content":{"scenes":[{"characters_in_scene":["ALICE"]}]}}',
        "step1_segments.invalid.json": b"old name conflict",
        "script_plan_segments.invalid.json": b"corrupt\xff",
        "step1_reference_units.invalid.json": b'{"owner":"model"}',
        "step2_reference_script.invalid.json": b"prompt draft",
    }.items():
        (drafts / name).write_bytes(data)
    return project_dir


def _write_released_tts_project(root: Path, *, shape: str) -> Path:
    """v15 音频和转场沿用 v0.31.0，字幕采用现行计时规则。v20 快照由 v0.37.0 渲染。"""
    project_dir = root / shape
    with zipfile.ZipFile(Path(__file__).parent / "fixtures" / f"{shape}.zip") as snapshot:
        snapshot.extractall(project_dir)
    return project_dir


LEGACY_PROJECT_SHAPES: dict[str, Callable[[Path], Path]] = {
    "v15-tts": partial(_write_released_tts_project, shape="v15-tts"),
    "v20-tts-exports": partial(_write_released_tts_project, shape="v20-tts-exports"),
    "storyboard": write_legacy_storyboard_project,
    "shared-product-originals": partial(_write_shared_asset_project, modify=share_reference_files),
    "borrowed-sheet": partial(_write_shared_asset_project, modify=share_asset_sheets),
    "borrowed-derivative": partial(_write_shared_asset_project, modify=share_derivative_sheet),
    "repointed-registered-sheet": partial(_write_shared_asset_project, modify=repoint_registered_asset_sheet),
    "shared-item-id": partial(
        _write_modified_storyboard, modify=partial(reuse_item_id_across_episodes, item_id="E1S01")
    ),
    "crossed-script-bindings": partial(
        _write_modified_storyboard,
        modify=partial(
            cross_bind_episode_scripts, filenames={1: "episode_2.json", 2: "episode_1.json"}, ledger_order=[2, 1]
        ),
    ),
    "missing-character-original": write_legacy_unregistrable_asset_sheet_project,
    "missing-original-occupied-target": partial(
        _write_modified_storyboard, modify=share_a_sheet_with_a_missing_reference_and_occupied_target
    ),
    "storyboard-frames": _write_legacy_storyboard_frame_project,
    "retired-flash-lite-aistudio": partial(write_legacy_retired_flash_lite_project, provider_id="gemini-aistudio"),
    "retired-flash-lite-vertex": partial(write_legacy_retired_flash_lite_project, provider_id="gemini-vertex"),
    "retired-model-references": write_legacy_retired_model_references_project,
    "quarantine-drafts": write_legacy_quarantine_project,
    "bare-provider": write_legacy_bare_provider_project,
    "timeline-agent-turn": write_legacy_timeline_agent_turn_project,
    "item-id-reuse": write_legacy_item_id_reuse_project,
    "episode-id-version-remnant": partial(write_legacy_episode_id_remnants_project, record_remnant="version_history"),
    "episode-id-grid-remnant": partial(write_legacy_episode_id_remnants_project, record_remnant="grid"),
    "episode-sources": write_legacy_episode_sources_project,
    "episode-sources-pre-split": partial(write_legacy_episode_sources_project, pre_split=True),
    "episode-sources-legacy-split": partial(write_legacy_episode_sources_project, legacy_split=True),
    "episode-sources-edited": partial(write_legacy_episode_sources_project, legacy_split=True, edited_outside=True),
    "tts-narration": write_legacy_tts_narration_project,
    "tts-narration-raised-duration": partial(write_legacy_tts_narration_project, raised_video_duration_seconds=6),
    "unregistrable-asset-sheet": partial(
        write_legacy_unregistrable_asset_sheet_project, missing_product_reference=True
    ),
    "reference-video": write_legacy_reference_video_project,
    "reference-video-thumbnails": _write_legacy_reference_thumbnail_project,
    "reference-video-legacy-audio": partial(write_legacy_reference_video_project, with_legacy_audio=True),
    "reference-video-split-text": partial(write_legacy_reference_video_project, split_unit_text=True),
    "ad-legacy-shot-index": write_legacy_ad_reference_video_project,
    "ad-duplicate-ids": write_legacy_ad_duplicate_ids_project,
    "ad-partially-converted": partial(write_legacy_ad_reference_video_project, converted=True),
    "style-prefix": write_legacy_style_project,
    "style-short-label": partial(write_legacy_style_project, style="Photographic"),
    "named-reference-bases": write_legacy_named_reference_bases_project,
    "script-plan-narration": partial(write_legacy_script_plan_project, variant="narration"),
    "script-plan-drama": partial(write_legacy_script_plan_project, variant="drama"),
    "script-plan-reference-video": partial(write_legacy_script_plan_project, variant="reference_video"),
    "drama-storyboard": write_legacy_drama_storyboard_project,
    "undescribed-grid-style": partial(write_undescribed_style_bases_project, name="legacy-grid-style", route="grid"),
    "undescribed-reference-style": partial(
        write_undescribed_style_bases_project, name="legacy-reference-style", route="reference_video"
    ),
    "shared-reference": write_legacy_shared_reference_project,
    "dangling-alias-reference": write_legacy_dangling_alias_reference_project,
    "shared-reference-padded-names": partial(write_legacy_shared_reference_project, padded_names=True),
    "presentation": write_legacy_presentation_project,
    "sheet-copy-collision-v5": partial(_write_legacy_sheet_collision_project, schema_version=5),
    "sheet-copy-collision-v18": partial(_write_legacy_sheet_collision_project, schema_version=18),
    "missing-reference-copy-collision": partial(
        _write_legacy_sheet_collision_project, schema_version=18, missing_reference=True
    ),
    "image-copy-collision": partial(_write_legacy_reference_copy_collision_project, directory="refs"),
    "audio-copy-collision": partial(_write_legacy_reference_copy_collision_project, directory="refs_audio"),
}
