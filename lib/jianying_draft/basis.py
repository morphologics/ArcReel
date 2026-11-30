"""Identity, on-disk path and generation basis of the JianYing draft artifact (``docs/adr/0090``, ``docs/adr/0095``).

The artifact identity is "episode + edit timeline + narration variant". The basis only records what the draft
actually consumes: the edit timeline's revision number and the rendered part of the revision, the aspect ratio, and
for each referenced video unit the presentation model basis of its asset layer (which already includes the video
version, the subtitle draft and, for the narrated variant, the narration audio); with BGM, also the content
fingerprint and static gain of each referenced BGM. The revision number identifies this snapshot of edit decisions;
any new revision makes drafts exported from older ones stale; edit rationale does not enter the basis separately.
The local draft directory and JianYing version are substituted only at download and are not in the basis.
Registration and comparison both build the basis via :func:`build_jianying_draft_basis`.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from lib.artifacts.artifact_manifest import ArtifactBasis, ArtifactKey
from lib.artifacts.rendered_artifact import timeline_renders_dir
from lib.bgm.library import BgmSource
from lib.edit_timeline.bgm import bgm_sources_input
from lib.edit_timeline.model import EditTimelineContent, TimelineRevision
from lib.infra.content_digest import canonical_json_bytes, prefixed
from lib.speech.narration_config import project_narration_delivery
from lib.speech.narration_delivery import POST_PRODUCTION, USE_TTS
from lib.speech.speech_artifact_provenance import RenditionVariant
from lib.speech.speech_composition import SpeechMode

JIANYING_DRAFT_BASIS_KIND = "artifact-jianying-draft"
JIANYING_DRAFT_BASIS_VERSION = 1

type DraftNarration = Literal["without_narration", "with_narration"]
"""剪映草稿的旁白版本：带旁白版本多一条旁白轨，只对 TTS 配音项目开放。"""

WITHOUT_NARRATION: DraftNarration = "without_narration"
WITH_NARRATION: DraftNarration = "with_narration"


def default_draft_narration(project: Mapping[str, Any]) -> DraftNarration:
    """Default when the narration variant is omitted: TTS voiced projects include narration, post-dubbed projects do not."""
    return WITH_NARRATION if project_narration_delivery(project) == USE_TTS else WITHOUT_NARRATION


def jianying_draft_key(episode: int, timeline_id: str, narration: DraftNarration) -> ArtifactKey:
    return ArtifactKey.episode_jianying_draft(episode, timeline_id, narration)


def jianying_draft_artifact_path(episode: int, timeline_id: str, narration: DraftNarration) -> str:
    """Final path of the JianYing draft artifact; only the latest one is kept per artifact identity."""
    return f"{timeline_renders_dir(episode, timeline_id)}/jianying_draft.{narration}.zip"


def timeline_render_fingerprint(content: EditTimelineContent) -> str:
    """Fingerprint of the rendered part of an edit timeline revision; edit rationale is ignored when rendering and not included."""
    payload = content.model_dump(mode="json")
    for clip in payload["clips"]:
        clip.pop("reason", None)
    return prefixed(hashlib.sha256(canonical_json_bytes(payload, allow_nan=False)).hexdigest())


def draft_unit_ids(content: EditTimelineContent, script_unit_ids: Iterable[str]) -> tuple[str, ...]:
    """Video units the draft references, in order of first appearance; units already deleted from the script are skipped when rendering and not counted."""
    in_script = set(script_unit_ids)
    return tuple(dict.fromkeys(clip.unit_id for clip in content.clips if clip.unit_id in in_script))


def effective_unit_variant(
    narration: DraftNarration, speech_mode: SpeechMode | None, *, has_narration_audio: bool
) -> RenditionVariant:
    """Presentation variant a video unit actually uses: the narrated variant applies only to voiceover units that already have narration audio; other units stay unnarrated."""
    if narration == WITH_NARRATION and speech_mode is SpeechMode.NARRATOR_VOICEOVER and has_narration_audio:
        return USE_TTS
    return POST_PRODUCTION


@dataclass(frozen=True, slots=True)
class DraftUnitBasis:
    """一个被引用视频单元的素材层指纹。

    比对时当前素材层投影不出（视频已换版本而尚未物化呈现模型、视频不在等）记为不可用：这样的依据不会
    与任何登记相等，草稿读作过期而不是失去登记。
    """

    unit_id: str
    presentation_digest: str | None = None
    unavailable: bool = False

    def __post_init__(self) -> None:
        forms = (self.presentation_digest is not None, self.unavailable)
        if sum(forms) != 1:
            raise ValueError("a draft unit basis needs exactly one of presentation_digest or unavailable")

    def to_input(self) -> dict[str, object]:
        if self.presentation_digest is not None:
            return {"presentation": self.presentation_digest}
        return {"unavailable": True}


def build_jianying_draft_basis(
    *,
    timeline_id: str,
    revision: TimelineRevision,
    narration: DraftNarration,
    aspect_ratio: str,
    units: Sequence[DraftUnitBasis],
    video_versions: Mapping[str, int],
    bgm_sources: Mapping[str, BgmSource] | None = None,
) -> ArtifactBasis:
    """``bgm_sources`` are the BGMs referenced by the BGM track; when the revision has no BGM the basis omits this item, matching drafts without BGM."""
    inputs: dict[str, object] = {
        "timeline": {
            "id": timeline_id,
            "revision": revision.number,
            "content": timeline_render_fingerprint(revision.content),
        },
        "narration": narration,
        "aspect_ratio": aspect_ratio,
        "units": {unit.unit_id: unit.to_input() for unit in units},
    }
    active_unit_ids = {unit.unit_id for unit in units}
    invalidated_trims = [
        clip.id
        for clip in revision.content.clips
        if clip.unit_id in active_unit_ids
        and clip.trim is not None
        and video_versions.get(clip.unit_id) != clip.trim.basis_version
    ]
    if invalidated_trims:
        inputs["invalidated_trims"] = invalidated_trims
    if revision.content.bgm:
        inputs["bgm"] = bgm_sources_input(revision.content.bgm, bgm_sources or {})
    return ArtifactBasis.build(JIANYING_DRAFT_BASIS_KIND, kind_version=JIANYING_DRAFT_BASIS_VERSION, inputs=inputs)


__all__ = [
    "JIANYING_DRAFT_BASIS_KIND",
    "JIANYING_DRAFT_BASIS_VERSION",
    "WITHOUT_NARRATION",
    "WITH_NARRATION",
    "DraftNarration",
    "DraftUnitBasis",
    "build_jianying_draft_basis",
    "default_draft_narration",
    "draft_unit_ids",
    "effective_unit_variant",
    "jianying_draft_artifact_path",
    "jianying_draft_key",
    "timeline_render_fingerprint",
]
