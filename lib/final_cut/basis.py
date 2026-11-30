"""Artifact identity and generation basis of the final cut.

The artifact identity is "episode + edit timeline + narration variant + whether subtitles are burned in". The basis
only records what rendering actually consumes: the parts of the edit timeline revision that affect picture and sound
(clip order, effective trims, original audio volume, freeze extensions, transitions), the version, content
fingerprint and provider-audio switch of the current video of each clip's video unit, and the output canvas. The
revision number identifies this snapshot of edit decisions; edit rationale does not enter the basis separately; when
the version a trim was based on is no longer current, the trim is ignored and the basis also records the whole stretch.

When the edit timeline has BGM, the basis also records the BGM clips plus the content fingerprint and static gain of
each referenced BGM; without BGM the basis form is unchanged.

Variants with narration or burned-in subtitles also consume each video unit's asset layer (same source as the
JianYing draft, see :mod:`lib.jianying_draft.placement`), and the basis also records each unit's asset-layer
fingerprint, which includes the subtitle draft and, for the narrated variant, the narration audio. The variant without
narration and without burned subtitles does not, so changes to narration audio and subtitle drafts do not make it stale.

The render task takes a basis snapshot of the given revision when it starts; freshness checks rebuild the basis from
the latest revision; both share :func:`resolve_final_cut_inputs` and :func:`final_cut_basis`.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from lib.artifacts.artifact_manifest import ArtifactBasis, ArtifactKey
from lib.artifacts.rendered_artifact import timeline_renders_dir
from lib.artifacts.version_manager import (
    MANUAL_UPLOAD_VERSION_SOURCE,
    VERSION_CONTENT_DIGEST,
    UnmanagedSnapshotPathError,
    VersionManager,
)
from lib.artifacts.video_visual_provenance import resolve_video_aspect_ratio
from lib.bgm.library import BgmSource
from lib.edit_timeline.bgm import bgm_sources_input
from lib.edit_timeline.model import BgmClip, EditClip, EditTimelineDocument, TimelineRevision
from lib.final_cut.render_plan import OutputProfile, output_profile_for_aspect_ratio
from lib.jianying_draft.basis import DraftNarration, DraftUnitBasis, default_draft_narration
from lib.project.resource_paths import resource_relative_path

FINAL_CUT_BASIS_KIND = "final-cut/episode"
FINAL_CUT_BASIS_VERSION = 1

type SubtitleMode = Literal["burned_subtitles", "no_subtitles"]
"""成片的字幕方式：烧入字幕，或不烧入、得到干净的画面。"""

WITHOUT_NARRATION: DraftNarration = "without_narration"
WITH_NARRATION: DraftNarration = "with_narration"
NO_SUBTITLES: SubtitleMode = "no_subtitles"
BURNED_SUBTITLES: SubtitleMode = "burned_subtitles"


@dataclass(frozen=True, slots=True)
class FinalCutVariant:
    """Narration variant and subtitle mode of the final cut; narration variant values are the same as for JianYing drafts."""

    narration: DraftNarration = WITHOUT_NARRATION
    subtitles: SubtitleMode = NO_SUBTITLES

    @property
    def slug(self) -> str:
        return f"{self.narration}.{self.subtitles}"

    @property
    def with_narration(self) -> bool:
        return self.narration == WITH_NARRATION

    @property
    def burns_subtitles(self) -> bool:
        return self.subtitles == BURNED_SUBTITLES

    @property
    def consumes_unit_materials(self) -> bool:
        """Variants with narration or burned-in subtitles need each video unit's asset layer (narration audio and subtitles)."""
        return self.with_narration or self.burns_subtitles


FINAL_CUT_VARIANTS = tuple(
    FinalCutVariant(narration, subtitles)
    for narration in (WITHOUT_NARRATION, WITH_NARRATION)
    for subtitles in (BURNED_SUBTITLES, NO_SUBTITLES)
)
"""成片的全部产物身份组合；带旁白版本只对 TTS 配音项目开放。"""


def resolve_final_cut_variant(
    project: Mapping[str, Any], *, narration: DraftNarration | None = None, subtitles: SubtitleMode | None = None
) -> FinalCutVariant:
    """Fill in omitted options: narration defaults to on for TTS voiced projects and off otherwise (same as JianYing drafts); subtitles default to burned in."""
    return FinalCutVariant(narration or default_draft_narration(project), subtitles or BURNED_SUBTITLES)


def final_cut_key(episode: int, timeline_id: str, variant: FinalCutVariant) -> ArtifactKey:
    return ArtifactKey.episode_final_cut(episode, timeline_id, variant.narration, variant.subtitles)


def final_cut_artifact_path(episode: int, timeline_id: str, variant: FinalCutVariant) -> str:
    """Final path of the final cut; only this one latest file is kept per artifact identity."""
    return f"{timeline_renders_dir(episode, timeline_id)}/final_cut.{variant.slug}.mp4"


def video_resource_type_for(script_kind: str) -> str:
    return "reference_videos" if script_kind == "video_units" else "videos"


def output_profile_for_project(project: Mapping[str, Any], script_kind: str) -> OutputProfile:
    return output_profile_for_aspect_ratio(resolve_video_aspect_ratio(project, video_resource_type_for(script_kind)))


@dataclass(frozen=True, slots=True)
class CurrentVideo:
    """The final file of a video unit's current video, plus the version snapshot file rendering reads and the snapshot's content fingerprint.

    ``provider_audio`` comes from the provider-audio switch recorded for that version: if recorded as generated without original audio, rendering does not use the snapshot's audio track.
    """

    resource_type: str
    unit_id: str
    version: int
    artifact_path: str
    content_digest: str
    snapshot: Path
    provider_audio: bool


def current_video(
    project_dir: Path,
    versions: VersionManager,
    resource_type: str,
    unit_id: str,
    digest: Callable[[str], str],
) -> CurrentVideo | None:
    """Usable video: current version > 0, with both the final file and that version's snapshot present; stale videos are usable too.

    Rendering reads the version snapshot rather than the final file: the final file gets replaced by new generations or
    version restores, the snapshot does not. The content fingerprint is the snapshot's: if the version record stored
    the snapshot fingerprint when written, use it directly without reading the snapshot (the snapshot is verified against
    the record before rendering uses it); only old versions without a recorded fingerprint compute it via ``digest``.
    """
    return current_video_from_history(
        project_dir, versions.get_versions(resource_type, unit_id), resource_type, unit_id, digest
    )


def current_video_from_history(
    project_dir: Path, history: Mapping[str, Any], resource_type: str, unit_id: str, digest: Callable[[str], str]
) -> CurrentVideo | None:
    version = history.get("current_version")
    artifact_path = resource_relative_path(resource_type, unit_id)
    if type(version) is not int or version <= 0 or not (project_dir / artifact_path).is_file():
        return None
    found = _record_snapshot(project_dir, resource_type, history.get("versions"), version)
    if found is None:
        return None
    snapshot, record = found
    return CurrentVideo(
        resource_type=resource_type,
        unit_id=unit_id,
        version=version,
        artifact_path=artifact_path,
        content_digest=record.get(VERSION_CONTENT_DIGEST) or digest(snapshot.relative_to(project_dir).as_posix()),
        snapshot=snapshot,
        provider_audio=provider_audio_recorded(record),
    )


def provider_audio_recorded(record: Mapping[str, Any]) -> bool:
    """Provider-audio switch of a version record: False only when explicitly recorded as generated without original audio; no record counts as with audio."""
    return record.get("source") == MANUAL_UPLOAD_VERSION_SOURCE or record.get("execution_generate_audio") is not False


def current_provider_audio(versions: VersionManager, resource_type: str, unit_id: str) -> bool:
    """Provider-audio switch of a video unit's current version; without a version record it counts as with audio."""
    info = versions.get_versions(resource_type, unit_id)
    current = info["current_version"]
    for record in info["versions"]:
        if record.get("version") == current:
            return provider_audio_recorded(record)
    return True


def version_snapshot(
    project_dir: Path, versions: VersionManager, resource_type: str, unit_id: str, version: int
) -> tuple[Path, Mapping[str, Any]] | None:
    """Snapshot file and version record of the given video version; None when the version does not exist, the snapshot path is unmanaged, or the file is missing."""
    return _record_snapshot(
        project_dir, resource_type, versions.get_versions(resource_type, unit_id).get("versions"), version
    )


def _record_snapshot(
    project_dir: Path, resource_type: str, records: object, version: int
) -> tuple[Path, Mapping[str, Any]] | None:
    for record in records if isinstance(records, list) else []:
        if isinstance(record, Mapping) and record.get("version") == version:
            try:
                path = VersionManager.resolve_snapshot_path(project_dir, resource_type, record.get("file"))
            except UnmanagedSnapshotPathError:
                return None
            return (path, record) if path.is_file() else None
    return None


@dataclass(frozen=True, slots=True)
class ConsumedClip:
    clip: EditClip
    video: CurrentVideo


@dataclass(frozen=True, slots=True)
class FinalCutInputs:
    """All inputs one render consumes; rendering is not possible when ``missing_video_units`` is non-empty."""

    episode: int
    timeline_id: str
    revision: int
    variant: FinalCutVariant
    profile: OutputProfile
    clips: tuple[ConsumedClip, ...]
    missing_video_units: tuple[str, ...]
    units: tuple[DraftUnitBasis, ...] = ()
    """各视频单元的素材层指纹；只在 :attr:`FinalCutVariant.consumes_unit_materials` 时收录。"""
    bgm: tuple[BgmClip, ...] = ()
    bgm_sources: Mapping[str, BgmSource] = field(default_factory=dict)
    """BGM 轨所引用的 BGM；不在项目里或文件已不在的不在其中。"""


def resolve_final_cut_inputs(
    *,
    document: EditTimelineDocument,
    revision: TimelineRevision,
    variant: FinalCutVariant,
    profile: OutputProfile,
    script_unit_ids: Collection[str],
    video_of: Callable[[str], CurrentVideo | None],
    bgm_sources: Mapping[str, BgmSource] | None = None,
) -> FinalCutInputs:
    """Resolve the video used by each edit clip in the revision's clip order; clips whose video unit was deleted from the script are skipped.

    ``bgm_sources`` are the BGMs referenced by the BGM track (:func:`~lib.bgm.library.resolve_bgm_sources`).
    """
    consumed: list[ConsumedClip] = []
    missing: list[str] = []
    resolved: dict[str, CurrentVideo | None] = {}
    for clip in revision.content.clips:
        if clip.unit_id not in script_unit_ids:
            continue
        if clip.unit_id not in resolved:
            resolved[clip.unit_id] = video_of(clip.unit_id)
        video = resolved[clip.unit_id]
        if video is None:
            if clip.unit_id not in missing:
                missing.append(clip.unit_id)
            continue
        consumed.append(ConsumedClip(clip=clip, video=video))
    return FinalCutInputs(
        episode=document.episode,
        timeline_id=document.id,
        revision=revision.number,
        variant=variant,
        profile=profile,
        clips=tuple(consumed),
        missing_video_units=tuple(missing),
        bgm=revision.content.bgm,
        bgm_sources=dict(bgm_sources or {}),
    )


def _clip_input(item: ConsumedClip) -> dict[str, object]:
    clip = item.clip
    trim = clip.trim if clip.trim is not None and clip.trim.basis_version == item.video.version else None
    transition = clip.transition_to_next
    return {
        "unit_id": clip.unit_id,
        "video": {
            "resource_type": item.video.resource_type,
            "version": item.video.version,
            "content_digest": item.video.content_digest,
            "provider_audio": item.video.provider_audio,
        },
        "trim": {"in_us": trim.in_us, "out_us": trim.out_us} if trim is not None else None,
        "source_volume": clip.source_volume,
        "hold_us": clip.hold_us,
        "transition_to_next": (
            {"type": transition.type.value, "duration_us": transition.duration_us} if transition is not None else None
        ),
    }


def final_cut_basis(inputs: FinalCutInputs) -> ArtifactBasis:
    """Generation basis of the final cut; registration and freshness comparison both build it here."""
    if inputs.missing_video_units:
        raise ValueError(f"final cut inputs lack usable videos: {', '.join(inputs.missing_video_units)}")
    basis_inputs: dict[str, object] = {
        "timeline_id": inputs.timeline_id,
        "revision": inputs.revision,
        "narration": inputs.variant.narration,
        "subtitles": inputs.variant.subtitles,
        "output": {"width": inputs.profile.width, "height": inputs.profile.height, "fps": inputs.profile.fps},
        "clips": [_clip_input(item) for item in inputs.clips],
    }
    if inputs.variant.consumes_unit_materials:
        basis_inputs["units"] = {unit.unit_id: unit.to_input() for unit in inputs.units}
    if inputs.bgm:
        basis_inputs["bgm"] = {
            "clips": [clip.model_dump(mode="json") for clip in sorted(inputs.bgm, key=lambda item: item.id)],
            "sources": bgm_sources_input(inputs.bgm, inputs.bgm_sources),
        }
    return ArtifactBasis.build(FINAL_CUT_BASIS_KIND, kind_version=FINAL_CUT_BASIS_VERSION, inputs=basis_inputs)


__all__ = [
    "BURNED_SUBTITLES",
    "FINAL_CUT_BASIS_KIND",
    "FINAL_CUT_BASIS_VERSION",
    "FINAL_CUT_VARIANTS",
    "NO_SUBTITLES",
    "WITHOUT_NARRATION",
    "WITH_NARRATION",
    "ConsumedClip",
    "CurrentVideo",
    "FinalCutInputs",
    "FinalCutVariant",
    "SubtitleMode",
    "current_video",
    "final_cut_artifact_path",
    "final_cut_basis",
    "final_cut_key",
    "output_profile_for_project",
    "resolve_final_cut_inputs",
    "resolve_final_cut_variant",
    "version_snapshot",
    "video_resource_type_for",
]
