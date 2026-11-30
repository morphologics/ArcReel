"""Video frame extraction (first-frame thumbnail"""

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from lib.infra.async_thread import run_sync_transaction
from lib.infra.ffmpeg import FfmpegUnavailableError, ffmpeg_executable, local_file_input
from lib.infra.media_probe import MediaProbeError, probe_media
from lib.infra.subprocess_deadline import (
    DEFAULT_TERMINATE_GRACE_SECONDS,
    Spawner,
    SubprocessDeadlineExceeded,
    run_with_deadline,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FrameExtractionDeadlines:
    """Per-operation deadlines (seconds) for ffmpeg subprocesses."""

    probe: float = 30.0
    """只解复用读包数（媒体探测）。"""
    extract: float = 120.0
    """抽取单帧（首帧缩略图 / 按帧号定位）。"""
    count_frames: float = 300.0
    """全量解码计帧。"""
    grace: float = DEFAULT_TERMINATE_GRACE_SECONDS
    """terminate 后等待退出的宽限期，超出即 kill。"""


DEFAULT_DEADLINES = FrameExtractionDeadlines()

VIDEO_THUMBNAIL_MAX_EDGE = 1280
VIDEO_THUMBNAIL_SCALE_FILTER = (
    f"scale=w='if(gte(iw,ih),min({VIDEO_THUMBNAIL_MAX_EDGE},iw),-2)'"
    f":h='if(gte(iw,ih),-2,min({VIDEO_THUMBNAIL_MAX_EDGE},ih))'"
)


async def extract_video_thumbnail(
    video_path: Path,
    thumbnail_path: Path,
    *,
    deadlines: FrameExtractionDeadlines = DEFAULT_DEADLINES,
    spawn: Spawner | None = None,
) -> Path | None:
    """
    Extract the first frame of a video with ffmpeg as a JPEG thumbnail, shrinking the long edge to at most
    ``VIDEO_THUMBNAIL_MAX_EDGE`` (never upscaling).

    Args:
        video_path: video file path
        thumbnail_path: output thumbnail path

    Returns:
        thumbnail path (success) or None (failure / bundled ffmpeg unavailable)

    Note:
        Returns None when the bundled ffmpeg is unavailable, so callers take the existing "don't write the
        video_thumbnail field" branch; for a frontend ``<video poster>`` with an empty poster the browser natively
        renders the first frame from the video stream, no server-side placeholder needed.


    Args:

    Returns:

    Note:
    """
    if not await asyncio.to_thread(video_path.exists):
        return None

    try:
        ffmpeg = ffmpeg_executable()
    except FfmpegUnavailableError as exc:
        logger.info("bundled ffmpeg unavailable, skipping thumbnail extraction (the front end grabs the first frame): %s", exc)
        return None

    await asyncio.to_thread(thumbnail_path.parent.mkdir, parents=True, exist_ok=True)

    try:
        written = await _run_ffmpeg_to_output(
            [
                ffmpeg,
                "-nostdin",
                "-y",
                *local_file_input(video_path),
                "-vframes",
                "1",
                "-vf",
                VIDEO_THUMBNAIL_SCALE_FILTER,
                "-q:v",
                "2",
            ],
            thumbnail_path,
            deadlines=deadlines,
            spawn=spawn,
        )
        return thumbnail_path if written else None
    except Exception:
        logger.warning("failed to extract video thumbnail: %s", video_path, exc_info=True)
        return None


async def _probe_frame_count(
    ffmpeg: str,
    video_path: Path,
    *,
    count_frames: bool,
    deadlines: FrameExtractionDeadlines,
    spawn: Spawner | None,
) -> int | None:
    """
    Read the frame count of the first video stream.

    count_frames=False: only demux and count video packets, fast, but for a few codecs the packet count differs from the
    frame count.
    count_frames=True: full decode to count frames, exact but slow.
    """
    if not count_frames:
        try:
            probe = await probe_media(video_path, deadline_seconds=deadlines.probe, grace=deadlines.grace, spawn=spawn)
        except (MediaProbeError, OSError):
            return None
        video = probe.first_stream("video")
        return video.packet_count if video is not None else None

    try:
        result = await run_with_deadline(
            [
                ffmpeg,
                "-nostdin",
                "-hide_banner",
                "-v",
                "error",
                "-nostats",
                "-progress",
                "pipe:1",
                *local_file_input(video_path),
                "-map",
                "0:v:0",
                "-f",
                "null",
                "-",
            ],
            deadline_seconds=deadlines.count_frames,
            grace=deadlines.grace,
            capture_stdout=True,
            spawn=spawn,
        )
    except SubprocessDeadlineExceeded:
        logger.warning("frame-count decode timed out: %s", video_path)
        return None
    except (FileNotFoundError, OSError):
        return None

    if result.returncode != 0:
        return None

    frames = [line.removeprefix("frame=") for line in result.stdout.decode().splitlines() if line.startswith("frame=")]
    try:
        return int(frames[-1]) if frames else None
    except ValueError:
        return None


async def _run_ffmpeg_to_output(
    args: list[str],
    output_path: Path,
    *,
    deadlines: FrameExtractionDeadlines,
    spawn: Spawner | None,
) -> bool:
    """ffmpeg first writes a separate temp file in the same dir (unique per call), and only atomically replaces ``output_path`` on success with non-empty output; failure or timeout leaves existing artifacts untouched.

    ``args`` are the ffmpeg args without the output path.
    """
    temp_path = output_path.with_name(f".{output_path.stem}.{uuid4().hex}.tmp{output_path.suffix}")

    result = await run_with_deadline(
        [*args, str(temp_path)],
        deadline_seconds=deadlines.extract,
        grace=deadlines.grace,
        cleanup_paths=[temp_path],
        spawn=spawn,
    )

    return await run_sync_transaction(_promote_temp_output, result.returncode == 0, temp_path, output_path)


def _promote_temp_output(succeeded: bool, temp_path: Path, output_path: Path) -> bool:
    """Atomically replace ``output_path`` when ffmpeg succeeded and the temp file is non-empty; clean up the temp file regardless."""
    try:
        if not succeeded or not temp_path.exists() or temp_path.stat().st_size < 1:
            return False
        temp_path.replace(output_path)
        return True
    finally:
        temp_path.unlink(missing_ok=True)  # hard-delete: temp -- ffmpeg 临时输出


async def _extract_frame_at_index(
    ffmpeg: str,
    video_path: Path,
    output_path: Path,
    frame_index: int,
    *,
    deadlines: FrameExtractionDeadlines,
    spawn: Spawner | None,
) -> bool:
    return await _run_ffmpeg_to_output(
        [
            ffmpeg,
            "-nostdin",
            "-y",
            *local_file_input(video_path),
            "-vf",
            f"select='eq(n\\,{frame_index})'",
            "-fps_mode",
            "vfr",
            "-frames:v",
            "1",
        ],
        output_path,
        deadlines=deadlines,
        spawn=spawn,
    )


async def extract_video_last_frame(
    video_path: Path,
    output_path: Path,
    *,
    deadlines: FrameExtractionDeadlines = DEFAULT_DEADLINES,
    spawn: Spawner | None = None,
) -> Path | None:
    """
    Extract the last frame of a video as a PNG image.

    Get the total frame count first, then locate the last frame with the select filter, avoiding the timestamp
    approximation of ``-sseof``.

    Optimization: first only demux and count video packets (fast); if that frame number yields nothing, fall back to a
    full decode frame count (exact but slow).

    Args:
        video_path: video file path
        output_path: output image path (.png recommended)

    Returns:
        output path (success) or None (failure / bundled ffmpeg unavailable)




    Args:

    Returns:
    """
    if not await asyncio.to_thread(video_path.exists):
        return None

    try:
        ffmpeg = ffmpeg_executable()
    except FfmpegUnavailableError as exc:
        logger.info("bundled ffmpeg unavailable, skipping last-frame extraction: %s", exc)
        return None

    await asyncio.to_thread(output_path.parent.mkdir, parents=True, exist_ok=True)

    total_frames = await _probe_frame_count(ffmpeg, video_path, count_frames=False, deadlines=deadlines, spawn=spawn)
    try:
        if (
            total_frames is not None
            and total_frames > 0
            and await _extract_frame_at_index(
                ffmpeg, video_path, output_path, total_frames - 1, deadlines=deadlines, spawn=spawn
            )
        ):
            return output_path

        total_frames = await _probe_frame_count(ffmpeg, video_path, count_frames=True, deadlines=deadlines, spawn=spawn)
        if total_frames is None or total_frames < 1:
            return None
        if not await _extract_frame_at_index(
            ffmpeg, video_path, output_path, total_frames - 1, deadlines=deadlines, spawn=spawn
        ):
            return None

        return output_path
    except Exception:
        logger.warning("failed to extract video last frame: %s", video_path, exc_info=True)
        return None


async def extract_video_frame_before(
    video_path: Path,
    output_path: Path,
    end_seconds: float,
    *,
    deadlines: FrameExtractionDeadlines = DEFAULT_DEADLINES,
    spawn: Spawner | None = None,
) -> Path | None:
    """
    Extract the last frame before source time ``end_seconds`` as a PNG, i.e. the picture shown when playback stops at that out point.

    Seek to 1 second before the out point and decode sequentially, dropping frames starting no earlier than the out
    point; the rest overwrite the same output file frame by frame, so the last one written is the last frame before the
    out point.

    Returns:
        output path (success) or None (failure / bundled ffmpeg unavailable)



    Returns:
    """
    if end_seconds <= 0 or not await asyncio.to_thread(video_path.exists):
        return None

    try:
        ffmpeg = ffmpeg_executable()
    except FfmpegUnavailableError as exc:
        logger.info("bundled ffmpeg unavailable, skipping out-point frame extraction: %s", exc)
        return None

    await asyncio.to_thread(output_path.parent.mkdir, parents=True, exist_ok=True)
    seek = max(0.0, end_seconds - 1.0)
    try:
        written = await _run_ffmpeg_to_output(
            [
                ffmpeg,
                "-nostdin",
                "-y",
                "-ss",
                f"{seek:.6f}",
                *local_file_input(video_path),
                "-map",
                "0:v:0",
                "-vf",
                f"trim=end={end_seconds - seek:.6f}",
                "-fps_mode",
                "passthrough",
                "-update",
                "1",
            ],
            output_path,
            deadlines=deadlines,
            spawn=spawn,
        )
        return output_path if written else None
    except Exception:
        logger.warning("failed to extract video out-point frame: %s", video_path, exc_info=True)
        return None
