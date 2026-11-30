"""Structural admission of AI operations: one predicate per operation, shared by workflow status and the operation entry points (see ``docs/adr/0091``).

Admission belongs to the AI operation, not to the content nor to a pipeline position: each predicate only checks
whether that operation's own inputs hold. Greyed-out reasons in the UI, the Agent's rejection reasons and the basis
for the suggested next step all come from the same verdict; reason codes are a stable closed set.

Only **structural admission** is computed here: it only reads content already on disk in the project directory, with
no quoting, no provider calls and no video request facts. **Submission admission**, which needs those external facts,
is still computed at preview and submit (batch admission: see ``docs/adr/0061``). Reference admission for generation
entry points stays as in ``docs/adr/0073``, handled by ``lib.references.reference_admission``.

Predicate inputs are facts, not paths: each fact is obtained uniformly by this module's fact functions; workflow
status and entry points read disk via the same fact function rather than each writing its own "is there a source" test.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from lib.episode.episode_ledger import SourceDoc
from lib.episode.episode_paths import episode_source_path
from lib.episode.episode_sources import SourceOrigin, episode_source_origin
from lib.script.script_models import PENDING_AUTHORING_FIELD
from lib.script.script_skeleton import SKELETONS


class AdmissionState(StrEnum):
    """一个 AI 操作此刻的准入结论。"""

    ADMITTED = "admitted"
    REFUSED = "refused"
    #: The operation does not apply to this kind of project (e.g. ad/short has no episode planning); nothing is missing.
    NOT_APPLICABLE = "not_applicable"


class AdmissionReason(StrEnum):
    """不能执行的理由码闭集；界面按码取文案，Agent 按码转述。"""

    NOT_APPLICABLE = "operation_not_applicable"
    WHOLE_SOURCE_MISSING = "whole_source_missing"
    REPLAN_CANDIDATE_PENDING = "replan_candidate_pending"
    EPISODE_SOURCE_MISSING = "episode_source_missing"
    FORMAL_SCRIPT_MISSING = "formal_script_missing"
    FORMAL_SCRIPT_EXISTS = "formal_script_exists"
    NO_PENDING_AUTHORING = "no_pending_authoring"
    AD_INPUTS_MISSING = "ad_brief_and_products_missing"
    NO_AVAILABLE_VIDEO = "no_available_video"


class OperationAdmission(BaseModel):
    """一个 AI 操作的结构准入结论：放行时 ``reason`` 为空，其余两态必带理由码。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    state: AdmissionState
    reason: AdmissionReason | None = None

    @property
    def admitted(self) -> bool:
        return self.state is AdmissionState.ADMITTED


ADMITTED = OperationAdmission(state=AdmissionState.ADMITTED)
NOT_APPLICABLE = OperationAdmission(state=AdmissionState.NOT_APPLICABLE, reason=AdmissionReason.NOT_APPLICABLE)


def _refused(reason: AdmissionReason) -> OperationAdmission:
    return OperationAdmission(state=AdmissionState.REFUSED, reason=reason)


def whole_source_present(docs: Iterable[SourceDoc]) -> bool:
    """There is a whole source for episode planning: the whole-source files registered by the project contain non-blank text.

    ``docs`` comes from :func:`lib.episode.episode_sources.discover_sources`; unregistered files do not count.
    """
    return any(doc.text.strip() for doc in docs)


def episode_source_present(project_path: Path, episode: int, entry: Mapping[str, Any] | None) -> bool:
    """The episode has non-blank episode source: the ledger records it as split out or with its own source, and the episode file ``source/episode_N.txt`` is non-blank.

    Episodes not in the ledger (``entry`` is None) or recorded as without source do not count, even if ``source/`` happens to contain a file with that name.
    """
    if entry is None or episode_source_origin(entry) is SourceOrigin.NONE:
        return False
    path = episode_source_path(project_path, episode)
    if path.is_symlink() or not path.is_file():
        return False
    try:
        return bool(path.read_text(encoding="utf-8").strip())
    except (OSError, UnicodeDecodeError):
        return False


def ad_inputs_present(project: Mapping[str, Any]) -> bool:
    """At least one of the ad/short brief and products is filled in."""
    brief = project.get("brief")
    products = project.get("products")
    return (isinstance(brief, str) and bool(brief.strip())) or (isinstance(products, Mapping) and bool(products))


def pending_authoring_entry_ids(items: Sequence[Any], kind: str | None) -> list[str]:
    """Entry ids carrying the pending-authoring marker in the final script, in script order; all four skeletons are filled in by prompt authoring."""
    if kind not in SKELETONS:
        return []
    id_field = SKELETONS[kind].id_field
    return [
        str(item[id_field])
        for item in items
        if isinstance(item, Mapping)
        and isinstance(item.get(id_field), str)
        and item[id_field]
        and item.get(PENDING_AUTHORING_FIELD) is True
    ]


def admit_plan_episodes(
    content_mode: object, *, whole_source: bool, replan_pending: bool = False
) -> OperationAdmission:
    """AI episode planning: there is a whole source and no pending replan candidate."""
    if content_mode == "ad":
        return NOT_APPLICABLE
    if not whole_source:
        return _refused(AdmissionReason.WHOLE_SOURCE_MISSING)
    return _refused(AdmissionReason.REPLAN_CANDIDATE_PENDING) if replan_pending else ADMITTED


def admit_script_plan(content_mode: object, *, episode_source: bool) -> OperationAdmission:
    """AI script planning: the episode has episode source."""
    if content_mode == "ad":
        return NOT_APPLICABLE
    return ADMITTED if episode_source else _refused(AdmissionReason.EPISODE_SOURCE_MISSING)


def uses_reference_unit_authoring(content_mode: object, generation_mode: object) -> bool:
    return content_mode != "ad" and generation_mode == "reference_video"


def admit_author_prompts(
    *,
    formal_script: bool,
    pending_ids: Sequence[str],
    explicit_ids: Sequence[str] = (),
) -> OperationAdmission:
    """Prompt authoring: the final script has pending-authoring entries; entries named for gap-filling or rewriting ignore the pending marker.

    If authoring's own draft is present, the draft must be dealt with first; otherwise the authoring result has nowhere to land.
    """
    if not formal_script:
        return _refused(AdmissionReason.FORMAL_SCRIPT_MISSING)
    if pending_ids or explicit_ids:
        return ADMITTED
    return _refused(AdmissionReason.NO_PENDING_AUTHORING)


def admit_ad_script(
    content_mode: object, *, formal_script: bool, ad_inputs: bool, regenerate: bool = False
) -> OperationAdmission:
    """Ad/short AI script generation: at least one of brief and products; when a final script already exists, only an explicit full redo is accepted.

    Missing inputs are reported before "final script exists": when the reason is ``formal_script_exists``, the inputs for a full redo are necessarily complete.
    """
    if content_mode != "ad":
        return NOT_APPLICABLE
    if not ad_inputs:
        return _refused(AdmissionReason.AD_INPUTS_MISSING)
    if formal_script and not regenerate:
        return _refused(AdmissionReason.FORMAL_SCRIPT_EXISTS)
    return ADMITTED


def admit_edit_timeline(*, available_videos: int) -> OperationAdmission:
    """Editing (create an edit timeline, hand editing to the Agent): the episode has at least one usable video (current or stale)."""
    return ADMITTED if available_videos > 0 else _refused(AdmissionReason.NO_AVAILABLE_VIDEO)


__all__ = [
    "ADMITTED",
    "NOT_APPLICABLE",
    "AdmissionReason",
    "AdmissionState",
    "OperationAdmission",
    "ad_inputs_present",
    "admit_ad_script",
    "admit_author_prompts",
    "admit_edit_timeline",
    "admit_plan_episodes",
    "admit_script_plan",
    "episode_source_present",
    "pending_authoring_entry_ids",
    "whole_source_present",
]
