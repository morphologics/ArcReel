"""Host-independent implementations for ArcReel text-generation tools."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from dataclasses import field as dataclass_field
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, ValidationError

from lib.artifacts.artifact_manifest import (
    ArtifactBasis,
)
from lib.artifacts.artifact_provenance import ScriptPlanPromptVariant, build_script_plan_request
from lib.backends.http_status_errors import TextWaitTimeout
from lib.backends.providers import CallPurpose
from lib.backends.text_backends.base import TextGenerationRequest as BackendTextGenerationRequest
from lib.backends.text_backends.base import TextOutputTruncatedError, TextTaskType
from lib.backends.text_backends.reasoning import UnsupportedReasoningEffortError
from lib.backends.text_generator import TextGenerator
from lib.catalog.errors import ModelNotInCatalogError
from lib.config.resolver import ConfigResolver, NoAvailableProviderError
from lib.episode.episode_ids import describe_episode_for_agent
from lib.episode.episode_paths import (
    SCRIPT_PLAN_FILENAMES,
    episode_drafts_dir,
    episode_source_relpath,
)
from lib.episode.source_kinds import DEFAULT_SOURCE_KIND
from lib.generation.video_request_facts import (
    VideoRequestFacts,
    VideoRequestFactsError,
    VideoRequestFactsFailure,
    plan_capability_inputs,
    planning_durations,
    require_video_request_facts,
)
from lib.i18n import _ as translate
from lib.infra.async_thread import run_noninterruptible_async, run_noninterruptible_sync
from lib.infra.json_io import load_json_or_none
from lib.infra.schema_guards import is_int, is_str
from lib.infra.text_utils import strip_json_code_fences
from lib.project.asset_types import ASSET_SPECS
from lib.project.project_manager import ProjectManager, find_episode, is_reference_video_project
from lib.prompts.prompt_builders_reference import build_reference_units_split_prompt
from lib.prompts.prompt_builders_script import build_narration_split_prompt, build_normalize_prompt
from lib.script import script_review
from lib.script.draft_violation import DraftViolation, violation_entries
from lib.script.item_ids import ItemIdIssuer, max_item_number, raise_item_id_high_water
from lib.script.plan_new_assets import (
    NEW_ASSETS_FIELD,
    dedupe_new_assets,
    with_new_assets,
)
from lib.script.prompt_authoring_scope import PromptOverwriteRequired, prompt_overwrite_with_text
from lib.script.reference_video.script_preview import (
    WARN_UNIT_WITHOUT_SCENE,
)
from lib.script.reference_video.text_parser import extract_mentions
from lib.script.reference_video.voice_settings import VoiceRenderSettings
from lib.script.script_generator import (
    AdScriptOverwriteRequired,
    AdScriptRejected,
    PromptAuthoringTargetError,
    PromptAuthoringUnitRejected,
    ScriptGenerator,
)
from lib.script.script_models import (
    build_drama_script_plan_model,
    build_narration_script_plan_model,
    build_reference_units_script_plan_model,
)
from lib.script.script_plan_entries import ScriptPlanKind, entry_id_field, plan_variant
from lib.script.script_plan_validation import (
    ReferenceSplitCaps,
    ScriptPlanValidation,
    SoftViolation,
    read_episode_plan_source,
    validate_script_plan,
)
from lib.script.script_skeleton import resolve_kind_items
from lib.script.storyboard_mentions import render_storyboard_mention_warnings, storyboard_mention_warnings
from lib.workflow.operation_admission import (
    AdmissionReason,
    OperationAdmission,
    ad_inputs_present,
    admit_ad_script,
    admit_author_prompts,
    admit_script_plan,
    uses_reference_unit_authoring,
)
from lib.workflow.workflow_state import WorkflowStateService
from server.services.tasks.video_caps import reference_request_facts_lookup, storyboard_request_facts

logger = logging.getLogger(__name__)

# Length limit for Agent-supplied instructions: overly long input makes token usage run away and dilutes the model's
# handling of the source text, so exceeding it is rejected early as a parameter error. The limit is generous enough
# for instruction text and only blocks pathological input; shared by text generation and episode planning.
MAX_INSTRUCTIONS_LEN = 4000

#: Refusal message given by the prompt authoring tool's request model when it receives the removed ``scope`` parameter.
SCOPE_REMOVED_MESSAGE = (
    "the scope parameter has been removed: generate_episode_script by default authors only the entries of the final "
    "script that are still pending; to overwrite entries that already have prompts, name them in entry_ids and pass "
    "rewrite=true; to redo the whole episode, re-run script planning and confirm the content again."
)


@dataclass(frozen=True, slots=True)
class TextGenerationRequest:
    episode: int
    source: str | None = None
    instructions: str | None = None
    dry_run: bool = False
    entry_ids: tuple[str, ...] = ()
    #: Prompt authoring explicitly rewrites all visual layers of the entries in scope; when False, only fills missing
    #: visual layer fields.
    rewrite: bool = False
    #: Fingerprint of the final script the user approved overwriting, taken from ``prompt_overwrite.revision``; for a
    #: whole redo, taken from ``script_overwrite.revision``.
    overwrite_revision: str | None = None
    regenerate: bool = False

    def __post_init__(self) -> None:
        if not is_int(self.episode, minimum=1):
            raise ValueError("episode must be a positive integer")
        # After a JSON round trip of the queue payload, entry_ids is a list: normalize it to a tuple here so the two
        # paths "constructed from the tool entry" and "restored from the payload" get the same value, and the task
        # fact comparison does not diverge on container type.
        entry_ids = tuple(self.entry_ids)
        if any(not is_str(entry_id) or not entry_id for entry_id in entry_ids):
            raise ValueError("entry_ids must be non-empty strings")
        object.__setattr__(self, "entry_ids", entry_ids)

    def to_payload(self) -> dict[str, object]:
        """Queue task payload: only JSON-native types.

        ``asdict`` leaves ``entry_ids`` as a tuple, while the same payload read back from the database is a list;
        the comparison "is this request the same thing as the running task" is by value equality, and the two
        container types would make the same request look different, turning an idempotent submit into a task
        conflict.
        """
        return {**asdict(self), "entry_ids": list(self.entry_ids)}


@dataclass(frozen=True, slots=True)
class TextGenerationResult:
    message: str
    #: Locale-neutral ``{"key", "params"}`` warning entries (such as ``@[name]`` in a visual description without a
    #: bound reference image), the same shape as the task's ``result.warnings``; the read side renders them per
    #: language.
    warnings: list[dict[str, Any]] = dataclass_field(default_factory=list)
    #: New assets and derivatives registered by this ad/short whole generation (``{"type", "name"}``), handed to the
    #: Web with the task result for listing.
    new_assets: list[dict[str, str]] = dataclass_field(default_factory=list)
    #: Prompt authoring had no entries pending authoring and did not call the text model; the Web uses this to prompt
    #: the user to tick overwrite and rewrite.
    no_pending_authoring: bool = False
    blocking_issues: list[dict[str, Any]] = dataclass_field(default_factory=list)


@dataclass(frozen=True, slots=True, kw_only=True)
class ReferenceAuthoringResult(TextGenerationResult):
    outcome: Literal["complete", "partial"]
    written_ids: list[str]
    failed_units: list[dict[str, str]]


class TextGenerationError(Exception):
    """Expected refusal from a text-generation handler."""


class UnexpectedTextGenerationError(TextGenerationError):
    """Unexpected failure during generation, with the original exception in ``__cause__``: callers use it to tell a
    provider refusal from a retryable task failure.
    """


class PromptAuthoringInputError(TextGenerationError):
    """The prompt authoring input did not pass the pre-check before calling the text model and can only be authored
    after the input is changed; carries the task failure's problem code and parameters.
    """

    def __init__(self, message: str, *, code: str, params: dict[str, Any]) -> None:
        super().__init__(message)
        self.code = code
        self.params = params


class PromptOverwriteRequiredError(TextGenerationError):
    """An explicit prompt rewrite would replace existing visual layer content, and the caller has not approved
    overwriting; carries the loss list (including ``text``).
    """

    def __init__(self, message: str, overwrite: dict[str, Any]) -> None:
        super().__init__(message)
        self.overwrite = overwrite


def _prompt_overwrite_error(episode_label: str, exc: PromptOverwriteRequired) -> PromptOverwriteRequiredError:
    overwrite = prompt_overwrite_with_text(exc.overwrite.to_dict(), translate)
    return PromptOverwriteRequiredError(
        f"⚠️ The explicit rewrite of {episode_label} needs the user to confirm the overwrite; the text model was not called and nothing was written.\n{overwrite['text']}\n"
        "First relay the loss list above to the user verbatim; after explicit consent, call again with "
        "overwrite_revision=params.prompt_overwrite.revision. "
        "If the final script changes again in the meantime, the call is refused again with a new list.",
        overwrite,
    )


class AdScriptRejectedError(TextGenerationError):
    """Output violations of an ad/short whole generation: the task fails, and the final script, assets and draft all
    stay unchanged; carries per-item violations.
    """

    def __init__(self, message: str, problems: Sequence[str]) -> None:
        super().__init__(message)
        self.problems = tuple(problems)


class VideoRequestFactsUnavailableError(TextGenerationError):
    """The video request facts cannot be resolved (model capability not met, duration options missing, etc.), so the
    text task cannot continue; carries the failure object.

    The problem code, parameters and fix guidance of ``failure`` go into the tool problem and task failure as is;
    the read side renders the reason by problem code.
    """

    def __init__(self, failure: VideoRequestFactsFailure) -> None:
        super().__init__(video_facts_failure_text(failure))
        self.failure = failure


class ScriptOverwriteRequiredError(TextGenerationError):
    """Content review would overwrite the episode's existing final script, and the caller has not approved overwriting;
    carries the summary of entries and artifacts to be removed.
    """

    def __init__(self, message: str, overwrite: dict[str, Any] | None) -> None:
        super().__init__(message)
        self.overwrite = overwrite


_PRESERVED_PLAN = "The original plan was kept. While it awaits confirmation you can keep editing it, or adjust the instructions and generate again."


def _generation_issues(issues: list[DraftViolation], baseline: str | None) -> str:
    if not issues:
        return ""
    report = "\nConfirmation blockers:\n" + "\n".join(f"- [{issue.code}] {issue}" for issue in issues)
    if baseline is not None:
        raise TextGenerationError(f"{_PRESERVED_PLAN}{report}")
    return report


PlanCapabilities = list[int] | ReferenceSplitCaps | VideoRequestFactsFailure | None


async def resolve_plan_capabilities(project: dict[str, Any], resolver: ConfigResolver | None) -> PlanCapabilities:
    try:
        if script_review.script_plan_kind(project) == "reference_video":
            return await fetch_reference_split_caps(project, config_resolver=resolver)
        if script_review.script_plan_kind(project) is not None:
            return (await fetch_storyboard_durations(project, config_resolver=resolver))[1]
    except VideoRequestFactsError as exc:
        return exc.failure
    return None


def _retain_ids_for_identical_plan(path: Path, content: dict[str, Any], kind: ScriptPlanKind) -> bool:
    key = plan_variant(kind).plan_items_key
    previous = load_json_or_none(path)
    id_field = entry_id_field(kind)
    old = previous.get(key) if isinstance(previous, dict) else None
    if (
        isinstance(old, list)
        and len(old) == len(content[key])
        and all(isinstance(item, dict) and isinstance(item.get(id_field), str) for item in old)
    ):
        same_ids = [item | {id_field: prior[id_field]} for item, prior in zip(content[key], old, strict=True)]
        if content | {key: same_ids} == previous:
            content[key][:] = same_ids
            return True
    return False


def _assign_item_ids(items: Sequence[dict[str, Any]], id_field: str, item_ids: Sequence[str]) -> None:
    for item, item_id in zip(items, item_ids, strict=True):
        item[id_field] = item_id


async def _commit_generated_plan(
    projects: ProjectManager,
    project_name: str,
    project_path: Path,
    episode: int,
    kind: ScriptPlanKind,
    content: dict[str, Any],
    project: dict[str, Any],
    resolver: ConfigResolver,
    formal_baseline: str | None,
    basis: ArtifactBasis,
    before_commit: Callable[[], None] | None = None,
    before_register: Callable[[], None] | None = None,
) -> tuple[ScriptPlanValidation, str]:
    latest = await run_noninterruptible_sync(projects.load_project, project_name)
    capability_inputs = plan_capability_inputs(latest)
    capabilities = await run_noninterruptible_async(resolve_plan_capabilities(latest, resolver))
    preserved = f". {_PRESERVED_PLAN}" if formal_baseline is not None else "; please generate again."

    def check_capabilities(current: dict[str, Any]) -> None:
        if plan_capability_inputs(current) != capability_inputs or script_review.script_plan_kind(current) != kind:
            raise TextGenerationError(f"The video model configuration has changed{preserved}")

    def commit() -> tuple[ScriptPlanValidation, str]:
        path = script_review.script_plan_path(project_path, project, episode)
        assert path is not None
        pm = ProjectManager.for_project_dir(project_path)
        if before_commit:
            before_commit()
        with script_review.formal_script_plan_lock(project_path, episode, path):
            try:
                script_review.assert_base_fingerprint(path, formal_baseline)
            except script_review.ScriptPlanWriteConflict as exc:
                raise TextGenerationError(f"formal_revision_conflict: {exc}. {_PRESERVED_PLAN}") from exc
            variant = plan_variant(kind)
            key = variant.plan_items_key
            id_field = entry_id_field(kind)
            current = projects.load_project(project_name)
            check_capabilities(current)
            validation_source = read_episode_plan_source(project_path, current, episode)
            if formal_baseline is not None:
                if validation_source.text is None and validation_source.problem is None:
                    raise TextGenerationError(f"This episode has no source text. {_PRESERVED_PLAN}")
                retained = _retain_ids_for_identical_plan(path, content, kind)
            else:
                retained = False

            project_update = None
            if not retained:
                floor = pm.episode_item_id_floor(project_name, current, episode)
                issuer = ItemIdIssuer(
                    episode, variant.skeleton_kind, max(floor, max_item_number(plan_item_ids(path), episode))
                )
                _assign_item_ids(content[key], id_field, [issuer.issue() for _ in content[key]])

                def record_ids(locked_project: dict[str, Any]) -> None:
                    if pm.episode_item_id_floor(project_name, locked_project, episode) != floor:
                        raise TextGenerationError(f"The entry numbering of this episode has changed{preserved}")
                    entry = find_episode(locked_project, episode)
                    if entry is not None:
                        raise_item_id_high_water(entry, issuer.last)

                project_update = record_ids

            validation = validate_script_plan(
                kind,
                content,
                project=current,
                project_path=project_path,
                episode=episode,
                source=validation_source,
                capabilities=capabilities,
            )
            report = _generation_issues(validation.blocking_issues, formal_baseline)
            if kind == "drama":
                for issue in validation.blocking_issues:
                    if issue.reason is not None and issue.item_index is not None:
                        content[key][issue.item_index]["needs_replan"] = True
            try:
                script_review.write_formal_script_plan_locked(
                    project_path,
                    episode,
                    path,
                    content,
                    expected_fingerprint=formal_baseline,
                    basis=basis,
                    generated_from=project,
                    project_check=check_capabilities,
                    project_update=project_update,
                    before_register=before_register,
                )
            except TextGenerationError:
                raise
            except Exception as exc:
                if formal_baseline is not None:
                    raise UnexpectedTextGenerationError(f"{exc}. {_PRESERVED_PLAN}") from exc
                raise
            return validation, report

    return await run_noninterruptible_sync(commit)


def plan_item_ids(path: Path) -> list[str]:
    """Entry numbers (in order) of the script plan on disk; empty when the file is missing or unreadable. The unit
    array key of a reference-to-video plan is ``units``.
    """
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(content, dict) and "units" in content:
            items, id_field = content["units"], "unit_id"
        else:
            items, id_field, _kind = resolve_kind_items(content)
    except (OSError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    return [item[id_field] for item in items if isinstance(item, dict) and isinstance(item.get(id_field), str)]


def _instructions(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TextGenerationError("❌ Invalid parameter: instructions must be text")
    if len(value) > MAX_INSTRUCTIONS_LEN:
        raise TextGenerationError(
            f"❌ Invalid parameter: instructions too long ({len(value)} characters, limit {MAX_INSTRUCTIONS_LEN}); shorten them and try again"
        )
    return value.strip() or None


def _project_default_duration(project: dict[str, Any]) -> int | None:
    """The raw default seconds value the user configured in the project; invalid values count as unconfigured."""
    raw = project.get("default_duration")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def video_facts_failure_text(failure: VideoRequestFactsFailure) -> str:
    """Explanation returned to the Agent when the video request facts cannot be resolved: states the reason and way out
    per problem code, with a summary of the problem code and parameters.

    The problem code and parameters are the failure contract, same codes as preflight and execution.
    """
    params: dict[str, Any] = failure.parameters()
    return f"❌ {translate(failure.code, **params)} ({failure.summary()})"


async def fetch_storyboard_durations(
    project: dict[str, Any],
    *,
    config_resolver: ConfigResolver | None = None,
) -> tuple[int | None, list[int]]:
    """``(default_duration, supported_durations)`` for storyboard-route script planning, with options from the
    storyboard bucket's video request facts.

    ``supported_durations`` has already been narrowed by the duration linkage constraint for the project resolution
    (borrowing the planning options when the duration is fixed by the endpoint), the same result as storyboard
    preflight and execution: the full set declared by the model does not include the "resolution↔duration"
    constraint, and handing an un-narrowed set to the LLM would produce durations certain to be rejected at
    execution. If the facts cannot be resolved (model not configured, options missing / invalid, narrowed to an
    empty set), :class:`VideoRequestFactsError` is raised with no fallback to any option.

    A ``default_duration`` that is not an option member is treated as None (i.e. back to the "auto" option, letting
    the model pick by content pacing): the project stores the user's raw configured value, which may fall outside
    the set after narrowing, and ``build_normalize_prompt`` is fail-loud for a non-member default -- not mapping it
    to None would turn "a saved out-of-range default duration" into a hard failure of the whole tool.
    """
    facts = require_video_request_facts(await storyboard_request_facts(project, config_resolver))
    durations = planning_durations(facts)
    default = _project_default_duration(project)
    return (default if default in durations else None), durations


def _parse_script_plan_json(response_text: str, model: type[BaseModel], *, label: str, top_shape: str) -> dict:
    """Parse and validate the script_plan structured response into a dict; on validation failure fail loud with
    ValueError, never returning unvalidated content.

    ``model`` is the same dynamic schema (i.e. response_schema) the call site builds from ``supported_durations``,
    so local validation matches response_schema: even if the backend does not strictly enforce the schema, durations
    outside supported_durations and missing fields are caught here. Validation failure raises instead of degrading
    to keep the raw JSON -- otherwise unvalidated content would be written to disk as the final script_plan file
    (downstream reads only guard the outermost shape and let it through), dragging invalid durations / missing
    fields until prompt_authoring or the final save_script before they surface. Same convention as narration's
    strict read in _load_narration_script_plan: only schema-validated content becomes the persisted script_plan
    source of truth.
    """
    text = strip_json_code_fences(response_text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"{label}: JSON parse failed: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"{label} has an invalid structure: top level must be an object {top_shape}")
    try:
        return model.model_validate(data).model_dump()
    except ValidationError as e:
        raise ValueError(f"{label}: structure validation failed: {e}") from e


def _parse_normalized_content(response_text: str, model: type[BaseModel]) -> dict:
    """Parse the drama script_plan (normalize) response: see ``_parse_script_plan_json``."""
    return _parse_script_plan_json(response_text, model, label="script_plan normalized content", top_shape="{title, scenes}")


def load_script_plan_source_with_basis(
    project_path: Path,
    source: str | None,
    project: dict[str, Any],
    episode: int,
    expected_variant: ScriptPlanPromptVariant,
) -> tuple[str, dict[str, object], ArtifactBasis]:
    """Freeze the exact source text and project semantics consumed by a script_plan request."""

    novel_text = _canonical_plan_source(project_path, project, episode, source)
    prompt_inputs, basis = build_script_plan_request(
        novel_text,
        episode=episode,
        project=project,
        expected_variant=expected_variant,
    )
    return novel_text, prompt_inputs, basis


class OperationNotAdmittedError(TextGenerationError):
    """Structural admission of the AI operation does not hold; ``reason`` matches the reason code of the same operation
    in the workflow status ``operations``.
    """

    def __init__(self, operation: str, admission: OperationAdmission, message: str) -> None:
        super().__init__(message)
        self.operation = operation
        self.reason = admission.reason


def _refusal_text(reason: AdmissionReason | None, episode: int | None, detail: str = "") -> str:
    where = translate("operation_episode", episode=episode) if episode is not None else translate("operation_project")
    code = reason.value if reason is not None else "refused"
    text = f"⏸️ {translate(f'operation_{code}', where=where)} ({code})."
    return f"{text}{detail}" if detail else text


def require_admitted(
    operation: str, admission: OperationAdmission, *, episode: int | None = None, detail: str = ""
) -> None:
    """Refuse when admission does not hold: the reason code shares its source with the workflow status and the text
    only relays it; ``detail`` adds the remedy the entry point itself knows.
    """
    if not admission.admitted:
        raise OperationNotAdmittedError(operation, admission, _refusal_text(admission.reason, episode, detail))


def _ad_overwrite_error(
    episode_label: str, overwrite: script_review.FormalScriptOverwrite
) -> ScriptOverwriteRequiredError:
    rendered = script_review.overwrite_with_text(overwrite.to_dict(), translate)
    assert rendered is not None
    return ScriptOverwriteRequiredError(
        f"⚠️ A full redo of {episode_label} would replace the existing final script and needs the user to confirm "
        "the overwrite; the text model was not called and nothing was written.\n"
        f"{rendered['text']}\n"
        "First relay the loss list above to the user verbatim; after explicit consent, call again with "
        "regenerate=true and overwrite_revision=params.script_overwrite.revision. If the final script changes again "
        "in the meantime, the call is refused again with a new list.",
        rendered,
    )


def _regenerate_preflight(
    project_path: Path, episode: int, *, content_mode: str | None, formal_present: bool, overwrite_revision: str | None
) -> None:
    """Admission and overwrite confirmation of a whole redo: only applies to ad/short, and when a final script exists
    its loss list must be approved.
    """
    if content_mode != "ad":
        raise TextGenerationError(
            "❌ regenerate only applies to ads/shorts; to redo a whole episode of another project type, rerun script planning and confirm the content again"
        )
    projects = ProjectManager.for_project_dir(project_path)
    project = projects.load_project(project_path.name)
    admission = admit_ad_script(
        content_mode, formal_script=formal_present, ad_inputs=ad_inputs_present(project), regenerate=True
    )
    require_admitted("generate_script", admission, episode=episode)
    overwrite = script_review.formal_script_overwrite(project_path, project, episode)
    if overwrite is not None and script_review.fingerprint_of_revision(overwrite_revision) != overwrite.fingerprint:
        raise _ad_overwrite_error(describe_episode_for_agent(project, episode), overwrite)


def prompt_authoring_preflight(
    project_path: Path,
    episode: int,
    *,
    entry_ids: Sequence[str] = (),
    rewrite: bool = False,
    overwrite_revision: str | None = None,
    regenerate: bool = False,
) -> None:
    """复用制作状态的正式脚本、待编写条目事实，再调用同一份准入谓词。"""
    projects = ProjectManager.for_project_dir(project_path)
    status = WorkflowStateService(projects).get_status(project_path.name, episode)
    if status.blockers:
        raise TextGenerationError("; ".join(blocker.reason for blocker in status.blockers))
    content = status.content
    content_mode = status.project.content_mode
    formal_present = (
        status.target is not None
        and status.target.episode == episode
        and content is not None
        and content.formal_script == "present"
    )
    if regenerate:
        _regenerate_preflight(
            project_path,
            episode,
            content_mode=content_mode,
            formal_present=formal_present,
            overwrite_revision=overwrite_revision,
        )
        return
    if content_mode == "ad" and not formal_present:
        operation = status.operations.get("generate_script")
        if operation is None:
            raise TextGenerationError(translate("operation_admission_unavailable", episode=episode))
        require_admitted("generate_script", OperationAdmission(**operation.model_dump()), episode=episode)
        return
    reference_authoring = uses_reference_unit_authoring(content_mode, status.project.generation_mode)
    admission = admit_author_prompts(
        formal_script=formal_present,
        pending_ids=content.pending_authoring_ids if content is not None else [],
        explicit_ids=entry_ids,
    )
    if reference_authoring and admission.reason is AdmissionReason.NO_PENDING_AUTHORING:
        return
    detail = ""
    if admission.reason is AdmissionReason.NO_PENDING_AUTHORING:
        redo = translate("operation_redo_ad" if content_mode == "ad" else "operation_redo_episode")
        detail = f"{translate('operation_rewrite_hint')}{redo}"
    require_admitted("author_prompts", admission, episode=episode, detail=detail)
    if rewrite:
        try:
            ScriptGenerator(project_path).prompt_overwrite(
                episode, entry_ids=entry_ids, rewrite=rewrite, overwrite_revision=overwrite_revision
            )
        except PromptAuthoringTargetError as exc:
            raise TextGenerationError(f"❌ Invalid authoring scope: {exc}") from exc
        except PromptOverwriteRequired as exc:
            raise _prompt_overwrite_error(
                describe_episode_for_agent(projects.load_project(project_path.name), episode), exc
            ) from exc


def script_plan_preflight(project_path: Path, project: Mapping[str, Any], episode: int, source: str | None) -> None:
    _canonical_plan_source(project_path, project, episode, source)


def _canonical_plan_source(project_path: Path, project: Mapping[str, Any], episode: int, source: str | None) -> str:
    canonical = episode_source_relpath(episode)
    if source is not None and source != canonical:
        raise TextGenerationError(f"source only accepts the canonical source path of this episode: {canonical}")
    current = read_episode_plan_source(project_path, project, episode)
    require_admitted(
        "prepare_script_plan",
        admit_script_plan(project.get("content_mode", "narration"), episode_source=current.path is not None),
        episode=episode,
        detail=translate("operation_episode_source_location", path=episode_source_relpath(episode)),
    )

    if current.problem:
        raise TextGenerationError(str(current.problem))
    assert current.text is not None
    return current.text


def _load_project_context(projects: ProjectManager, project_name: str) -> tuple[Path, dict[str, Any]]:
    return projects.get_project_path(project_name), projects.load_project(project_name)


def _formal_script_exists(project_path: Path, project: dict[str, Any], episode: int) -> bool:
    return (project_path / "scripts" / script_review.formal_script_filename(project_path, project, episode)).exists()


async def generate_episode_script(
    request: TextGenerationRequest,
    *,
    project_name: str,
    projects: ProjectManager,
    config_resolver: ConfigResolver,
) -> TextGenerationResult:
    episode = request.episode
    instructions = _instructions(request.instructions)
    project_path = await asyncio.to_thread(projects.get_project_path, project_name)
    await asyncio.to_thread(
        prompt_authoring_preflight,
        project_path,
        episode,
        entry_ids=request.entry_ids,
        rewrite=request.rewrite,
        overwrite_revision=request.overwrite_revision,
        regenerate=request.regenerate,
    )

    try:
        if request.dry_run:
            generator = await asyncio.to_thread(
                ScriptGenerator,
                project_path,
                config_resolver=config_resolver,
            )
            prompt = await generator.build_prompt(
                episode, instructions=instructions, entry_ids=request.entry_ids, rewrite=request.rewrite
            )
            return TextGenerationResult(f"DRY RUN — this is the prompt that would be sent to the text model:\n\n{prompt}")

        generator = await ScriptGenerator.create(
            project_path,
            config_resolver=config_resolver,
        )
        # When a final script exists, only author entries; an ad project generates the whole thing only when it has no
        # final script yet.
        formal_existed = await asyncio.to_thread(_formal_script_exists, project_path, generator.project_json, episode)
        rewritten: list[str] = []
        skipped: list[str] = []
        registered: list[dict[str, str]] = []
        failed_units: list[dict[str, str]] = []
        result_path = await generator.generate(
            episode=episode,
            instructions=instructions,
            entry_ids=request.entry_ids,
            rewrite=request.rewrite,
            overwrite_revision=request.overwrite_revision,
            rewritten_entry_ids=rewritten,
            skipped_entry_ids=skipped,
            failed_units=failed_units,
            regenerate=request.regenerate,
            registered_assets=registered,
        )
    except AdScriptRejected as exc:
        raise AdScriptRejectedError(
            f"❌ The AI-generated script for {await _describe(projects, project_name, episode)} is invalid; no final script was written and no assets were registered:\n"
            + "\n".join(f"   - {problem}" for problem in exc.problems)
            + "\n   You can regenerate with extra instructions addressing these problems.",
            exc.problems,
        ) from exc
    except AdScriptOverwriteRequired as exc:
        raise _ad_overwrite_error(await _describe(projects, project_name, episode), exc.overwrite) from exc
    except PromptOverwriteRequired as exc:
        raise _prompt_overwrite_error(await _describe(projects, project_name, episode), exc) from exc
    except PromptAuthoringUnitRejected as exc:
        raise PromptAuthoringInputError(str(exc), code=exc.code, params=exc.params) from exc
    except PromptAuthoringTargetError as exc:
        # A named entry not in the final script is the caller's error: report "generation refused" rather than letting
        # it surface as internal_error, which would lead the Agent to retry the same certain-to-fail parameters as is.
        raise TextGenerationError(f"❌ Invalid authoring scope: {exc}") from exc
    except VideoRequestFactsError as exc:
        raise VideoRequestFactsUnavailableError(exc.failure) from exc
    except FileNotFoundError as exc:
        raise TextGenerationError(f"❌ File error: {exc}") from exc
    skipped_note = (
        f"\n   Entries left unchanged (visual layer already complete): {', '.join(skipped)} (pass rewrite=true to overwrite)" if skipped else ""
    )
    if not rewritten and formal_existed and not request.regenerate:
        redo = (
            "to redo the whole script, pass regenerate=true" if generator.content_mode == "ad" else "to redo the whole episode, rerun script planning and confirm again"
        )
        return TextGenerationResult(
            f"✅ {describe_episode_for_agent(generator.project_json, episode)} has no entries waiting to be written; "
            f"the text model was not called and the final script is unchanged: "
            f"{result_path.relative_to(project_path).as_posix()}{skipped_note}\n"
            f"   To overwrite an existing visual layer, name it in entry_ids and pass rewrite=true; {redo}.",
            no_pending_authoring=True,
        )
    rewritten_note = ", ".join(rewritten) if rewritten else "whole script generated"
    status = "partially complete" if failed_units else "complete"
    summary = (
        f"✅ Script generation {status}: {result_path.relative_to(project_path).as_posix()}\n"
        f"   Entries written this time: {rewritten_note}{skipped_note}"
    )
    if registered:
        labels = {asset_type: spec.label_zh for asset_type, spec in ASSET_SPECS.items()}
        summary += "\n   New assets registered this time (to be generated): " + ", ".join(
            f"{labels.get(asset['type'], asset['type'])} \"{asset['name']}\"" for asset in registered
        )
    warnings = await asyncio.to_thread(_rewritten_mention_warnings, projects, project_name, result_path, rewritten)
    summary += _unbound_mentions_note(warnings)
    if rewritten and is_reference_video_project(generator.project_json) and generator.content_mode != "ad":
        if failed_units:
            summary += "\n" + "\n".join(
                f"{unit['unit_id']}: {unit['message']} {unit.get('abort_reason', '')}".rstrip() for unit in failed_units
            )
        return ReferenceAuthoringResult(
            summary,
            warnings,
            outcome="partial" if failed_units else "complete",
            written_ids=rewritten,
            failed_units=failed_units,
        )
    return TextGenerationResult(summary, warnings, new_assets=registered)


def _rewritten_mention_warnings(
    projects: ProjectManager,
    project_name: str,
    result_path: Path,
    rewritten: Sequence[str],
) -> list[dict[str, Any]]:
    """``@[name]`` without a bound reference image in the visual descriptions of the entries rewritten this time; if
    the script cannot be read back, the receipt is not blocked.
    """
    if not rewritten:
        return []
    try:
        project = projects.load_project(project_name)
        script = projects.load_script_readonly(project_name, result_path.name)
    except (OSError, ValueError):
        # The script is already on disk; the receipt must not fail because reading it back failed (file missing, I/O
        # fault, invalid JSON).
        return []
    return storyboard_mention_warnings(project, script, unit_ids=rewritten)


def _unbound_mentions_note(warnings: Sequence[Mapping[str, Any]]) -> str:
    return "".join(f"\n   ⚠️ {line}" for line in render_storyboard_mention_warnings(warnings, translate))


async def _describe(projects: ProjectManager, project_name: str, episode: int) -> str:
    return describe_episode_for_agent(await asyncio.to_thread(projects.load_project, project_name), episode)


async def confirm_script_review(
    episode: int,
    *,
    overwrite_revision: str | None = None,
    project_name: str,
    projects: ProjectManager,
    config_resolver: ConfigResolver,
) -> TextGenerationResult:
    from server.services.project.script_review import ScriptReviewError, ScriptReviewService

    try:
        state = await ScriptReviewService(projects, config_resolver=config_resolver).confirm(
            project_name, episode, overwrite_revision=overwrite_revision
        )
    except ScriptReviewError as exc:
        if exc.code == "overwrite_required":
            overwrite = script_review.overwrite_with_text(exc.overwrite, translate)
            loss_text = overwrite["text"] if overwrite is not None else ""
            raise ScriptOverwriteRequiredError(
                f"⚠️ {await _describe(projects, project_name, episode)} needs the user to confirm the overwrite; nothing was written.\n{loss_text}\n"
                "First relay the loss list above to the user verbatim; after explicit consent, confirm again with "
                "overwrite_revision=params.script_overwrite.revision. "
                "If the final script changes again in the meantime, the call is refused again with a new list.",
                overwrite,
            ) from exc
        if exc.problem is not None:
            raise VideoRequestFactsUnavailableError(exc.problem) from exc
        raise TextGenerationError(f"❌ Could not confirm the script_plan content ({exc.code}): {exc.message or exc.code}") from exc
    return TextGenerationResult(
        f"✅ The script_plan of {await _describe(projects, project_name, episode)} is confirmed and was converted "
        f"into the final script as a whole; all shots are waiting to be written, "
        f"prompt_authoring visual generation is now allowed (status={state['status']})"
    )


async def generate_drama_script_plan(
    request: TextGenerationRequest,
    *,
    project_name: str,
    projects: ProjectManager,
    config_resolver: ConfigResolver,
    before_register: Callable[[], None] | None = None,
) -> TextGenerationResult:
    episode = request.episode
    instructions = _instructions(request.instructions)
    project_path, project = await asyncio.to_thread(_load_project_context, projects, project_name)
    formal_baseline: str | None = None
    try:
        novel_text, prompt_inputs, script_plan_basis = await asyncio.to_thread(
            load_script_plan_source_with_basis,
            project_path,
            request.source,
            project,
            episode,
            "drama",
        )
    except ValueError as exc:
        raise TextGenerationError(f"❌ {exc}") from exc

    try:
        default_duration, supported_durations = await fetch_storyboard_durations(
            project, config_resolver=config_resolver
        )
        prompt = build_normalize_prompt(
            novel_text=novel_text,
            project_overview=cast(dict[str, Any], prompt_inputs["project_overview"]),
            style=cast(str, prompt_inputs["style"]),
            characters=cast(dict[str, Any], prompt_inputs["characters"]),
            scenes=cast(dict[str, Any], prompt_inputs["scenes"]),
            props=cast(dict[str, Any], prompt_inputs["props"]),
            default_duration=default_duration,
            supported_durations=supported_durations,
            episode=episode,
            source_kind=cast(str, prompt_inputs["source_kind"]),
            episode_outline=cast(dict[str, Any] | None, prompt_inputs["episode_outline"]),
            next_episode_outline=cast(dict[str, Any] | None, prompt_inputs["next_episode_outline"]),
            target_language=cast(str, prompt_inputs["target_language"]),
            source_language=cast(str | None, prompt_inputs["source_language"]),
            speech_rate_override=cast(float | None, prompt_inputs["speech_rate_override"]),
            episode_target_duration=cast(int | None, prompt_inputs["episode_target_duration"]),
            instructions=instructions,
        )

        if request.dry_run:
            return TextGenerationResult(
                f"DRY RUN — this is the prompt that would be sent to the text model:\n\n{prompt}\n\nPrompt length: {len(prompt)} characters"
            )

        script_plan_path = episode_drafts_dir(project_path, episode) / SCRIPT_PLAN_FILENAMES["drama"]
        formal_baseline = await asyncio.to_thread(script_review.content_fingerprint, script_plan_path)
        schema = build_drama_script_plan_model(supported_durations)
        generator = await TextGenerator.create(
            TextTaskType.SCRIPT, project_name=project_name, purpose=CallPurpose.SCRIPT_GENERATION
        )
        result = await generator.generate(
            BackendTextGenerationRequest(
                prompt=prompt,
                response_schema=schema,
            ),
            project_name=project_name,
        )
        content = await asyncio.to_thread(_parse_normalized_content, result.text, schema)
        raw_scenes = content["scenes"]
        content = with_new_assets(content, content[NEW_ASSETS_FIELD])

        validation, report = await _commit_generated_plan(
            projects,
            project_name,
            project_path,
            episode,
            "drama",
            content,
            project,
            config_resolver,
            formal_baseline,
            script_plan_basis,
            before_register=before_register,
        )
        return TextGenerationResult(
            drama_script_plan_result_text(script_plan_path.relative_to(project_path), raw_scenes) + report,
            blocking_issues=violation_entries(validation.blocking_issues),
        )
    except (
        TextGenerationError,
        TextWaitTimeout,
        TextOutputTruncatedError,
        ModelNotInCatalogError,
        NoAvailableProviderError,
        UnsupportedReasoningEffortError,
    ):
        raise
    except VideoRequestFactsError as exc:
        raise VideoRequestFactsUnavailableError(exc.failure) from exc
    except Exception as exc:
        preserved = f". {_PRESERVED_PLAN}" if formal_baseline is not None else ""
        raise UnexpectedTextGenerationError(f"generate_script_plan failed: {exc}{preserved}") from exc


async def fetch_reference_split_caps(
    project: dict[str, Any],
    *,
    config_resolver: ConfigResolver | None = None,
) -> ReferenceSplitCaps:
    """Resolve the video capabilities needed for rv splitting (see ``ReferenceSplitCaps``), reading the video request
    facts of both the r2v and i2v buckets.

    A unit is the unit of one generation call, and the duration set at split time is the value actually sent to the
    provider, so the options are the set **after narrowing by the duration linkage constraint** (buckets whose
    duration is fixed by the endpoint borrow the planning options): without narrowing (Hailuo 1080p only accepts 6
    seconds), script_plan would split out units exceeding the limit by the full set, and prompt_authoring's enum
    schema would then judge them invalid.

    Narrowing is done as two per-unit sets: the "reference image↔duration" constraint only applies to requests that
    really carry reference images, and narrowing the whole episode as if all had images would also remove short
    options units without references could request. The schema enum and prompt candidates take the union of the two
    -- a duration in either set may be valid, and which applies is decided by the reference images mentioned in the
    unit body and usable at that moment, judged per unit after the body is parsed (see
    ``collect_reference_flat_violations``). ``max_duration`` is accordingly the maximum of the union.

    If the r2v bucket (this route's main bucket) cannot be resolved, :class:`VideoRequestFactsError` is raised with
    no fallback to any option; if the i2v bucket cannot be resolved, the no-image options are empty and the failure
    is carried as is in ``text_problem``, and units landing on i2v each report a violation. A ``default_duration``
    not in the union (user config drift) is treated as None, so the prompt does not contradict itself.
    """
    request_facts = reference_request_facts_lookup(project, config_resolver)
    with_ref_facts = require_video_request_facts(await request_facts("r2v"))
    without_ref_facts = await request_facts("i2v")
    with_refs = planning_durations(with_ref_facts)
    without_refs = planning_durations(without_ref_facts) if isinstance(without_ref_facts, VideoRequestFacts) else []
    unit_durations = sorted(set(with_refs) | set(without_refs))
    default = _project_default_duration(project)
    return ReferenceSplitCaps(
        default_duration=default if default in unit_durations else None,
        durations=unit_durations,
        reference_durations=sorted(set(with_refs)),
        text_durations=sorted(set(without_refs)),
        text_problem=without_ref_facts if isinstance(without_ref_facts, VideoRequestFactsFailure) else None,
        max_duration=max(unit_durations),
        max_refs=with_ref_facts.max_reference_images,
        voice=VoiceRenderSettings.from_request_facts(with_ref_facts),
        text_voice=(
            VoiceRenderSettings.from_request_facts(without_ref_facts)
            if isinstance(without_ref_facts, VideoRequestFacts)
            else None
        ),
    )


def build_reference_units_from_flat(
    flat_units: list[dict[str, Any]],
    *,
    unit_ids: Sequence[str],
) -> list[dict[str, Any]]:
    """Attach service-issued IDs to validated model output before persistence."""
    return [
        {
            "unit_id": unit_id,
            "text": unit["text"],
            "duration_seconds": unit["duration_seconds"],
            "source_text": unit["source_text"],
        }
        for unit, unit_id in zip(flat_units, unit_ids, strict=True)
    ]


def render_soft_violation_lines(soft_violations: list[SoftViolation]) -> list[str]:
    """Render soft violations into text lines returned to the Agent.

    Voice degradation is deduplicated across units, keeping first-appearance order: the same character without
    reference audio reported once per unit is just noise. No-scene-referenced is not deduplicated and carries the
    unit location: each unit without a scene reference must be named individually; merged into one line the Agent
    could not locate which ones to change.
    """
    seen: set[tuple[str, str]] = set()
    lines: list[str] = []
    for soft in soft_violations:
        rendered = translate(soft.code, **soft.params)
        if soft.code == WARN_UNIT_WITHOUT_SCENE:
            lines.append(f"unit {soft.item_id}: {rendered}")
            continue
        if (soft.code, rendered) in seen:
            continue
        seen.add((soft.code, rendered))
        lines.append(rendered)
    return lines


def soft_violation_entries(soft_violations: list[SoftViolation]) -> list[dict[str, Any]]:
    """Soft violation → structured entry sent to the Web; ``message`` is written by the presentation boundary from
    ``code`` + ``params`` in the request language.
    """
    return [
        {"code": soft.code, "params": soft.params, "item_index": soft.item_index, "item_id": soft.item_id}
        for soft in soft_violations
    ]


SOFT_VIOLATION_NOTE_COMMITTED = "the output has been saved"


def render_soft_violation_section(soft_violations: list[str], *, note: str) -> str:
    if not soft_violations:
        return ""
    return f"\n⚠️ Degradation notes (non-blocking, {note}):\n" + "\n".join(f"- {line}" for line in soft_violations)


def drama_script_plan_result_text(script_plan_path: Path, scenes: list[dict]) -> str:
    return f"✅ Normalized script generated (structured content) and saved: {script_plan_path}\n📊 Stats: {len(scenes)} shots"


def narration_script_plan_result_text(script_plan_path: Path, segments: list[dict]) -> str:
    total_chars = sum(len(str(segment.get("novel_text") or "")) for segment in segments)
    total_seconds = sum(int(segment.get("duration_seconds") or 0) for segment in segments)
    break_count = sum(1 for segment in segments if segment.get("segment_break"))
    return (
        f"✅ Narration shots split (structured script_plan) and saved: {script_plan_path}\n"
        f"📊 Stats: {len(segments)} shots / {total_chars} characters, "
        f"estimated total duration {total_seconds} s; {break_count} segment_break markers"
    )


def reference_result_text(script_plan_path: Path, units: list[dict], soft_violations: list[str]) -> str:
    total_seconds = sum(int(u.get("duration_seconds") or 0) for u in units)
    max_unit_refs = max(len(extract_mentions(str(u.get("text") or ""))) for u in units)
    text = (
        f"✅ Video units split (structured script_plan) and saved: {script_plan_path}\n"
        f"📊 Stats: {len(units)} units, total duration {total_seconds} s; "
        f"at most {max_unit_refs} `@` mentions in a single unit"
    )
    return text + render_soft_violation_section(soft_violations, note=SOFT_VIOLATION_NOTE_COMMITTED)


def narration_script_plan_path(project_path: Path, episode: int) -> Path:
    """Path of the episode's final narration script_plan (``drafts/episode_N/script_plan_segments.json``)."""
    return episode_drafts_dir(project_path, episode) / SCRIPT_PLAN_FILENAMES["narration"]


async def generate_reference_script_plan(
    request: TextGenerationRequest,
    *,
    project_name: str,
    projects: ProjectManager,
    config_resolver: ConfigResolver,
    before_commit: Callable[[], None] | None = None,
    before_register: Callable[[], None] | None = None,
) -> TextGenerationResult:
    episode = request.episode
    instructions = _instructions(request.instructions)
    project_path, project = await asyncio.to_thread(_load_project_context, projects, project_name)

    formal_baseline: str | None = None
    try:
        novel_text, prompt_inputs, script_plan_basis = await asyncio.to_thread(
            load_script_plan_source_with_basis,
            project_path,
            request.source,
            project,
            episode,
            "reference_video",
        )
    except ValueError as exc:
        raise TextGenerationError(f"❌ {exc}") from exc

    try:
        characters = cast(dict[str, Any], prompt_inputs["characters"])
        scenes = cast(dict[str, Any], prompt_inputs["scenes"])
        props = cast(dict[str, Any], prompt_inputs["props"])
        split_caps = await fetch_reference_split_caps(project, config_resolver=config_resolver)
        prompt = build_reference_units_split_prompt(
            novel_text=novel_text,
            project_overview=cast(dict[str, Any], prompt_inputs["project_overview"]),
            characters=characters,
            scenes=scenes,
            props=props,
            supported_durations=split_caps.durations,
            reference_supported_durations=split_caps.reference_durations,
            text_supported_durations=split_caps.text_durations,
            max_duration=split_caps.max_duration,
            max_reference_images=split_caps.max_refs,
            reference_max_speakers=split_caps.voice.planning_speaker_limit,
            text_max_speakers=split_caps.text_voice.planning_speaker_limit
            if split_caps.text_voice is not None
            else None,
            default_duration=split_caps.default_duration,
            episode=episode,
            source_kind=cast(str | None, prompt_inputs["source_kind"]) or DEFAULT_SOURCE_KIND,
            target_language=cast(str, prompt_inputs["target_language"]),
            source_language=cast(str | None, prompt_inputs["source_language"]),
            speech_rate_override=cast(float | None, prompt_inputs["speech_rate_override"]),
            episode_target_duration=cast(int | None, prompt_inputs["episode_target_duration"]),
            episode_outline=cast(dict[str, Any] | None, prompt_inputs["episode_outline"]),
            next_episode_outline=cast(dict[str, Any] | None, prompt_inputs["next_episode_outline"]),
            instructions=instructions,
        )

        if request.dry_run:
            return TextGenerationResult(
                f"DRY RUN — this is the prompt that would be sent to the text model:\n\n{prompt}\n\nPrompt length: {len(prompt)} characters"
            )

        formal_script_plan_path = script_review.official_reference_script_plan_path(project_path, episode)
        formal_baseline = await asyncio.to_thread(script_review.content_fingerprint, formal_script_plan_path)
        schema = build_reference_units_script_plan_model(split_caps.durations)
        generator = await TextGenerator.create(
            TextTaskType.SCRIPT, project_name=project_name, purpose=CallPurpose.SCRIPT_GENERATION
        )
        result = await generator.generate(
            BackendTextGenerationRequest(
                prompt=prompt,
                response_schema=schema,
            ),
            project_name=project_name,
        )
        flat = await asyncio.to_thread(
            _parse_script_plan_json, result.text, schema, label="script_plan split content", top_shape="{units}"
        )
        flat_units = flat["units"]
        new_assets = dedupe_new_assets(flat[NEW_ASSETS_FIELD])

        raw_units = build_reference_units_from_flat(flat_units, unit_ids=[""] * len(flat_units))
        content = with_new_assets({"units": raw_units}, new_assets)
        validation, report = await _commit_generated_plan(
            projects,
            project_name,
            project_path,
            episode,
            "reference_video",
            content,
            project,
            config_resolver,
            formal_baseline,
            script_plan_basis,
            before_commit,
            before_register=before_register,
        )
        soft_violations = render_soft_violation_lines(validation.soft_violations)
        return TextGenerationResult(
            reference_result_text(
                script_review.official_reference_script_plan_path(project_path, episode).relative_to(project_path),
                raw_units,
                soft_violations,
            )
            + report,
            blocking_issues=violation_entries(validation.blocking_issues),
        )
    except (
        TextGenerationError,
        TextWaitTimeout,
        TextOutputTruncatedError,
        ModelNotInCatalogError,
        NoAvailableProviderError,
        UnsupportedReasoningEffortError,
    ):
        raise
    except VideoRequestFactsError as exc:
        raise VideoRequestFactsUnavailableError(exc.failure) from exc
    except Exception as exc:
        preserved = f". {_PRESERVED_PLAN}" if formal_baseline is not None else ""
        raise UnexpectedTextGenerationError(f"generate_script_plan failed: {exc}{preserved}") from exc


async def generate_narration_script_plan(
    request: TextGenerationRequest,
    *,
    project_name: str,
    projects: ProjectManager,
    config_resolver: ConfigResolver,
    before_register: Callable[[], None] | None = None,
) -> TextGenerationResult:
    episode = request.episode
    instructions = _instructions(request.instructions)
    project_path, project = await asyncio.to_thread(_load_project_context, projects, project_name)

    formal_baseline: str | None = None
    try:
        novel_text, prompt_inputs, script_plan_basis = await asyncio.to_thread(
            load_script_plan_source_with_basis,
            project_path,
            request.source,
            project,
            episode,
            "narration",
        )
    except ValueError as exc:
        raise TextGenerationError(f"❌ {exc}") from exc

    try:
        characters = cast(dict[str, Any], prompt_inputs["characters"])
        scenes = cast(dict[str, Any], prompt_inputs["scenes"])
        props = cast(dict[str, Any], prompt_inputs["props"])
        default_duration, supported_durations = await fetch_storyboard_durations(
            project, config_resolver=config_resolver
        )
        prompt = build_narration_split_prompt(
            novel_text=novel_text,
            project_overview=cast(dict[str, Any], prompt_inputs["project_overview"]),
            characters=characters,
            scenes=scenes,
            props=props,
            default_duration=default_duration,
            supported_durations=supported_durations,
            episode=episode,
            target_language=cast(str, prompt_inputs["target_language"]),
            episode_target_duration=cast(int | None, prompt_inputs["episode_target_duration"]),
            instructions=instructions,
        )

        if request.dry_run:
            return TextGenerationResult(
                f"DRY RUN — this is the prompt that would be sent to the text model:\n\n{prompt}\n\nPrompt length: {len(prompt)} characters"
            )

        script_plan_path = narration_script_plan_path(project_path, episode)
        formal_baseline = await asyncio.to_thread(script_review.content_fingerprint, script_plan_path)
        schema = build_narration_script_plan_model(supported_durations)
        generator = await TextGenerator.create(
            TextTaskType.SCRIPT, project_name=project_name, purpose=CallPurpose.SCRIPT_GENERATION
        )
        result = await generator.generate(
            BackendTextGenerationRequest(
                prompt=prompt,
                response_schema=schema,
            ),
            project_name=project_name,
        )
        content = await asyncio.to_thread(
            _parse_script_plan_json,
            result.text,
            schema,
            label="script_plan split content",
            top_shape="{segments}",
        )
        raw_segments = content["segments"]
        content = with_new_assets(content, content[NEW_ASSETS_FIELD])

        validation, report = await _commit_generated_plan(
            projects,
            project_name,
            project_path,
            episode,
            "narration",
            content,
            project,
            config_resolver,
            formal_baseline,
            script_plan_basis,
            before_register=before_register,
        )
        return TextGenerationResult(
            narration_script_plan_result_text(script_plan_path.relative_to(project_path), raw_segments) + report,
            blocking_issues=violation_entries(validation.blocking_issues),
        )
    except (
        TextGenerationError,
        TextWaitTimeout,
        TextOutputTruncatedError,
        ModelNotInCatalogError,
        NoAvailableProviderError,
        UnsupportedReasoningEffortError,
    ):
        raise
    except VideoRequestFactsError as exc:
        raise VideoRequestFactsUnavailableError(exc.failure) from exc
    except Exception as exc:
        preserved = f". {_PRESERVED_PLAN}" if formal_baseline is not None else ""
        raise UnexpectedTextGenerationError(f"generate_script_plan failed: {exc}{preserved}") from exc
