"""Service layer for the web content review between script_plan and prompt_authoring: reading review state, editing the
structured intermediate state, and the confirm action.

The pure gate logic (applicability / fingerprint / state derivation) lives in ``lib.script.script_review``; this
layer adds ProjectManager persistence (the confirm fingerprint goes into project.json
``episodes[i].script_plan_review``) and Pydantic validation and saving of the structured content.

Confirming mechanically converts the whole script plan into a final script (all entries pending authoring), written
in the same write as the confirm record; if the episode already has a final script, confirming overwrites it and
must be explicitly approved by the caller. Prompt authoring (script visual generation) is done by the Agent's
``generate_episode_script`` tool, which only reads the final script and does not pass through the content review
gate.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from lib.config.resolver import ConfigResolver
from lib.episode.episode_target_duration import project_episode_target_duration
from lib.generation.video_request_facts import (
    VideoRequestFactsError,
    VideoRequestFactsFailure,
    reference_migration_durations,
)
from lib.infra.async_thread import run_sync_transaction
from lib.infra.json_io import load_json_or_none
from lib.project.project_manager import ProjectManager, ScriptWriteConflict
from lib.script import script_review
from lib.script.draft_violation import violation_entries
from lib.script.item_ids import episode_item_id_high_water, raise_item_id_high_water, stored_item_id_high_water
from lib.script.plan_new_assets import NEW_ASSETS_FIELD, NewAssetsError, UnregisteredReferencesError, resolve_new_assets
from lib.script.script_batch_edit import ScriptBatchEditProblem
from lib.script.script_generator import ScriptGenerator, UnitDurationOffTier
from lib.script.script_models import (
    DramaNormalizedScript,
    NarrationScriptPlanDraft,
    ReferenceScriptPlanDraft,
    Utterance,
)
from lib.script.script_plan_patch import (
    PatchScriptPlanRequest,
    ScriptPlanEdit,
    ScriptPlanPatchError,
    ScriptPlanPatchResult,
)
from lib.script.script_plan_validation import read_episode_plan_source, validate_script_plan
from lib.speech.speech_composition import SpeechAdmission, SpeechAdmissionError, admit_script_unit
from server.services.tasks.video_caps import (
    reference_request_facts_lookup,
    reference_unit_capabilities,
)
from server.text_generation import (
    PlanCapabilities,
    plan_capability_inputs,
    resolve_plan_capabilities,
    soft_violation_entries,
)

logger = logging.getLogger(__name__)


#: Validation models for the structured script_plan intermediate state (by script_plan variant
#: ``script_review.script_plan_kind``). Saving an edit validates the structure against these: drama uses the
#: content-layer DramaNormalizedScript (utterances / source_text / scene_description), narration uses
#: NarrationScriptPlanDraft (structured novel_text shots), reference_video uses ReferenceScriptPlanDraft (units -> body
#: + planned duration).
_SCRIPT_PLAN_CONTENT_MODEL: dict[str, type[BaseModel]] = {
    "drama": DramaNormalizedScript,
    "narration": NarrationScriptPlanDraft,
    "reference_video": ReferenceScriptPlanDraft,
}


class ScriptPlanContent(BaseModel):
    blocking_issues: list[dict[str, Any]] = Field(default_factory=list)
    soft_violations: list[dict[str, Any]] = Field(default_factory=list)
    revision: str
    etag: str
    episode: int
    path: str
    content: Any


class ScriptReviewError(Exception):
    """Domain error for gate operations. ``code`` lets the router map the HTTP status and i18n key; ``message`` holds
    technical details.
    """

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        admission: SpeechAdmission | None = None,
        overwrite: dict[str, Any] | None = None,
        script_filename: str | None = None,
        problem: VideoRequestFactsFailure | None = None,
        params: Mapping[str, object] | None = None,
    ):
        super().__init__(message or code)
        self.code = code
        self.message = message
        self.admission = admission
        #: ``video_request_facts`` carries the failure object of the video request facts; the router returns it to the
        #: user by its problem code and parameters.
        self.problem = problem
        #: ``overwrite_required`` carries the final script that would be overwritten
        #: (``FormalScriptOverwrite.to_dict()``).
        self.overwrite = overwrite
        #: ``foreign_formal_script`` carries the file name occupying this episode's canonical path.
        self.script_filename = script_filename
        #: ``duration_off_tier`` carries the UI position, current duration and selectable options of the off-tier unit;
        #: the router renders the message from these.
        self.params: dict[str, object] = dict(params or {})


_UTTERANCES = TypeAdapter(list[Utterance])


def _same_speech(field: str, previous: object, candidate: object) -> bool:
    if previous == candidate:
        return True
    if field != "utterances":
        return False
    try:
        return _UTTERANCES.validate_python(previous) == _UTTERANCES.validate_python(candidate)
    except ValidationError:
        return False


def _require_changed_speech_admitted(kind: str, previous: object, candidate: object) -> None:
    """Reject only new or edited speech content, leaving legacy mixed metadata editable."""

    if kind == "drama":
        root, skeleton, id_field, speech_field = "scenes", "scenes", "scene_id", "utterances"
    elif kind == "reference_video":
        root, skeleton, id_field, speech_field = "units", "video_units", "unit_id", "text"
    else:
        return
    if not isinstance(candidate, dict) or not isinstance(candidate.get(root), list):
        return
    previous_units = previous.get(root) if isinstance(previous, dict) else None
    previous_by_id = {
        unit.get(id_field): unit
        for unit in previous_units or []
        if isinstance(unit, dict) and isinstance(unit.get(id_field), str)
    }
    for unit in candidate[root]:
        if not isinstance(unit, dict) or not isinstance(unit.get(id_field), str):
            continue
        old = previous_by_id.get(unit[id_field])
        if old is not None and _same_speech(speech_field, old.get(speech_field), unit.get(speech_field)):
            if old.get("needs_replan") is True:
                unit["needs_replan"] = True
            continue
        admission = admit_script_unit(skeleton, unit, ignore_marker=True)
        if not admission.allowed:
            raise ScriptReviewError("speech_admission", admission=admission)
        unit.pop("needs_replan", None)


def _assert_no_plan_symlinks(path: Path) -> None:
    if any(candidate.is_symlink() or candidate.is_junction() for candidate in (path.parent.parent, path.parent, path)):
        raise ValueError("symbolic links are not allowed")


class ScriptReviewService:
    """Wraps reads and writes of the script_plan -> prompt_authoring content review. The router and tests operate the
    gate through this and do not touch files / project.json directly.
    """

    def __init__(self, pm: ProjectManager, *, config_resolver: ConfigResolver | None = None):
        self.pm = pm
        self.config_resolver = config_resolver

    def _resolve_script_plan_model(self, project: dict[str, Any], episode: int) -> tuple[str, type[BaseModel]]:
        """The episode's script_plan variant + structure validation model; raises not_applicable when the gate does not
        apply (no structured script_plan).

        The single source of truth for the variant is ``script_review.script_plan_kind`` (reference_video goes by
        the project generation mode first, across content_mode); this layer picks the Pydantic model from it.
        Returns the variant name so callers can branch by variant.
        """
        kind = script_review.script_plan_kind(project)
        if kind is None:
            raise ScriptReviewError("not_applicable")
        return kind, _SCRIPT_PLAN_CONTENT_MODEL[kind]

    def _require_episode(self, project_name: str, project: dict[str, Any], episode: int) -> dict[str, Any]:
        """When the gate applies, check that the episode is registered in project.json ``episodes[]`` and return the
        project.

        Matches the write precondition of ``confirm``: keeps ``get_state`` from misreporting an unregistered episode
        as no_script_plan, and keeps ``save_content`` from writing an orphan script_plan file for an unregistered
        episode that could never be linked to project.json. Episodes enter the ledger only through explicit
        registration; an episode file with the same name in ``source/`` does not count as registered.
        """
        if script_review.find_episode(project, episode) is None:
            raise ScriptReviewError("episode_not_found")
        return project

    async def _resolve_supported_durations(self, project: dict[str, Any]) -> list[int] | None:
        """The full duration set used for structural normalization: the reference route takes the union of the declared
        full sets of the r2v and i2v buckets of the video request facts.

        None when either bucket cannot be resolved: the read-time migration then only clamps to the structural range
        and does not rewrite the user's seconds by the other bucket's options, and the gate panel offers no
        selectable options; tier drift is blocked by the per-unit fact check that follows.

        Callers must await this method **before** taking ``self.pm.file_lock``: that lock is a blocking file lock,
        and holding it across an await would also lock out other coroutines on the event loop.
        """
        if script_review.script_plan_kind(project) != "reference_video":
            return None
        request_facts = reference_request_facts_lookup(project, self.config_resolver)
        return reference_migration_durations(await request_facts("r2v"), await request_facts("i2v"))

    def _read_script_plan_migrated(
        self,
        project_name: str,
        project: dict[str, Any],
        episode: int,
        path: Path,
        project_path: Path,
        supported_durations: list[int] | None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Read the structured script_plan and run a one-time duration normalization migration on reference-to-video
        drafts; returns ``(content, latest project)``.

        The draft is the only content source for the gate's three entry points (read state / save / confirm), and
        the normalized ``ReferenceScriptPlanUnit`` requires unit-level ``duration_seconds`` and accepts no extra
        fields: if existing drafts are not migrated at read time, both save and confirm hit structure validation,
        and the user can neither edit nor confirm in the gate. The migration for episode scripts is in
        ``ProjectManager.load_script``, the one for drafts is here; both use the same migrator.

        ``supported_durations`` is resolved by the caller via ``_resolve_supported_durations`` and passed in (this
        function runs inside the lock and cannot await itself), from the same source as the prompt_authoring
        generation side: the migration is idempotent and one-time, and whoever runs first sets the final result. If
        the two sides disagree, a content review that runs first would fix on disk seconds that are inside the
        structural range but not tier members; prompt_authoring's enum schema then hard-rejects them, and the user
        can neither see the problem nor change it in the gate. When None (no video model configured for the
        project), fall back to the structural range clamp: missing configuration should not block loading the draft,
        and tier drift is still caught when the tier is taken at execution time.

        The caller must already hold ``self.pm.file_lock(path)``; reference_video must also hold the
        prompt_authoring draft lock first, with the uniform lock order "downstream draft -> final script_plan". This
        function only reads, modifies and writes and takes no lock itself, avoiding a same-thread re-acquire
        deadlock on a lock the caller (e.g. ``confirm``) already holds.
        """
        content = _read_json(path)
        if content is None or script_review.script_plan_kind(project) != "reference_video":
            return content, project

        updated, _warnings = script_review.migrate_script_plan_draft_in_place(
            project_path,
            content,
            episode=episode,
            update_project=lambda mutate: self.pm.update_project(project_name, mutate),
            supported_durations=supported_durations,
        )
        return content, updated or project

    def _diagnostics(
        self, project_path: Path, project: dict[str, Any], episode: int, content: object, capabilities: PlanCapabilities
    ) -> dict[str, Any]:
        kind = script_review.script_plan_kind(project)
        if kind is None:
            return {"blocking_issues": [], "soft_violations": []}
        try:
            candidate = _SCRIPT_PLAN_CONTENT_MODEL[kind].model_validate(content).model_dump()
        except ValidationError as exc:
            return {
                "blocking_issues": [{"code": "invalid_content", "message": str(exc), "label": "", "line": None}],
                "soft_violations": [],
            }
        validation = validate_script_plan(
            kind,
            candidate,
            project=project,
            project_path=project_path,
            episode=episode,
            source=read_episode_plan_source(project_path, project, episode),
            capabilities=capabilities,
        )
        return {
            "blocking_issues": violation_entries(validation.blocking_issues),
            "soft_violations": soft_violation_entries(validation.soft_violations),
        }

    @contextmanager
    def _locked_plan_project(
        self, project_name: str, project: dict[str, Any], episode: int, path: Path
    ) -> Generator[dict[str, Any]]:
        with self.pm.file_lock(path):
            current = self.pm.load_project(project_name)
            if plan_capability_inputs(current) != plan_capability_inputs(project):
                raise ScriptReviewError("conflict", "The video model configuration has changed; reload the plan")
            yield current

    async def read_agent_content(
        self, project_name: str, episode: int, read: Callable[[Path, dict[str, Any]], ScriptPlanContent]
    ) -> ScriptPlanContent | None:
        project = await asyncio.to_thread(self.pm.load_project, project_name)
        supported = await self._resolve_supported_durations(project)
        caps = await resolve_plan_capabilities(project, self.config_resolver)

        def snapshot() -> ScriptPlanContent | None:
            project_path = self.pm.get_project_path(project_name)
            path = script_review.script_plan_path(project_path, project, episode)
            if path is None:
                return None
            _assert_no_plan_symlinks(path)
            with self._locked_plan_project(project_name, project, episode, path) as current:
                result = read(project_path, current)
                if (
                    script_review.script_plan_kind(current) == "reference_video"
                    and result.path == path.relative_to(project_path).as_posix()
                ):
                    updated, _ = script_review.migrate_script_plan_draft_in_place(
                        project_path,
                        result.content,
                        episode=episode,
                        update_project=lambda mutate: self.pm.update_project(project_name, mutate),
                        supported_durations=supported,
                    )
                    if updated is not None:
                        current = updated
                        result = read(project_path, current)
                diagnostics = self._diagnostics(project_path, current, episode, result.content, caps)
                return result.model_copy(update=diagnostics)

        return await run_sync_transaction(snapshot)

    async def patch_content(self, project_name: str, request: PatchScriptPlanRequest) -> ScriptPlanPatchResult:
        project = await asyncio.to_thread(self.pm.load_project, project_name)
        supported = await self._resolve_supported_durations(project)
        caps = await resolve_plan_capabilities(project, self.config_resolver)
        return await run_sync_transaction(self._patch_content_sync, project_name, project, request, supported, caps)

    def _patch_content_sync(
        self,
        project_name: str,
        project: dict[str, Any],
        request: PatchScriptPlanRequest,
        supported: list[int] | None,
        caps: PlanCapabilities,
    ) -> ScriptPlanPatchResult:
        episode = request.episode_id
        project_path = self.pm.get_project_path(project_name)
        path = script_review.script_plan_path(project_path, project, episode)
        kind = script_review.script_plan_kind(project)
        if path is None or kind is None:
            raise ScriptReviewError("script_plan_not_applicable", "This project does not use script planning")
        _assert_no_plan_symlinks(path)
        with self._locked_plan_project(project_name, project, episode, path) as current:
            self._require_episode(project_name, current, episode)
            previous, current = self._read_script_plan_migrated(
                project_name, current, episode, path, project_path, supported
            )
            revision = script_review.published_revision(script_review.content_fingerprint(path))
            try:
                if script_review.formal_script_plan_confirmed(project_path, current, episode):
                    raise ScriptReviewError("script_plan_confirmed", "The script plan is already confirmed; edit the final script instead")
                if revision is None:
                    raise ScriptReviewError("file_not_found", "Generate a script plan with generate_script_plan first")
                if request.base_revision != revision:
                    raise ScriptReviewError("revision_conflict", "The script plan has changed; reload it and submit again")
                if previous is None:
                    raise ScriptReviewError("invalid_content", "The script plan file is not a valid JSON object")
                high_water = episode_item_id_high_water(current, episode)
                edit = ScriptPlanEdit(previous, kind, episode, high_water)
                edit.apply(request.operations)
                validated = self._validate_patch(kind, previous, edit)
                diagnostics = self._diagnostics(project_path, current, episode, validated, caps)

                def record_ids(project: dict[str, Any]) -> None:
                    entry = script_review.find_episode(project, episode)
                    if entry is None:
                        raise ScriptReviewError("episode_not_found")
                    if stored_item_id_high_water(entry) != high_water:
                        raise ScriptReviewError("revision_conflict", "The entry numbering of this episode has changed; reload it and submit again")
                    raise_item_id_high_water(entry, edit.issuer.last)

                script_review.write_formal_script_plan_locked(
                    project_path,
                    episode,
                    path,
                    validated,
                    expected_fingerprint=script_review.fingerprint_of_revision(revision),
                    project_update=record_ids if edit.issuer.last > high_water else None,
                )
            except ScriptPlanPatchError as exc:
                problem = exc.problem
            except ScriptReviewError as exc:
                action = {
                    "script_plan_confirmed": "patch_episode_script",
                    "revision_conflict": "get_script_plan_content",
                    "file_not_found": "generate_script_plan",
                }.get(exc.code, "get_script_plan_content")
                problem = ScriptBatchEditProblem(
                    code=exc.code,
                    reason=str(exc),
                    operation_index=None,
                    unit_id=None,
                    next_action=action,
                )
            except script_review.ScriptPlanWriteConflict as exc:
                revision = script_review.published_revision(exc.actual)
                problem = ScriptBatchEditProblem(
                    code="revision_conflict",
                    reason=str(exc),
                    operation_index=None,
                    unit_id=None,
                    next_action="get_script_plan_content",
                )
            else:
                return ScriptPlanPatchResult(
                    success=True,
                    episode=episode,
                    before_revision=revision,
                    revision=script_review.published_revision(script_review.content_fingerprint_of_data(validated)),
                    affected_ids=tuple(edit.affected),
                    **diagnostics,
                )
            return ScriptPlanPatchResult(
                success=False,
                episode=episode,
                before_revision=request.base_revision,
                revision=revision,
                problems=(problem,),
            )

    def _validate_patch(self, kind: str, previous: dict[str, Any], edit: ScriptPlanEdit) -> dict[str, Any]:
        try:
            validated = self._normalize_content(kind, previous, edit.content)
            _require_changed_speech_admitted(kind, previous, validated)
            return validated
        except ScriptReviewError as exc:
            if exc.admission is not None:
                problem = exc.admission.problems[0]
                position = next(
                    index
                    for index, entry in enumerate(edit.entries)
                    if isinstance(entry, dict) and entry.get(edit.id_field) == exc.admission.unit_id
                )
                location = problem.locations[0].path if problem.locations else ()
                field = "utterances" if kind == "drama" else "text"
                if not location:
                    location = (field,)
                raise edit.problem_for_content(
                    problem.code.value, (edit.root, position, *location), problem.reason.value
                ) from exc
            if isinstance(exc.__cause__, ValidationError):
                error = exc.__cause__.errors()[0]
                raise edit.problem_for_content("invalid_content", error["loc"], error["msg"]) from exc
            raise

    async def get_state(self, project_name: str, episode: int) -> dict[str, Any]:
        """Return the episode's content review state + structured intermediate content (for web rendering).

        ``content`` is the parsed structured script_plan (drama: {title, scenes[]}; narration: {segments[]};
        reference_video: {units[]}); None when the gate does not apply or the script_plan is missing / corrupt.

        ``supported_durations`` is the full structural tier set for the reference route's read-time migration; None
        when i2v is unknown, so r2v tiers are not borrowed to rewrite seconds. The selectable options in the UI are
        provided per bucket by ``get_reference_duration_tiers``.

        Tier resolution finishes before the disk reads and writes; the rest of the synchronous I/O is offloaded to a
        thread as a whole: ``file_lock`` is a blocking file lock and cannot be held across await, while tier
        resolution itself has to await the video capability query.
        """
        project = await asyncio.to_thread(self.pm.load_project, project_name)
        supported_durations = await self._resolve_supported_durations(project)
        caps = await resolve_plan_capabilities(project, self.config_resolver)
        return await run_sync_transaction(
            self._get_state_sync, project_name, project, episode, supported_durations, caps
        )

    def _get_state_sync(
        self,
        project_name: str,
        project: dict[str, Any],
        episode: int,
        supported_durations: list[int] | None,
        caps: PlanCapabilities,
        edit: tuple[object, str | None] | None = None,
    ) -> dict[str, Any]:
        """Synchronous body of ``get_state``: episode self-heal, read-time migration, state and fingerprint derivation,
        all done in one thread.

        ``project`` and ``supported_durations`` are fetched in advance by ``get_state`` and passed in: the migration
        does not change the video model configuration, and the tier table describes the same thing before and after
        the migration, so there is no need to recompute it inside the lock.
        """
        project_path = self.pm.get_project_path(project_name)
        path = script_review.script_plan_path(project_path, project, episode)
        if path is None and edit is not None:
            raise ScriptReviewError("not_applicable")
        content: dict[str, Any] | None = None
        fingerprint: str | None = None
        diagnostics = {"blocking_issues": [], "soft_violations": []}
        if path is not None:
            with self._locked_plan_project(project_name, project, episode, path) as current:
                project = self._require_episode(project_name, current, episode)
                content, project = self._read_script_plan_migrated(
                    project_name, project, episode, path, project_path, supported_durations
                )
                if edit is not None:
                    content = self._save_content_locked(
                        project_name, project, episode, project_path, path, content, *edit
                    )
                fingerprint = script_review.content_fingerprint(path)
                if fingerprint is not None:
                    diagnostics = self._diagnostics(project_path, project, episode, content, caps)
                status = script_review.review_status(project_path, project, episode)
        else:
            status = script_review.review_status(project_path, project, episode)
        return {
            **diagnostics,
            "revision": script_review.published_revision(fingerprint),
            "episode": episode,
            "content_mode": project.get("content_mode"),
            "status": status,
            "fingerprint": fingerprint,
            "confirmed_at": script_review.stored_review(project, episode).get("confirmed_at"),
            "content": content,
            "supported_durations": supported_durations,
            # Project-level "target duration per episode" preference (seconds), None if unset. The review panel uses
            # it to render the "episode total / target" comparison; it is returned with the state rather than having
            # the frontend send another project request, so the total and target the panel gets come from the same
            # read.
            "episode_target_duration": project_episode_target_duration(project),
            # The final script that confirming would overwrite (None if none): the content review page uses it to
            # render the confirm as danger and list the consequences.
            "script_overwrite": _overwrite_dict(project_path, project, episode) if path is not None else None,
        }

    async def get_reference_duration_tiers(
        self, project_name: str, episode: int, units: Sequence[dict[str, Any]] = ()
    ) -> dict | None:
        """Return the effective duration options of the reference route with reference images, and the per-unit bucket
        verdicts.

        ``units`` are the units of this episode's script plan: the ``units`` key gives, by ``unit_id``, the bucket
        each unit falls into based on its available reference images, that bucket's options, and how the declared
        references split; the panel picks options from these. Returns None for a non-reference route or when the
        video request facts of the r2v bucket cannot be resolved; the presentation layer then stays read-only.
        Project file reads are offloaded to a thread to avoid blocking the request loop.
        """
        project = await asyncio.to_thread(self.pm.load_project, project_name)
        if script_review.script_plan_kind(project) != "reference_video":
            return None
        request_facts = reference_request_facts_lookup(project, self.config_resolver)
        with_ref_facts = await request_facts("r2v")
        if isinstance(with_ref_facts, VideoRequestFactsFailure):
            return None
        project_path = await asyncio.to_thread(self.pm.get_project_path, project_name)
        unit_capabilities = await reference_unit_capabilities(
            project,
            project_path,
            units,
            request_facts=request_facts,
        )
        return {
            "with_references": list(with_ref_facts.allowed_durations),
            "units": unit_capabilities,
        }

    async def save_content(
        self, project_name: str, episode: int, content: object, base_fingerprint: str | None = None
    ) -> dict[str, Any]:
        """校验并落盘编辑后的结构化中间态（手动或 Agent 编辑后回写），返回最新状态（重新等待确认）。

        内容变更使指纹漂移，``get_state`` 据此自动回到 pending_review——保存即重新需要确认。
        已确认的脚本规划只读，保存抛 ``script_plan_confirmed``、不落盘；重跑脚本规划写出新内容后恢复可保存。

        ``base_fingerprint`` 是编辑方读取内容（``get_state``）时拿到的指纹：给定时在锁内与盘上
        现值比对，不一致（编辑期间另一写入方已改过 script_plan）抛 ``conflict``、不落盘——后写方拿
        409 冲突提示去刷新合并，先写方的内容不被静默覆盖。``None`` 不比对（无基线的直连调用）。

        """
        project = await asyncio.to_thread(self.pm.load_project, project_name)
        supported = await self._resolve_supported_durations(project)
        caps = await resolve_plan_capabilities(project, self.config_resolver)
        return await run_sync_transaction(
            self._get_state_sync, project_name, project, episode, supported, caps, (content, base_fingerprint)
        )

    def _save_content_locked(
        self,
        project_name: str,
        project: dict[str, Any],
        episode: int,
        project_path: Path,
        path: Path,
        previous: object,
        content: object,
        base_fingerprint: str | None,
    ) -> dict[str, Any]:
        kind, _ = self._resolve_script_plan_model(project, episode)
        self._reject_readonly_script_plan(project_name, project_path, episode)
        validated = self._normalize_content(kind, previous, content)
        expected = (
            script_review.fingerprint_of_revision(base_fingerprint)
            if base_fingerprint is not None
            else script_review.UNCHECKED_FINGERPRINT
        )

        def check_episode(current: dict[str, Any]) -> None:
            self._require_episode(project_name, current, episode)

        try:
            script_review.assert_base_fingerprint(path, expected)
            _require_changed_speech_admitted(kind, previous, validated)
            script_review.write_formal_script_plan_locked(
                project_path,
                episode,
                path,
                validated,
                project_check=check_episode,
            )
        except script_review.ScriptPlanWriteConflict as exc:
            raise ScriptReviewError("conflict", str(exc)) from exc
        return validated

    def _normalize_content(self, kind: str, previous: object, content: object) -> dict[str, Any]:
        try:
            validated = _SCRIPT_PLAN_CONTENT_MODEL[kind].model_validate(content).model_dump()
        except ValidationError as exc:
            _require_changed_speech_admitted(kind, previous, content)
            raise ScriptReviewError("invalid_content", str(exc)) from exc
        if kind == "drama":
            for scene in validated["scenes"]:
                if scene.get("needs_replan") is not True:
                    scene.pop("needs_replan", None)
        if not validated.get(NEW_ASSETS_FIELD):
            validated.pop(NEW_ASSETS_FIELD, None)
        return validated

    def _reject_readonly_script_plan(self, project_name: str, project_path: Path, episode: int) -> None:
        """持正式规划锁按最新确认记录拒绝只读规划的保存。"""
        project = self.pm.load_project(project_name)
        if script_review.formal_script_plan_confirmed(project_path, project, episode):
            raise ScriptReviewError("script_plan_confirmed")

    async def confirm(
        self, project_name: str, episode: int, *, overwrite_revision: str | None = None
    ) -> dict[str, Any]:
        """确认该集 script_plan：整份转为正式脚本，并在同一次写入里记录确认指纹，放行 prompt_authoring。

        无 script_plan / 不适用 / 集条目缺失 / script_plan 内容结构非法 / 转换准入
        不满足时抛 ScriptReviewError，由 router 映射 4xx。该集已有正式脚本时，``overwrite_revision``
        须等于其覆盖清单的 ``revision``（调用方认可覆盖的正是这一份）；缺失或不符时抛
        ``overwrite_required``，携带当前的覆盖清单，不写正式脚本与确认记录。

        档位表先于加锁解析（同 ``get_state``）：确认路径同样要对存量草稿做一次读时收编，收编
        用的档位表须与 gate 面板呈现的那份同源，否则确认会把面板上选不到的秒数固化到盘上。
        """
        project = await asyncio.to_thread(self.pm.load_project, project_name)
        supported_durations = await self._resolve_supported_durations(project)

        def _locate_overwrite() -> tuple[Path, script_review.FormalScriptOverwrite | None]:
            project_path = self.pm.get_project_path(project_name)
            return project_path, script_review.formal_script_overwrite(project_path, project, episode)

        project_path, overwrite = await asyncio.to_thread(_locate_overwrite)
        fingerprint = await run_sync_transaction(
            self._confirm_sync, project_name, project, episode, supported_durations
        )
        if overwrite is not None and script_review.fingerprint_of_revision(overwrite_revision) != overwrite.fingerprint:
            raise ScriptReviewError("overwrite_required", overwrite=overwrite.to_dict())
        await self._materialize(
            project_path,
            episode,
            plan_fingerprint=fingerprint,
            script_fingerprint=overwrite.fingerprint if overwrite is not None else None,
            capabilities=await resolve_plan_capabilities(project, self.config_resolver),
            capability_inputs=plan_capability_inputs(project),
        )
        return await self.get_state(project_name, episode)

    async def _materialize(
        self,
        project_path: Path,
        episode: int,
        *,
        plan_fingerprint: str,
        script_fingerprint: str | None,
        capabilities: PlanCapabilities,
        capability_inputs: tuple[object, ...],
    ) -> None:
        """Save the whole-episode conversion together with the confirm record; if the script plan or final script was
        changed during conversion, reject as a conflict.
        """
        confirmed_at = datetime.now(UTC).isoformat()

        def _record_confirmation(project: dict[str, Any]) -> None:
            if not script_review.apply_confirmation(project, episode, plan_fingerprint, confirmed_at):
                raise ScriptReviewError("episode_not_found")

        def validate_locked(project: dict[str, Any], path: Path) -> None:
            if plan_capability_inputs(project) != capability_inputs:
                raise ScriptReviewError("conversion_conflict", "The video model configuration has changed")
            diagnostics = self._diagnostics(project_path, project, episode, _read_json(path), capabilities)
            if issues := diagnostics["blocking_issues"]:
                raise ScriptReviewError("conversion_refused", "\n".join(issue["message"] for issue in issues))

        generator = await asyncio.to_thread(ScriptGenerator, project_path, config_resolver=self.config_resolver)
        try:
            await generator.materialize_script_plan(
                episode,
                expected_plan_revision=plan_fingerprint,
                expected_script_fingerprint=script_fingerprint,
                project_update=_record_confirmation,
                validate_locked=validate_locked,
            )
        except SpeechAdmissionError as exc:
            raise ScriptReviewError("speech_admission", admission=exc.admission) from exc
        except (ScriptWriteConflict, script_review.ScriptPlanWriteConflict) as exc:
            raise ScriptReviewError("conversion_conflict", str(exc)) from exc
        except VideoRequestFactsError as exc:
            # Video request facts cannot be resolved (no model configured, options missing / invalid, narrowed to an
            # empty set): return them to the user by the fact's problem code and parameters, same codes as precheck
            # and execution.
            raise ScriptReviewError("video_request_facts", exc.code, problem=exc.failure) from exc
        except script_review.ForeignFormalScriptError as exc:
            # Before the ValueError branch below: when the binding is lost and the canonical path holds another
            # episode's script, the conversion is rejected before writing, neither rebuilding that episode's script
            # nor changing this episode's binding, and the hint points to the place that can be acted on.
            raise ScriptReviewError("foreign_formal_script", str(exc), script_filename=exc.filename) from exc
        except NewAssetsError as exc:
            raise ScriptReviewError("invalid_new_assets", str(exc)) from exc
        except UnregisteredReferencesError as exc:
            raise ScriptReviewError("unregistered_references", str(exc)) from exc
        except UnitDurationOffTier as exc:
            # Before the ValueError branch below: a confirmed duration was narrowed out; give the current duration and
            # selectable options by the unit's position in the script plan.
            params = {
                "position": exc.position,
                "duration_seconds": exc.duration_seconds,
                "tiers": " / ".join(str(tier) for tier in exc.tiers),
            }
            raise ScriptReviewError("duration_off_tier", str(exc), params=params) from exc
        except (ValueError, FileNotFoundError, sqlite3.DatabaseError) as exc:
            raise ScriptReviewError("conversion_refused", str(exc)) from exc

    def _confirm_sync(
        self,
        project_name: str,
        project: dict[str, Any],
        episode: int,
        supported_durations: list[int] | None,
    ) -> str:
        """``confirm`` 的同步前半：读时收编、结构校验，返回待确认内容的指纹。"""
        project_path = self.pm.get_project_path(project_name)
        path = script_review.script_plan_path(project_path, project, episode)
        if path is None:
            raise ScriptReviewError("not_applicable")
        project = self._require_episode(project_name, project, episode)
        # Existing drafts get duration normalization before validation: the Agent / direct calls may confirm without
        # going through get_state. The same per-path lock covers the whole read-modify-write (including the
        # reference_video branch's own write below), so writes from save_content or migration cannot cut in midway;
        # _read_script_plan_migrated requires the caller to hold the lock.
        kind, model = self._resolve_script_plan_model(project, episode)
        with self.pm.file_lock(path):
            content, project = self._read_script_plan_migrated(
                project_name, project, episode, path, project_path, supported_durations
            )
            if content is None and not path.exists():
                raise ScriptReviewError("no_script_plan")
            # Before confirming, validate the script_plan structure with the script_plan variant model: content of
            # None (invalid JSON / not an object) is likewise rejected here by model_validate as invalid_content, and
            # is not let through just because "the file exists".
            try:
                validated = model.model_validate(content)
            except ValidationError as exc:
                raise ScriptReviewError("invalid_content", str(exc)) from exc
            try:
                resolve_new_assets(project, validated.model_dump().get(NEW_ASSETS_FIELD))
            except NewAssetsError as exc:
                raise ScriptReviewError("invalid_new_assets", str(exc)) from exc

            marked_shape = {
                "drama": ("scenes", "scenes"),
                "reference_video": ("units", "video_units"),
            }.get(kind)
            if marked_shape is not None:
                root, skeleton = marked_shape
                for unit in validated.model_dump()[root]:
                    if unit.get("needs_replan") is not True:
                        continue
                    admission = admit_script_unit(skeleton, unit)
                    raise ScriptReviewError("speech_admission", admission=admission)

            if kind == "reference_video":
                # The fingerprint is computed directly from the object just written, so the confirm record matches the
                # content actually written.
                dumped = validated.model_dump()
                for unit in dumped["units"]:
                    admission = admit_script_unit("video_units", unit)
                    if not admission.allowed:
                        raise ScriptReviewError("speech_admission", admission=admission)
            return script_review.content_fingerprint_of_data(content)


def _overwrite_dict(project_path: Path, project: Mapping[str, Any], episode: int) -> dict[str, Any] | None:
    overwrite = script_review.formal_script_overwrite(project_path, project, episode)
    return overwrite.to_dict() if overwrite is not None else None


def _read_json(path: Path) -> dict[str, Any] | None:
    """Read and parse a structured script_plan file; returns None when missing / invalid JSON / not an object (state is
    otherwise covered by fingerprint derivation).

    Tolerant reading reuses ``lib.infra.json_io.load_json_or_none`` (OSError / JSON / encoding errors become None),
    the same convention as the project's other JSON reads; this function adds a "top level must be an object" guard,
    and non-objects likewise return None.
    """
    data = load_json_or_none(path)
    return data if isinstance(data, dict) else None
