"""Execute the final cut render plan with the bundled ffmpeg and verify the result.

Picture is rendered in segments split at hard cuts: within a segment each clip is scaled and padded to the project
canvas and normalised to a fixed frame rate; after taking a fixed number of source frames, stills of the edge frames
fill the gaps left by freeze extensions and frames borrowed for transitions; non-overlapping transitions fade in/out
at the clip ends, overlapping transitions use ``xfade`` to cross-dissolve within the window around the cut. With
burned-in subtitles each segment shifts picture time back to final-cut time and hands rendering to libass with the
whole episode's ASS document. All segments are encoded with the same parameters and finally joined losslessly with
``-c copy``. Audio is not segmented: the episode's original audio (by clip volume and frame boundaries), narration
audio (narrated variant only, from the start of its carrying clip) and BGM (from the clip start, loudness gain times
clip volume, with fades) are mixed once and encoded once, then muxed with the joined picture, avoiding gaps and
accumulated drift that per-segment AAC priming would cause at segment boundaries. The summed tracks pass through a
limiter first, so high-gain BGM stacked with original audio and narration never exceeds full scale. Narration overruns
are rendered as is: overlaps play simultaneously, and anything past the end is cut off with the final cut.
"""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from lib.final_cut.errors import FinalCutError
from lib.final_cut.render_plan import PlannedClip, RenderPlan, RenderSegment
from lib.final_cut.subtitles import BurnedSubtitle, ass_document
from lib.infra.async_thread import run_sync_transaction
from lib.infra.ffmpeg import local_file_input
from lib.infra.media_probe import MediaProbeError, probe_media
from lib.infra.subprocess_deadline import (
    DEFAULT_TERMINATE_GRACE_SECONDS,
    Spawner,
    SubprocessDeadlineExceeded,
    run_with_deadline,
)
from lib.subtitle_style.font import SUBTITLE_FONT_FILE

AUDIO_SAMPLE_RATE = 48_000

MIX_LIMIT = 0.891251
"""混音限幅器的上限（线性幅度，约 −1 dBFS），给 AAC 编码的峰值过冲留出余量。"""

ACCEPTANCE_TOLERANCE_SECONDS = 0.1
"""验收时音视频流时长与剪辑时间线时长之间允许的最大偏差。"""

SUBTITLE_DOCUMENT = "subtitles.ass"
SUBTITLE_FONTS_DIR = "fonts"
"""烧入字幕时 ASS 文档与字体在工作目录里的相对路径；画面渲染以工作目录为当前目录，滤镜参数不必转义路径。"""

_STDERR_TAIL = 2000


@dataclass(frozen=True, slots=True)
class RenderDeadlines:
    """Deadline for each ffmpeg subprocess step: a fixed floor plus a margin scaled by duration (seconds)."""

    floor: float = 120.0
    per_output_second: float = 20.0
    grace: float = DEFAULT_TERMINATE_GRACE_SECONDS

    def for_seconds(self, seconds: float) -> float:
        return self.floor + self.per_output_second * seconds


DEFAULT_RENDER_DEADLINES = RenderDeadlines()


def _base_args(ffmpeg: str) -> list[str]:
    return [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error", "-y"]


def _seconds(microseconds: int) -> str:
    return f"{microseconds / 1_000_000:.6f}"


def _frames_seconds(frames: int, fps: int) -> str:
    return f"{frames / fps:.6f}"


def _clip_chain(index: int, planned: PlannedClip, plan: RenderPlan) -> str:
    """Picture filter chain for one clip: normalise canvas and frame rate, cut out the needed source frames, pad both ends with edge-frame freezes, then add fades."""
    profile = plan.profile
    width, height = profile.width, profile.height
    source_frames = planned.lead.source_frames + planned.source_frames + planned.trail.source_frames
    filters = [
        f"fps={profile.fps}",
        f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2",
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black",
        "setsar=1",
        "format=yuv420p",
        f"trim=end_frame={max(source_frames, 1)}",
        f"tpad=start_mode=clone:start={planned.lead.freeze_frames}:stop_mode=clone:stop=-1",
        # tpad output does not declare a frame rate while xfade requires constant frame rate input; re-declare it on the endless padded stream, then cut off by frame count.
        f"fps={profile.fps}",
        f"trim=end_frame={planned.stream_frames}",
    ]
    if planned.fade_in is not None:
        filters.append(f"fade=t=in:s=0:n={planned.fade_in.frames}:c={planned.fade_in.color}")
    if planned.fade_out is not None:
        start = planned.stream_frames - planned.fade_out.frames
        filters.append(f"fade=t=out:s={start}:n={planned.fade_out.frames}:c={planned.fade_out.color}")
    return f"[{index}:v:0]{','.join(filters)}[v{index}]"


@dataclass(frozen=True, slots=True)
class NarrationInput:
    """A piece of narration audio mixed into the episode audio: played in full from final-cut time ``start_us``."""

    path: Path
    start_us: int


@dataclass(frozen=True, slots=True)
class BgmInput:
    """A piece of BGM mixed into the episode audio: take ``duration_us`` from the BGM's ``source_in_us`` and place it at final-cut time ``start_us``.

    ``volume`` is already loudness gain times clip volume; fades in microseconds, 0 means none.
    """

    path: Path
    start_us: int
    source_in_us: int
    duration_us: int
    volume: float
    fade_in_us: int
    fade_out_us: int


def _bgm_chain(index: int, bgm: BgmInput, start_sample: int) -> str:
    filters = [
        f"aresample={AUDIO_SAMPLE_RATE}",
        "aformat=sample_fmts=fltp:channel_layouts=stereo",
        f"atrim=end_sample={bgm.duration_us * AUDIO_SAMPLE_RATE // 1_000_000}",
        "asetpts=PTS-STARTPTS",
        f"volume={bgm.volume:.6f}",
    ]
    if bgm.fade_in_us > 0:
        filters.append(f"afade=t=in:st=0:d={_seconds(bgm.fade_in_us)}")
    if bgm.fade_out_us > 0:
        filters.append(f"afade=t=out:st={_seconds(bgm.duration_us - bgm.fade_out_us)}:d={_seconds(bgm.fade_out_us)}")
    filters.append(f"adelay=delays={start_sample}S:all=1")
    return f"[{index}:a:0]{','.join(filters)}[a{index}]"


def segment_args(
    ffmpeg: str,
    segment: RenderSegment,
    plan: RenderPlan,
    output: Path,
    *,
    burn_subtitles: bool = False,
    extra_video_args: Sequence[str] = (),
) -> list[str]:
    """Picture render arguments for one segment: picture only, cut off exactly by frame count.

    With ``burn_subtitles`` the ASS document and fonts in the working directory are referenced by relative path, so it must run with the working directory as cwd.


    ``extra_video_args`` go after the encoder settings (the Edit view's stream pieces turn B-frames off).
    """
    fps = plan.profile.fps
    inputs: list[str] = []
    chains: list[str] = []
    for index, planned in enumerate(segment.clips):
        lead_us = planned.lead.source_frames * 1_000_000 // fps
        inputs += [
            "-ss",
            _seconds(max(planned.clip.source_in_us - lead_us, 0)),
            *local_file_input(planned.clip.video_path),
        ]
        chains.append(_clip_chain(index, planned, plan))
    label = "[v0]"
    for index, crossfade in enumerate(segment.crossfades, start=1):
        joined = f"[x{index}]"
        chains.append(
            f"{label}[v{index}]xfade=transition={crossfade.effect}:duration={_frames_seconds(crossfade.frames, fps)}"
            f":offset={_frames_seconds(crossfade.offset_frames, fps)}{joined}"
        )
        label = joined
    if burn_subtitles:
        # libass picks subtitles by picture time: first shift segment time to final-cut time, then shift back to segment time after burning in.
        offset = _frames_seconds(segment.start_frame, fps)
        chains.append(
            f"{label}setpts=PTS+{offset}/TB,subtitles=f={SUBTITLE_DOCUMENT}:fontsdir={SUBTITLE_FONTS_DIR},"
            "setpts=PTS-STARTPTS[subtitled]"
        )
        label = "[subtitled]"
    return [
        *_base_args(ffmpeg),
        *inputs,
        "-filter_complex",
        ";".join(chains),
        "-map",
        label,
        "-an",
        "-sn",
        "-dn",
        "-frames:v",
        str(segment.frames),
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(fps),
        *extra_video_args,
        "-f",
        "mp4",
        str(output),
    ]


def _samples(frames: int, fps: int) -> int:
    return frames * AUDIO_SAMPLE_RATE // fps


def _audible(planned: PlannedClip) -> bool:
    return planned.clip.has_audio and planned.clip.source_volume > 0 and planned.source_frames > 0


def audio_mix_args(
    ffmpeg: str,
    plan: RenderPlan,
    output: Path,
    *,
    narrations: Sequence[NarrationInput] = (),
    bgm: Sequence[BgmInput] = (),
) -> list[str]:
    """Episode mix arguments: silence as the base; each clip with audio is placed at frame boundaries and scaled by its
    original audio volume; narration audio is added at original volume from the frame boundary of its start; BGM is
    added from the frame boundary of its start with gain, volume and fades; the sum is limited and the whole is cut to the final cut duration.
    """
    fps = plan.profile.fps
    total_samples = _samples(plan.total_frames, fps)
    inputs: list[str] = ["-f", "lavfi", "-i", f"anullsrc=r={AUDIO_SAMPLE_RATE}:cl=stereo"]
    chains = [f"[0:a]atrim=end_sample={total_samples}[base]"]
    labels = ["[base]"]
    for planned in (item for item in plan.clips if _audible(item)):
        index = len(labels)
        inputs += ["-ss", _seconds(planned.clip.source_in_us), *local_file_input(planned.clip.video_path)]
        chains.append(
            f"[{index}:a:0]aresample={AUDIO_SAMPLE_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"atrim=end_sample={_samples(planned.source_frames, fps)},asetpts=PTS-STARTPTS,"
            f"volume={planned.clip.source_volume:.4f},"
            f"adelay=delays={_samples(planned.start_frame, fps)}S:all=1[a{index}]"
        )
        labels.append(f"[a{index}]")
    for narration in narrations:
        index = len(labels)
        inputs += local_file_input(narration.path)
        start = _samples(plan.profile.frame_at(narration.start_us), fps)
        chains.append(
            f"[{index}:a:0]aresample={AUDIO_SAMPLE_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"asetpts=PTS-STARTPTS,adelay=delays={start}S:all=1[a{index}]"
        )
        labels.append(f"[a{index}]")
    for item in bgm:
        index = len(labels)
        inputs += ["-ss", _seconds(item.source_in_us), *local_file_input(item.path)]
        chains.append(_bgm_chain(index, item, _samples(plan.profile.frame_at(item.start_us), fps)))
        labels.append(f"[a{index}]")
    if len(labels) == 1:
        chains = [f"[0:a]atrim=end_sample={total_samples}[mix]"]
    else:
        chains.append(
            f"{''.join(labels)}amix=inputs={len(labels)}:duration=first:normalize=0:dropout_transition=0,"
            # Only squash peaks over the limit: disable auto level and compensate the lookahead delay so the whole track does not shift later.
            f"alimiter=limit={MIX_LIMIT}:level=false:latency=true,"
            f"atrim=end_sample={total_samples}[mix]"
        )
    return [
        *_base_args(ffmpeg),
        *inputs,
        "-filter_complex",
        ";".join(chains),
        "-map",
        "[mix]",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        str(AUDIO_SAMPLE_RATE),
        "-f",
        "mp4",
        str(output),
    ]


def mux_args(ffmpeg: str, concat_list: Path, audio: Path, output: Path) -> list[str]:
    """Join the segments' picture losslessly and mux it with the episode mix into the final cut."""
    return [
        *_base_args(ffmpeg),
        "-f",
        "concat",
        "-safe",
        "0",
        *local_file_input(concat_list),
        *local_file_input(audio),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(output),
    ]


async def _run(
    args: list[str], *, deadline: float, grace: float, spawn: Spawner | None, output: Path, cwd: Path | None = None
) -> None:
    try:
        result = await run_with_deadline(
            args,
            deadline_seconds=deadline,
            grace=grace,
            capture_stderr=True,
            cleanup_paths=(output,),
            spawn=spawn,
            cwd=cwd,
        )
    except SubprocessDeadlineExceeded:
        raise FinalCutError("final_cut_render_failed", f"ffmpeg render timed out: {output.name}") from None
    if result.returncode != 0:
        stderr = result.stderr.decode(errors="replace").strip()[-_STDERR_TAIL:]
        raise FinalCutError(
            "final_cut_render_failed",
            f"ffmpeg render failed (exit code {result.returncode}): {stderr}",
            returncode=result.returncode,
        )


async def render_plan_to_file(
    ffmpeg: str,
    plan: RenderPlan,
    output: Path,
    workspace: Path,
    *,
    narrations: Sequence[NarrationInput] = (),
    bgm: Sequence[BgmInput] = (),
    subtitles: Sequence[BurnedSubtitle] | None = None,
    deadlines: RenderDeadlines = DEFAULT_RENDER_DEADLINES,
    spawn: Spawner | None = None,
) -> None:
    """Execute the render plan: render picture segment by segment, mix the episode audio, then join and mux into ``output``; intermediate files go only to ``workspace``.

    When ``subtitles`` is not None, subtitles are burned in (it may be empty); ``narrations`` and ``bgm`` are the narration audio and BGM to mix into the episode audio.
    """
    fps = plan.profile.fps
    burn = subtitles is not None
    if subtitles is not None:
        await run_sync_transaction(_stage_subtitles, workspace, ass_document(subtitles, plan.profile))
    segment_files: list[Path] = []
    for index, segment in enumerate(plan.segments):
        segment_file = workspace / f"segment_{index:04d}.mp4"
        await _run(
            segment_args(ffmpeg, segment, plan, segment_file, burn_subtitles=burn),
            deadline=deadlines.for_seconds(segment.frames / fps),
            grace=deadlines.grace,
            spawn=spawn,
            output=segment_file,
            cwd=workspace if burn else None,
        )
        segment_files.append(segment_file)
    audio_file = workspace / "audio.m4a"
    await _run(
        audio_mix_args(ffmpeg, plan, audio_file, narrations=narrations, bgm=bgm),
        deadline=deadlines.for_seconds(plan.duration_seconds),
        grace=deadlines.grace,
        spawn=spawn,
        output=audio_file,
    )
    concat_list = workspace / "segments.txt"
    await run_sync_transaction(
        concat_list.write_text, "".join(f"file '{path.name}'\n" for path in segment_files), encoding="utf-8"
    )
    await _run(
        mux_args(ffmpeg, concat_list, audio_file, output),
        deadline=deadlines.for_seconds(plan.duration_seconds / 10),
        grace=deadlines.grace,
        spawn=spawn,
        output=output,
    )


def _stage_subtitles(workspace: Path, document: str) -> None:
    """Put the ASS document and bundled font into the working directory; the font is hard-linked when possible, copied across volumes."""
    (workspace / SUBTITLE_DOCUMENT).write_text(document, encoding="utf-8")
    fonts = workspace / SUBTITLE_FONTS_DIR
    fonts.mkdir(exist_ok=True)
    target = fonts / SUBTITLE_FONT_FILE.name
    try:
        target.hardlink_to(SUBTITLE_FONT_FILE)
    except OSError:
        shutil.copyfile(SUBTITLE_FONT_FILE, target)


@dataclass(frozen=True, slots=True)
class FinalCutAcceptance:
    """Final cut verification result: the duration the edit timeline should have and the measured audio/video stream durations (seconds)."""

    expected_duration: float
    video_duration: float
    audio_duration: float
    tolerance: float = ACCEPTANCE_TOLERANCE_SECONDS


async def accept_final_cut(path: Path, plan: RenderPlan, *, spawn: Spawner | None = None) -> FinalCutAcceptance:
    """Verify the final cut via the media probe: audio and video streams present, both durations within tolerance of the edit timeline duration."""
    try:
        probe = await probe_media(path, spawn=spawn)
    except MediaProbeError as exc:
        raise FinalCutError("final_cut_acceptance_failed", f"Final cut cannot be probed: {exc}") from exc
    video = probe.first_stream("video")
    audio = probe.first_stream("audio")
    if video is None or video.duration_seconds is None or audio is None or audio.duration_seconds is None:
        raise FinalCutError(
            "final_cut_acceptance_failed",
            "Final cut is missing its video or audio stream",
            has_video=video is not None,
            has_audio=audio is not None,
        )
    acceptance = FinalCutAcceptance(
        expected_duration=round(plan.duration_seconds, 3),
        video_duration=round(video.duration_seconds, 3),
        audio_duration=round(audio.duration_seconds, 3),
    )
    worst = max(
        abs(video.duration_seconds - plan.duration_seconds), abs(audio.duration_seconds - plan.duration_seconds)
    )
    if worst > ACCEPTANCE_TOLERANCE_SECONDS:
        raise FinalCutError(
            "final_cut_acceptance_failed",
            f"Final cut duration is off beyond tolerance: expected {acceptance.expected_duration} s, "
            f"video {acceptance.video_duration} s, audio {acceptance.audio_duration} s",
            expected_duration=acceptance.expected_duration,
            video_duration=acceptance.video_duration,
            audio_duration=acceptance.audio_duration,
        )
    return acceptance



STREAM_VIDEO_ARGS = ("-bf", "0", "-crf", "23", "-maxrate", "2M", "-bufsize", "4M", "-g", "15")
"""Stream pieces' picture: no B-frames (every piece starts exactly at its first frame), and preview weight. At the
final cut's quality a piece averaged 6.8 Mbit/s (up to 10): on a 3 Mbit/s link the stream downloaded slower than it
plays, and the downloads starved the clip player meanwhile. A keyframe every half second: with x264's default (one
per \~8 s) a seek decoded up to 8 s of frames first, 25-490 ms depending on where it landed. These options come
last, so they override the final cut's ``-crf``."""
STREAM_FRAGMENT_FLAGS = "+frag_keyframe+empty_moov+default_base_moof+delay_moov"
"""Fragmented MP4 for Media Source Extensions: the Edit view appends the pieces to one ``<video>``. ``delay_moov``
keeps the picture on its exact frame times: without it the packager shifts the video to make room for the AAC
encoder's 1024-sample start-up delay (frame 1 at 0.0547 s instead of 0.0333 s), every piece ran 21 ms long and its
last frame fell outside its slot: one frame lost at every cut."""


def stream_piece_mux_args(ffmpeg: str, video: Path, audio: Path | None, output: Path) -> list[str]:
    """Package one stream piece: its picture and its audio (none: picture only), copied, as fragmented MP4."""
    return [
        *_base_args(ffmpeg),
        *local_file_input(video),
        *(local_file_input(audio) if audio is not None else []),
        "-map",
        "0:v:0",
        *(["-map", "1:a:0"] if audio is not None else []),
        "-c",
        "copy",
        "-movflags",
        STREAM_FRAGMENT_FLAGS,
        "-f",
        "mp4",
        str(output),
    ]


async def render_stream_piece(
    ffmpeg: str,
    segment: RenderSegment,
    plan: RenderPlan,
    output: Path,
    workspace: Path,
    *,
    deadlines: RenderDeadlines = DEFAULT_RENDER_DEADLINES,
    spawn: Spawner | None = None,
    with_sound: bool = True,
) -> None:
    """Render one segment of ``plan`` as a self-contained stream piece for the Edit view's gapless playback.

    The picture is the final cut's segment (same trims, holds, fades and crossfades) without B-frames, so every piece
    starts exactly at its first frame (a leading timestamp offset left holes in Firefox's buffer). The audio is the
    final cut's mix of the segment's own clips (original sound at the clips' volumes, frame-aligned, padded with
    silence to the segment's length); narration and BGM stay with the player. Pieces rendered with one plan share
    their encoder settings, so the browser's decoder runs through them without restarting. ``with_sound`` False
    (the whole timeline has no clip sound): picture only, so the browser runs no audio output for the stream.
    """
    fps = plan.profile.fps
    alone = RenderPlan(profile=plan.profile, segments=(segment.at_zero(),), total_frames=segment.frames)
    seconds = segment.frames / fps
    video = workspace / "video.mp4"
    audio = workspace / "audio.m4a"
    await _run(
        segment_args(ffmpeg, alone.segments[0], alone, video, extra_video_args=STREAM_VIDEO_ARGS),
        deadline=deadlines.for_seconds(seconds),
        grace=deadlines.grace,
        spawn=spawn,
        output=video,
    )
    if with_sound:
        await _run(
            audio_mix_args(ffmpeg, alone, audio),
            deadline=deadlines.for_seconds(seconds),
            grace=deadlines.grace,
            spawn=spawn,
            output=audio,
        )
    await _run(
        stream_piece_mux_args(ffmpeg, video, audio if with_sound else None, output),
        deadline=deadlines.for_seconds(seconds / 10),
        grace=deadlines.grace,
        spawn=spawn,
        output=output,
    )

__all__ = [
    "ACCEPTANCE_TOLERANCE_SECONDS",
    "AUDIO_SAMPLE_RATE",
    "DEFAULT_RENDER_DEADLINES",
    "BgmInput",
    "FinalCutAcceptance",
    "NarrationInput",
    "RenderDeadlines",
    "STREAM_FRAGMENT_FLAGS",
    "accept_final_cut",
    "audio_mix_args",
    "mux_args",
    "render_plan_to_file",
    "render_stream_piece",
    "segment_args",
    "stream_piece_mux_args",
]
