"""Episode asset facts that reading and creating edit timelines rely on: video units in script order, voice ownership and current media.

剪辑时间线读取与新建所依据的一集素材事实：按脚本顺序的视频单元、发声归属与 current 媒体。"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lib.artifacts.version_manager import VersionManager
from lib.bgm.library import read_bgm_library
from lib.edit_timeline.errors import EditTimelineError
from lib.edit_timeline.model import MICROSECONDS_PER_SECOND, seconds_to_microseconds
from lib.project.project_manager import ProjectManager
from lib.project.resource_paths import resource_relative_path
from lib.script.script_editor import ScriptEditError, resolve_items
from lib.script.script_models import item_duration
from lib.speech.audio_utils import probe_existing_audio_duration_seconds, probe_existing_video_duration_seconds
from lib.speech.narration_config import USE_TTS, project_narration_delivery
from lib.speech.speech_composition import SpeechMode, admit_script_unit


@dataclass(frozen=True, slots=True)
class ScriptUnit:
    """A video unit in the script and its voice ownership; None when ownership cannot be determined (mixed voicing, needs replan).

    ``subtitle_text`` is the source text of the unit's dialogue and voiceover; the subtitle draft is split from it.

    脚本里的一个视频单元及其发声归属；归属判不出（混合发声、待重新规划）时为 None。

    ``subtitle_text`` 是该单元台词与画外音的原文，字幕草稿由它切分而来。
    """

    unit_id: str
    speech_mode: SpeechMode | None
    scripted_duration_us: int
    subtitle_text: str = ""


@dataclass(frozen=True, slots=True)
class EpisodeScriptUnits:
    episode: int
    kind: str
    units: tuple[ScriptUnit, ...]

    @property
    def video_resource_type(self) -> str:
        return "reference_videos" if self.kind == "video_units" else "videos"


@dataclass(frozen=True, slots=True)
class UnitMedia:
    """Current media of a video unit: ``video_version`` is None without a usable video; duration is None when it cannot be probed.

    视频单元的 current 媒体：没有可用视频时 ``video_version`` 为 None；时长探测不出时为 None。"""

    video_version: int | None
    video_duration_us: int | None
    narration_duration_us: int | None


@dataclass(frozen=True, slots=True)
class BgmMedia:
    """An uploaded BGM in the project whose file is present. / 项目里一首已上传、文件在场的 BGM。"""

    name: str
    duration_us: int


@dataclass(frozen=True, slots=True)
class EpisodeSources:
    """``tts_narration`` is whether the project's narration delivery is TTS voicing; post-dubbed projects do not check narration.

    ``bgm`` are the uploaded BGMs in the project whose files are present, indexed by BGM ID.

    ``tts_narration`` 为项目的旁白交付方式是否为 TTS 配音；后期配音项目不检查旁白。

    ``bgm`` 是项目里已上传、文件在场的 BGM，按 BGM ID 索引。
    """

    script: EpisodeScriptUnits
    media: Mapping[str, UnitMedia]
    tts_narration: bool
    bgm: Mapping[str, BgmMedia] = field(default_factory=dict)

    def unit(self, unit_id: str) -> ScriptUnit | None:
        return next((unit for unit in self.script.units if unit.unit_id == unit_id), None)


def _episode_script_file(project: Mapping[str, Any], episode: int) -> str:
    for entry in project.get("episodes") or []:
        if isinstance(entry, Mapping) and entry.get("episode") == episode:
            script_file = entry.get("script_file")
            if isinstance(script_file, str) and script_file:
                return ProjectManager.normalize_script_filename(script_file)
            break
    raise EditTimelineError(
        "episode_not_found", f"Episode (id={episode}) does not exist or has no script yet", episode=episode
    )


def load_episode_script_units(projects: ProjectManager, project_name: str, episode: int) -> EpisodeScriptUnits:
    """List an episode's video units in the current script order. / 按当前脚本顺序列出一集的视频单元。"""
    project = projects.load_project(project_name)
    script_file = _episode_script_file(project, episode)
    try:
        script = projects.load_script_readonly(project_name, script_file)
        items, id_field, kind = resolve_items(script)
    except FileNotFoundError as exc:
        raise EditTimelineError(
            "episode_not_found", f"Script for episode (id={episode}) does not exist", episode=episode
        ) from exc
    except ScriptEditError as exc:
        raise EditTimelineError(
            "script_invalid", f"Script for episode (id={episode}) cannot be parsed: {exc}", episode=episode
        ) from exc
    units: list[ScriptUnit] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        unit_id = item.get(id_field)
        if not isinstance(unit_id, str) or not unit_id:
            continue
        admission = admit_script_unit(kind, item, ignore_marker=True)
        units.append(
            ScriptUnit(
                unit_id=unit_id,
                speech_mode=admission.mode,
                scripted_duration_us=seconds_to_microseconds(item_duration(kind, item)),
                subtitle_text="\n".join(utterance.text for utterance in admission.preparation.utterances),
            )
        )
    return EpisodeScriptUnits(episode=episode, kind=kind, units=tuple(units))


def _current_file(
    project_path: Path, current: dict[str, dict[str, int]], resource_type: str, unit_id: str
) -> tuple[int, Path] | None:
    # YouReel (2026-11-22): from one read of versions.json for the whole episode (``VersionManager.current_versions``)
    # YouReel（2026-11-22）：取自整集一次读取的 versions.json（``VersionManager.current_versions``）
    version = current.get(resource_type, {}).get(unit_id, 0)
    path = project_path / resource_relative_path(resource_type, unit_id)
    if version <= 0 or not path.is_file():
        return None
    return version, path


# YouReel (owner 2026-11-22, the editor waited ~1.4 s for every episode manifest): every timeline read probed each
# shot's video and narration with ffprobe again, unchanged files included. A measured length is kept per file, keyed by
# its path, size and modification time, so only a new or changed file is probed; bounded, oldest dropped first.
# YouReel（所有者 2026-11-22，编辑器每次读取剧集清单都要等约 1.4 秒）：每次读取时间线都会用 ffprobe 重新探测每个镜头的
# 视频和旁白，未改动的文件也不例外。实测时长按文件路径、大小与修改时间缓存，只有新文件或已改动的文件才重新探测；容量有上限，
# 先淘汰最早的条目。
_DURATION_CACHE: dict[tuple[str, int, int, bool], float | None] = {}
_DURATION_CACHE_MAX = 8192


async def _probed_seconds(path: Path, *, video: bool) -> float | None:
    try:
        stat = await asyncio.to_thread(path.stat)
    except OSError:
        stat = None
    key = (str(path), stat.st_size, stat.st_mtime_ns, video) if stat else None
    if key is not None and key in _DURATION_CACHE:
        return _DURATION_CACHE[key]
    probe = probe_existing_video_duration_seconds if video else probe_existing_audio_duration_seconds
    seconds = await probe(path)
    if key is not None:
        if len(_DURATION_CACHE) >= _DURATION_CACHE_MAX:
            _DURATION_CACHE.pop(next(iter(_DURATION_CACHE)))
        _DURATION_CACHE[key] = seconds
    return seconds


async def _duration_us(path: Path | None, *, video: bool) -> int | None:
    if path is None:
        return None
    seconds = await _probed_seconds(path, video=video)
    # Keep measured durations at microsecond precision and round to seconds only on output, to avoid accumulated per-clip rounding drift.
    # 实测时长保留微秒精度，输出时再规整为秒，避免逐段舍入累积漂移。
    return round(seconds * MICROSECONDS_PER_SECOND) if seconds is not None and seconds > 0 else None


async def _unit_media(project_path: Path, current: dict[str, dict[str, int]], resource_type: str, unit_id: str) -> UnitMedia:
    video = await asyncio.to_thread(_current_file, project_path, current, resource_type, unit_id)
    narration = await asyncio.to_thread(_current_file, project_path, current, "audio", unit_id)
    video_duration, narration_duration = await asyncio.gather(
        _duration_us(video[1] if video else None, video=True),
        _duration_us(narration[1] if narration else None, video=False),
    )
    return UnitMedia(
        video_version=video[0] if video else None,
        video_duration_us=video_duration,
        narration_duration_us=narration_duration,
    )


_PROBE_CONCURRENCY = 4


async def load_episode_sources(
    projects: ProjectManager, project_name: str, script: EpisodeScriptUnits, unit_ids: set[str]
) -> EpisodeSources:
    """Read the current video and narration audio of the video units in ``unit_ids`` still in the script, the project's narration delivery, and the project's BGMs.

    读取 ``unit_ids`` 中仍在脚本里的视频单元的 current 视频与旁白配音，项目的旁白交付方式，以及项目里的 BGM。"""

    def snapshot() -> tuple[Path, dict[str, Any], dict[str, dict[str, int]]]:
        project_path = projects.get_project_path(project_name)
        return project_path, projects.load_project(project_name), VersionManager(project_path).current_versions()

    project_path, project, current = await asyncio.to_thread(snapshot)
    wanted = [unit.unit_id for unit in script.units if unit.unit_id in unit_ids]
    limiter = asyncio.Semaphore(_PROBE_CONCURRENCY)

    async def probe(unit_id: str) -> UnitMedia:
        async with limiter:
            return await _unit_media(project_path, current, script.video_resource_type, unit_id)

    media = await asyncio.gather(*(probe(unit_id) for unit_id in wanted))
    return EpisodeSources(
        script=script,
        media=dict(zip(wanted, media, strict=True)),
        tts_narration=project_narration_delivery(project) == USE_TTS,
        bgm=await asyncio.to_thread(_present_bgm, project_path, project),
    )


def _present_bgm(project_path: Path, project: Mapping[str, Any]) -> dict[str, BgmMedia]:
    return {
        track.id: BgmMedia(name=track.name, duration_us=track.duration_us)
        for track in read_bgm_library(project).values()
        if (project_path / track.file).is_file()
    }


__all__ = [
    "BgmMedia",
    "EpisodeScriptUnits",
    "EpisodeSources",
    "ScriptUnit",
    "UnitMedia",
    "load_episode_script_units",
    "load_episode_sources",
]
