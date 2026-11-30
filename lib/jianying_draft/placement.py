"""Lay out one revision of the edit timeline into clips: pure functions, all times in integer microseconds. Shared by JianYing drafts and the final cut.

Edit clips are placed end to end on the main video track; a trim is only valid for the video version it was based
on; a freeze extension follows the clip as an out-point still. A transition hangs on the preceding clip and only
applies to the cut to the next exported clip: a transition on the last exported clip has no effect. Narration starts
at the start of its carrying clip; on narrated units subtitles follow the narration, otherwise they keep
source-footage time and only the part within the in/out points is shown. BGM is placed by
:func:`lib.edit_timeline.bgm.place_bgm`; its volume is the loudness gain cached at registration times the clip volume.
Narration and subtitles keep their mutual overlaps as is, only truncating what runs past the timeline end; JianYing
drafts use :func:`stack_tracks` to put overlaps on separate tracks, while in the final cut overlapping narration plays
simultaneously and libass pushes subtitles apart. The edit view preview's subtitle placement
(frontend/src/components/canvas/edit/preview-tracks.ts ``placeSubtitles``) takes the same subtitles but shows only one
at a time; change both when changing the placement rules.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Protocol

from lib.bgm.library import BgmSource
from lib.edit_timeline.bgm import place_bgm
from lib.edit_timeline.model import EditClip, EditTimelineContent, Transition
from lib.edit_timeline.readout import effective_source_range_us
from lib.jianying_draft.basis import DraftNarration, DraftUnitBasis


@dataclass(frozen=True, slots=True)
class UnitCue:
    """One subtitle in the asset layer: time relative to the narration start (when following narration) or the video source start."""

    start_us: int
    duration_us: int
    text: str

    @property
    def end_us(self) -> int:
        return self.start_us + self.duration_us


@dataclass(frozen=True, slots=True)
class UnitMaterial:
    """Facts about a video unit as an edit clip's asset layer, taken from its current presentation model.

    ``source_gain`` toggles the provider's original audio (0 if generated without it); ``narration_*`` is given only when the unit is presented in the narrated variant.
    """

    unit_id: str
    video_path: str
    video_version: int
    video_duration_us: int
    source_gain: float
    subtitles: tuple[UnitCue, ...]
    narration_path: str | None = None
    narration_duration_us: int | None = None

    @property
    def subtitles_follow_narration(self) -> bool:
        return self.narration_path is not None


@dataclass(frozen=True, slots=True)
class UnitMaterials:
    """Asset layers of the video units a revision references, plus the asset-layer fingerprints that go into the basis."""

    materials: Mapping[str, UnitMaterial]
    bases: tuple[DraftUnitBasis, ...]


class UnitMaterialUnavailableError(Exception):
    """A video unit currently cannot project an asset layer (e.g. the video has no provable source)."""

    def __init__(self, unit_id: str, message: str) -> None:
        super().__init__(message)
        self.unit_id = unit_id


class UnitMaterialSource(Protocol):
    """Get the asset layer of a video unit referenced by a revision, per narration variant; raises :class:`UnitMaterialUnavailableError` if it cannot.

    Asset layers come from each unit's current presentation model; implemented and injected by the server.
    """

    async def __call__(
        self, project_name: str, *, episode: int, content: EditTimelineContent, narration: DraftNarration
    ) -> UnitMaterials: ...


@dataclass(frozen=True, slots=True)
class PlacedClip:
    """An edit clip on the main video track; when ``hold_us`` > 0 it is followed by an out-point still; ``transition_to_next`` is the transition to the next clip."""

    clip_id: str
    unit_id: str
    video_path: str
    start_us: int
    source_in_us: int
    source_duration_us: int
    volume: float
    hold_us: int
    transition_to_next: Transition | None = None

    @property
    def source_out_us(self) -> int:
        return self.source_in_us + self.source_duration_us

    @property
    def hold_start_us(self) -> int:
        return self.start_us + self.source_duration_us


@dataclass(frozen=True, slots=True)
class PlacedNarration:
    clip_id: str
    audio_path: str
    start_us: int
    duration_us: int

    @property
    def end_us(self) -> int:
        return self.start_us + self.duration_us


@dataclass(frozen=True, slots=True)
class PlacedSubtitle:
    start_us: int
    duration_us: int
    text: str

    @property
    def end_us(self) -> int:
        return self.start_us + self.duration_us


@dataclass(frozen=True, slots=True)
class PlacedBgmAudio:
    """A stretch of the BGM track that actually sounds: ``volume`` is already loudness gain times clip volume; fades in microseconds."""

    clip_id: str
    audio_path: str
    start_us: int
    source_in_us: int
    duration_us: int
    volume: float
    fade_in_us: int
    fade_out_us: int


@dataclass(frozen=True, slots=True)
class DraftPlacement:
    duration_us: int
    clips: tuple[PlacedClip, ...]
    narrations: tuple[PlacedNarration, ...]
    subtitles: tuple[PlacedSubtitle, ...]
    bgm: tuple[PlacedBgmAudio, ...] = ()


def _source_window(clip: EditClip, unit: UnitMaterial) -> tuple[int, int]:
    """Trimmed source range ``[in, out)``: when current is no longer the version the trim was based on, the whole stretch is used."""
    return effective_source_range_us(clip, unit.video_version, unit.video_duration_us)


def _clip_subtitles(clip: PlacedClip, unit: UnitMaterial, *, carries: bool) -> list[PlacedSubtitle]:
    if unit.subtitles_follow_narration:
        if not carries:
            return []
        return [PlacedSubtitle(clip.start_us + cue.start_us, cue.duration_us, cue.text) for cue in unit.subtitles]
    placed: list[PlacedSubtitle] = []
    for cue in unit.subtitles:
        start = max(cue.start_us, clip.source_in_us)
        end = min(cue.end_us, clip.source_out_us)
        if end > start:
            placed.append(PlacedSubtitle(clip.start_us + start - clip.source_in_us, end - start, cue.text))
    return placed


def _within_timeline[T: (PlacedNarration, PlacedSubtitle)](items: list[T], duration_us: int) -> tuple[T, ...]:
    """Sort by start, truncate what runs past the timeline end, drop pieces cut to nothing; mutual overlaps are kept."""
    kept: list[T] = []
    for item in sorted(items, key=lambda item: item.start_us):
        end = min(item.end_us, duration_us)
        if end > item.start_us:
            kept.append(replace(item, duration_us=end - item.start_us))
    return tuple(kept)


def stack_tracks[T: (PlacedNarration, PlacedSubtitle)](items: Sequence[T]) -> tuple[tuple[T, ...], ...]:
    """Distribute possibly overlapping clips over as few tracks as possible with no overlap within a track: by start, put each in the first track that is free, else open a new one."""
    tracks: list[list[T]] = []
    for item in sorted(items, key=lambda item: item.start_us):
        track = next((track for track in tracks if track[-1].end_us <= item.start_us), None)
        if track is None:
            tracks.append([item])
        else:
            track.append(item)
    return tuple(tuple(track) for track in tracks)


def place_timeline(
    content: EditTimelineContent,
    units: Mapping[str, UnitMaterial],
    bgm_sources: Mapping[str, BgmSource] | None = None,
) -> DraftPlacement:
    """Lay out clips from the revision; video units missing from ``units`` (deleted from the script) are skipped when rendering.

    ``bgm_sources`` are the BGMs referenced by the BGM track; BGM clips not among them are not placed (the pre-render check already rejects such timelines).
    """
    clips: list[PlacedClip] = []
    narrations: list[PlacedNarration] = []
    subtitles: list[PlacedSubtitle] = []
    cursor = 0
    for clip in content.clips:
        unit = units.get(clip.unit_id)
        if unit is None:
            continue
        source_in, source_out = _source_window(clip, unit)
        placed = PlacedClip(
            clip_id=clip.id,
            unit_id=clip.unit_id,
            video_path=unit.video_path,
            start_us=cursor,
            source_in_us=source_in,
            source_duration_us=source_out - source_in,
            volume=clip.source_volume * unit.source_gain,
            hold_us=clip.hold_us,
            transition_to_next=clip.transition_to_next,
        )
        clips.append(placed)
        if clip.carries_narration and unit.narration_path is not None and unit.narration_duration_us is not None:
            narrations.append(PlacedNarration(clip.id, unit.narration_path, cursor, unit.narration_duration_us))
        subtitles.extend(_clip_subtitles(placed, unit, carries=clip.carries_narration))
        cursor += placed.source_duration_us + placed.hold_us
    if clips and clips[-1].transition_to_next is not None:
        clips[-1] = replace(clips[-1], transition_to_next=None)
    sources = bgm_sources or {}
    return DraftPlacement(
        duration_us=cursor,
        clips=tuple(clips),
        narrations=_within_timeline(narrations, cursor),
        subtitles=_within_timeline(subtitles, cursor),
        bgm=tuple(
            PlacedBgmAudio(
                clip_id=placed.clip_id,
                audio_path=source.path,
                start_us=placed.start_us,
                source_in_us=placed.source_in_us,
                duration_us=placed.duration_us,
                volume=placed.volume * source.gain,
                fade_in_us=placed.fade_in_us,
                fade_out_us=placed.fade_out_us,
            )
            for placed in place_bgm(content.bgm, cursor)
            if (source := sources.get(placed.bgm_id)) is not None
        ),
    )


__all__ = [
    "DraftPlacement",
    "PlacedBgmAudio",
    "PlacedClip",
    "PlacedNarration",
    "PlacedSubtitle",
    "UnitCue",
    "UnitMaterial",
    "UnitMaterialSource",
    "UnitMaterialUnavailableError",
    "UnitMaterials",
    "place_timeline",
    "stack_tracks",
]
