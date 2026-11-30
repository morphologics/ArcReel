"""MP4 faststart: move moov before mdat so browsers can start playback and seek as soon as they have the file head.

Provider final videos and user-uploaded videos often put moov (the index) at the end of the file: the encoder
accumulates the index while writing mdat and writes moov only at the end. For such files the browser must first make
a Range request to the file end to get the index before playback can start.

The check only reads top-level box headers (8~16 bytes each), no ffmpeg run; when needed, the bundled ffmpeg remuxes
with ``-c copy -movflags +faststart`` (no re-encode) and the original file is replaced atomically.

Always best effort: bundled ffmpeg unavailable, remux failure or timeout all keep the original file and log, without
failing generation or upload; only cancellation propagates as usual.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from lib.infra.async_thread import run_sync_transaction
from lib.infra.ffmpeg import FfmpegUnavailableError, ffmpeg_executable, local_file_input
from lib.infra.subprocess_deadline import DEFAULT_TERMINATE_GRACE_SECONDS, Spawner, run_with_deadline

logger = logging.getLogger(__name__)

#: Extensions that get faststart: mp4 / mov / m4v all belong to the ISO BMFF container family
FASTSTART_SUFFIXES: frozenset[str] = frozenset({".mp4", ".mov", ".m4v"})

#: Remux only copies streams, time depends on disk throughput; leaves ample headroom for the 2 GiB artifact limit too
DEFAULT_REMUX_DEADLINE_SECONDS = 300.0

#: Top-level box traversal limit: normal files have only a few top-level boxes; exceeding it counts as unrecognizable, no processing
_MAX_TOP_LEVEL_BOXES = 4096

_BOX_HEADER_BYTES = 8
_LARGE_SIZE_BYTES = 8
_QUICKTIME_BRAND = b"qt  "


@dataclass(frozen=True, slots=True)
class Mp4Layout:
    """Layout verdict of the top-level boxes."""

    major_brand: bytes | None
    """``ftyp`` 的主品牌；首个 box 不是 ``ftyp``（老式 QuickTime）时为 None。"""
    moov_first: bool
    """moov 是否位于首个 mdat 之前。"""

    @property
    def muxer(self) -> str:
        """ffmpeg muxer for the remux: QuickTime stays mov, everything else becomes mp4."""
        if self.major_brand is None or self.major_brand == _QUICKTIME_BRAND:
            return "mov"
        return "mp4"


def _read_box_header(handle: BinaryIO, offset: int, file_size: int) -> tuple[bytes, int] | None:
    """Read the box header at ``offset``, return (type, total box length); return None for an incomplete header or invalid length."""
    handle.seek(offset)
    header = handle.read(_BOX_HEADER_BYTES)
    if len(header) < _BOX_HEADER_BYTES:
        return None
    size = int.from_bytes(header[:4], "big")
    box_type = header[4:]
    if size == 1:
        large = handle.read(_LARGE_SIZE_BYTES)
        if len(large) < _LARGE_SIZE_BYTES:
            return None
        size = int.from_bytes(large, "big")
        if size < _BOX_HEADER_BYTES + _LARGE_SIZE_BYTES:
            return None
    elif size == 0:
        size = file_size - offset
    elif size < _BOX_HEADER_BYTES:
        return None
    if offset + size > file_size:
        return None
    return box_type, size


def _read_major_brand(handle: BinaryIO, offset: int) -> bytes | None:
    handle.seek(offset + _BOX_HEADER_BYTES)
    brand = handle.read(4)
    return brand if len(brand) == 4 else None


def read_mp4_layout(path: Path) -> Mp4Layout | None:
    """Parse top-level boxes and decide whether moov comes before mdat.

    Returns None when the file is not recognizable ISO BMFF (truncated box header, length out of range) or lacks moov /
    mdat, and the caller then does nothing. Synchronous blocking read; async callers run it in a thread.
    """
    file_size = path.stat().st_size
    major_brand: bytes | None = None
    moov_index: int | None = None
    mdat_index: int | None = None
    offset = 0
    with open(path, "rb") as handle:
        for index in range(_MAX_TOP_LEVEL_BOXES):
            if offset >= file_size:
                return None
            parsed = _read_box_header(handle, offset, file_size)
            if parsed is None:
                return None
            box_type, size = parsed
            if index == 0 and box_type == b"ftyp" and size >= _BOX_HEADER_BYTES + 4:
                # major brand follows the box header directly; if it doesn't fit, treat as absent, don't read past into the next box
                major_brand = _read_major_brand(handle, offset)
            elif box_type == b"moov" and moov_index is None:
                moov_index = index
            elif box_type == b"mdat" and mdat_index is None:
                mdat_index = index
            if moov_index is not None and mdat_index is not None:
                return Mp4Layout(major_brand=major_brand, moov_first=moov_index < mdat_index)
            offset += size
    return None


async def ensure_faststart(
    path: Path,
    *,
    deadline_seconds: float = DEFAULT_REMUX_DEADLINE_SECONDS,
    grace: float = DEFAULT_TERMINATE_GRACE_SECONDS,
    resolve_ffmpeg: Callable[[], str] = ffmpeg_executable,
    spawn: Spawner | None = None,
) -> bool:
    """When moov is after mdat, remux ``path`` to faststart in place; return whether a replacement happened.

    The remux first writes a unique temp file in the same dir and only atomically replaces ``path`` after verifying the
    output really has moov first; any failure keeps the original file, deletes the temp file and logs. ``path`` may have
    no extension (e.g. a downloading ``.part``); the muxer format is set explicitly from the ``ftyp`` brand.

    Raises:
        asyncio.CancelledError: the task was cancelled; subprocess and temp file are cleaned up, the original file is unchanged.



    Raises:
    """
    try:
        layout = await asyncio.to_thread(read_mp4_layout, path)
    except OSError:
        logger.warning("Failed to read the video box layout, skipping faststart: %s", path, exc_info=True)
        return False
    if layout is None or layout.moov_first:
        return False

    try:
        ffmpeg = resolve_ffmpeg()
    except FfmpegUnavailableError as exc:
        logger.info("Bundled ffmpeg unavailable, skipping faststart (the video must download to the end before playback): %s", exc)
        return False

    temp_path = path.with_name(f".{path.name}.{uuid4().hex}.faststart")
    try:
        result = await run_with_deadline(
            [
                ffmpeg,
                "-nostdin",
                "-hide_banner",
                "-v",
                "error",
                "-y",
                *local_file_input(path),
                "-map",
                "0",
                "-ignore_unknown",
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                "-f",
                layout.muxer,
                str(temp_path),
            ],
            deadline_seconds=deadline_seconds,
            grace=grace,
            cleanup_paths=[temp_path],
            spawn=spawn,
        )
        if result.returncode != 0:
            logger.warning("faststart remux failed (exit code %s), keeping the original file: %s", result.returncode, path)
            return False
        remuxed = await asyncio.to_thread(read_mp4_layout, temp_path)
        if remuxed is None or not remuxed.moov_first:
            logger.warning("faststart remux output still does not have moov first, keeping the original file: %s", path)
            return False
        await run_sync_transaction(os.replace, temp_path, path)
        return True
    except Exception:
        logger.warning("faststart remux error, keeping the original file: %s", path, exc_info=True)
        return False
    finally:
        # A cleanup failure (e.g. temp file held by another process) is only logged, so the best-effort remux doesn't raise or mask cancellation
        try:
            # hard-delete: temp -- faststart 重封装的临时文件
            await run_sync_transaction(temp_path.unlink, missing_ok=True)
        except OSError:
            logger.warning("Failed to clean up the faststart temp file: %s", temp_path, exc_info=True)
