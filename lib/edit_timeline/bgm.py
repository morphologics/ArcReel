"""BGM track placement: pure functions, all times in integer microseconds. Shared by the readout projection, the final cut and JianYing drafts.

BGM clips are placed at absolute starts and stop when their trimmed range is used up; only one track plays at a time
(guaranteed by batch edits). Anything past the timeline end is truncated, with a fixed fade-out of
:data:`BGM_CUTOFF_FADE_MICROSECONDS` at the cut point instead of the clip's own fade-out; clips entirely past the end
are silent. When fade in plus fade out exceed the placed duration: a truncated clip keeps the cut-point fade-out first
and shortens the fade-in; an untruncated clip shortens both proportionally. The edit view preview uses the placed
start/end and fades from the readout directly instead of recomputing.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from lib.bgm.library import BgmSource
from lib.edit_timeline.model import BgmClip

BGM_CUTOFF_FADE_MICROSECONDS = 1_000_000
"""超出时间线末尾被截断的 BGM 片段，在截断处淡出这么久。"""


@dataclass(frozen=True, slots=True)
class PlacedBgm:
    """A stretch of BGM that actually sounds on the timeline: ``volume`` is the clip volume, not yet multiplied by the BGM's loudness gain."""

    clip_id: str
    bgm_id: str
    start_us: int
    source_in_us: int
    duration_us: int
    volume: float
    fade_in_us: int
    fade_out_us: int
    truncated: bool

    @property
    def end_us(self) -> int:
        return self.start_us + self.duration_us


def bgm_clip_length_us(clip: BgmClip) -> int:
    return clip.out_us - clip.in_us


def place_bgm(bgm: Sequence[BgmClip], duration_us: int) -> tuple[PlacedBgm, ...]:
    """Sort BGM clips by start and truncate at the timeline end; clips cut to nothing are dropped."""
    placed: list[PlacedBgm] = []
    for clip in sorted(bgm, key=lambda item: item.start_us):
        natural_end = clip.start_us + bgm_clip_length_us(clip)
        end = min(natural_end, duration_us)
        if end <= clip.start_us:
            continue
        length = end - clip.start_us
        truncated = end < natural_end
        fade_in, fade_out = _fit_fades(clip, length, truncated=truncated)
        placed.append(
            PlacedBgm(
                clip_id=clip.id,
                bgm_id=clip.bgm_id,
                start_us=clip.start_us,
                source_in_us=clip.in_us,
                duration_us=length,
                volume=clip.volume,
                fade_in_us=fade_in,
                fade_out_us=fade_out,
                truncated=truncated,
            )
        )
    return tuple(placed)


def _fit_fades(clip: BgmClip, length: int, *, truncated: bool) -> tuple[int, int]:
    if truncated:
        fade_out = min(BGM_CUTOFF_FADE_MICROSECONDS, length)
        return min(clip.fade_in_us, length - fade_out), fade_out
    total = clip.fade_in_us + clip.fade_out_us
    if total <= length:
        return clip.fade_in_us, clip.fade_out_us
    return clip.fade_in_us * length // total, clip.fade_out_us * length // total


def bgm_ids(bgm: Sequence[BgmClip]) -> tuple[str, ...]:
    """BGMs referenced by the BGM track, in order of first appearance."""
    return tuple(dict.fromkeys(clip.bgm_id for clip in bgm))


def bgm_sources_input(bgm: Sequence[BgmClip], sources: Mapping[str, BgmSource]) -> dict[str, object]:
    """The BGM part of the generation basis: content fingerprint and static gain of each referenced BGM; ones that cannot be fetched are recorded as unavailable."""
    return {
        bgm_id: source.to_input() if (source := sources.get(bgm_id)) is not None else {"unavailable": True}
        for bgm_id in bgm_ids(bgm)
    }


__all__ = [
    "BGM_CUTOFF_FADE_MICROSECONDS",
    "PlacedBgm",
    "bgm_clip_length_us",
    "bgm_ids",
    "bgm_sources_input",
    "place_bgm",
]
