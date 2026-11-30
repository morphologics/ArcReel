"""
script_generator.py - script generator

Reads the structured intermediate files of the script plan and calls the text generation Backend to produce the
final JSON script
"""

import asyncio
import copy
import functools
import hashlib
import json
import logging
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Optional, cast

from pydantic import BaseModel, TypeAdapter, ValidationError

from lib.artifacts.artifact_activation import (
    ArtifactInputClaim,
    active_artifact_currency_resolver,
    assert_current_artifact_input_claims_usable,
    resolve_usable_artifact_input_claim,
)
from lib.artifacts.artifact_manifest import ArtifactBasisDescriptor, ArtifactKey
from lib.artifacts.artifact_provenance import (
    DEFAULT_SOURCE_LANGUAGE,
    build_ad_episode_script_basis,
    project_ad_episode_script_inputs,
)
from lib.backends.providers import CallPurpose
from lib.backends.text_backends.base import TextGenerationRequest, TextTaskType
from lib.backends.text_generator import TextGenerator
from lib.config.resolver import ConfigResolver, VideoGenerationType, video_bucket_for_generation_mode
from lib.db import async_session_factory
from lib.episode.episode_ids import episode_title
from lib.episode.episode_paths import (
    REFERENCE_VIDEO_SCRIPT_PLAN_FILENAME,
    REFERENCE_VIDEO_SCRIPT_PLAN_LEGACY_FILENAME,
    SCRIPT_PLAN_FILENAMES,
    SCRIPT_PLAN_LEGACY_FILENAMES,
    episode_drafts_dir,
)
from lib.generation.video_request_facts import (
    VideoRequestFacts,
    VideoRequestFactsError,
    VideoRequestFactsFailure,
    VideoRoute,
    plan_capability_inputs,
    planning_durations,
    reference_migration_durations,
    require_video_request_facts,
)
from lib.i18n import _ as translate
from lib.infra.async_thread import run_noninterruptible_async, run_noninterruptible_sync, run_sync_transaction
from lib.infra.content_digest import sha256_file
from lib.infra.text_utils import strip_json_code_fences
from lib.project.asset_types import asset_name_comparison_key
from lib.project.project_manager import ProjectManager, ScriptWriteConflict
from lib.prompts.prompt_builders_ad import (
    build_ad_prompt,
    build_ad_reference_prompt,
    build_ad_reference_prompt_authoring_prompt,
    build_ad_shot_prompt_authoring_prompt,
)
from lib.prompts.prompt_builders_reference import build_reference_video_prompt
from lib.prompts.prompt_builders_script import (
    build_drama_prompt,
    build_narration_prompt,
    render_drama_content_for_prompt_authoring,
)
from lib.script.item_excerpt import find_item
from lib.script.item_ids import item_id_number
from lib.script.plan_new_assets import (
    NEW_ASSETS_FIELD,
    NewAssetResolution,
    NewAssetsError,
    UnregisteredReferencesError,
    planning_project,
    resolve_new_assets,
    unregistered_references,
)
from lib.script.prompt_authoring_scope import (
    PromptAuthoringSelection,
    PromptOverwrite,
    PromptOverwriteRequired,
    select_prompt_authoring,
)
from lib.script.reference_video.draft_validation import (
    DraftViolation,
    DraftViolations,
    assert_dialogue_preserved,
    dialogue_speakers,
    dialogue_spoken_seconds,
    validate_dialogue_load,
    validate_unit_text,
    violation_items,
)
from lib.script.reference_video.duration_slots import resolve_duration_slot
from lib.script.reference_video.request_projection import ReferenceUnitHydration
from lib.script.reference_video.unit_capabilities import hydrate_reference_units
from lib.script.reference_video.voice_settings import VoiceRenderSettings
from lib.script.script_document import (
    build_materialized_script,
    episode_ledger_entry,
    finish_script_document,
    ledger_outline,
    prepare_script_entries,
)
from lib.script.script_models import (
    AD_TARGET_DURATION_DRIFT_THRESHOLD,
    AdEpisodeScript,
    AdReferenceFlatScript,
    AdVisualScript,
    AuthoredReferenceUnit,
    DramaEpisodeScript,
    DramaSceneContent,
    DramaVisualScript,
    NarrationEpisodeScript,
    NarrationScriptPlanDraft,
    NarrationVisualEpisodeScript,
    ReferenceAuthoringResponse,
    ReferencePromptAuthoringFlatScript,
    ReferenceScriptPlanDraft,
    ReferenceVideoScript,
    build_episode_script_model,
    script_duration_total,
    with_new_assets_field,
)
from lib.script.script_plan_entries import ScriptPlanKind, entry_id_field, plan_variant
from lib.script.script_review import (
    FormalScriptOverwrite,
    ScriptPlanWriteConflict,
    content_fingerprint,
    content_fingerprint_of_data,
    fingerprint_of_revision,
    formal_script_filename,
    formal_script_overwrite,
    formal_script_plan_lock,
    migrate_script_plan_draft_in_place,
    script_plan_path,
)
from lib.script.script_skeleton import resolve_declared_kind, resolve_kind_items, rewrite_episode_prefix
from lib.script.script_structure_validator import validate_script_structure
from lib.speech.speech_composition import require_script_unit_admitted
from lib.speech.speech_rate import project_speech_rate_override
from lib.video_runtime.resolution import read_video_request_facts

logger = logging.getLogger(__name__)

# Normalization of drama script_plan durations: the same as DramaSceneContent.duration_seconds (non-strict int), so the
# validation side and the persistence side don't disagree on values like "4" / 4.0. The default also comes from the field declaration, no separate literal.
_DURATION_ADAPTER = TypeAdapter(int)
_DRAMA_DEFAULT_DURATION = DramaSceneContent.model_fields["duration_seconds"].default

#: Dry-run answer when there are no entries to author this time: a real run would not call the text model, so there is no prompt to preview.
_NO_ENTRY_TO_AUTHOR_NOTE = (
    "No entries to write this time: the text model is not called. To overwrite existing visual layers, name the entries with entry_ids and pass rewrite=true."
)

#: What ad reference-to-video unit text lets through: these speaker-attribution problems are carried by the needs_replan flag and don't block persistence.
_AD_UNIT_REPLAN_CODES = frozenset({"mixed_speech", "empty_speaker", "parse_failed"})

# LLM visual layer responses for prompt authoring: skeleton kind -> validation model. Reference-to-video units use a separate structure-preserving text rewrite.
_VISUAL_RESPONSE_SCHEMA: dict[str, type[BaseModel]] = {
    "segments": NarrationVisualEpisodeScript,
    "scenes": DramaVisualScript,
    "shots": AdVisualScript,
}

# Quality probe thresholds: only catch extremely short samples; normal complete descriptions should be far above these.
_QUALITY_PROBE_SCENE_MIN_LEN = 40
_QUALITY_PROBE_ACTION_MIN_LEN = 25
_QUALITY_PROBE_UNIT_TEXT_MIN_LEN = 15

# Skeleton kind -> response validation model. Model classes are upper-layer dependencies and stay out of the narrow SKELETONS table, so the mapping lives here.
# Keys correspond one to one with SKELETONS; adding a fifth skeleton makes the exhaustiveness assertion fail for each.
_KIND_PARSE_SCHEMA: dict[str, type[BaseModel]] = {
    "segments": NarrationEpisodeScript,
    "scenes": DramaEpisodeScript,
    "shots": AdEpisodeScript,
    "video_units": ReferenceVideoScript,
}


class PromptAuthoringTargetError(ValueError):
    """Invalid prompt authoring target: the episode has no final script yet, or an entry named by ``entry_ids`` is not in the final script."""


class ReferenceAuthoringFailed(ValueError):
    def __init__(self, failed_units: list[dict[str, str]]) -> None:
        self.failed_units = failed_units
        super().__init__(
            "; ".join(
                f"{unit['unit_id']}: {unit['message']} {unit.get('abort_reason', '')}".rstrip() for unit in failed_units
            )
        )


class PromptAuthoringUnitRejected(ValueError):
    """Before prompt authoring calls the text model, the current value of a pending authoring unit in the final script failed the pre-check.

    This is an input problem: authoring keeps the unit's dialogue lines verbatim, so retrying the same input will surely
    fail again; the way out is to edit the unit on the timeline. ``code`` and ``params`` are the problem code and params
    of the task failure, localized by the UI per problem code; ``params["position"]`` is the unit's position among the
    episode's video units (from 1), and the UI refers to the unit by position. The message is for the Agent and locates
    by unit ID.
    """

    def __init__(self, message: str, *, code: str, params: dict[str, Any]) -> None:
        super().__init__(message)
        self.code = code
        self.params = params


class UnitDurationOffTier(ValueError):
    """The current duration of a pending authoring unit is not among the effective duration options of its reference bucket (usually because a model, resolution or reference image state change narrowed the options).

    ``unit_id`` / ``duration_seconds`` / ``tiers`` let callers turn it into a user-facing hint their own way; the message
    is for the Agent. ``position`` is the unit's UI position in the content being checked (from 1); None when checking the
    final script, and callers locate it in the final script themselves.
    """

    def __init__(
        self, message: str, *, unit_id: str, duration_seconds: int, tiers: list[int], position: int | None = None
    ) -> None:
        super().__init__(message)
        self.unit_id = unit_id
        self.duration_seconds = duration_seconds
        self.tiers = tiers
        self.position = position


class AdScriptRejected(ValueError):
    """广告/短片整份生成的产出违约：不写正式脚本、不登记资产。

    ``problems`` 逐条说明违约，供任务失败原因展示；用户可以补充附加指令后重新生成。
    """

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = tuple(problems)
        super().__init__("; ".join(self.problems))


class AdScriptOverwriteRequired(ValueError):
    """A full redo would replace the existing final script and the caller has not acknowledged the overwrite; carries the loss list."""

    def __init__(self, overwrite: FormalScriptOverwrite) -> None:
        self.overwrite = overwrite
        super().__init__("a full redo would replace the existing final script; the user must confirm the overwrite")


@dataclass(frozen=True, slots=True)
class PromptAuthoringTargets:
    """Target of one prompt authoring run: the final script snapshot plus the entries whose visual layer is filled this time (in script order)."""

    kind: str
    id_field: str
    script: dict[str, Any]
    entries: tuple[dict[str, Any], ...]
    selection: PromptAuthoringSelection

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(str(entry[self.id_field]) for entry in self.entries)

    def fields_of(self, entry_id: str) -> tuple[str, ...]:
        """The visual layer fields of this entry written back this time."""
        return next(entry.fields for entry in self.selection.entries if entry.entry_id == entry_id)

    @property
    def items(self) -> list[Any]:
        """All entries of this skeleton in the final script, for prompt rendering context."""
        return cast(list[Any], self.script[self.kind])


@dataclass(frozen=True, slots=True)
class ScriptPlanMaterializationReceipt:
    """Receipt of content review converting the whole script plan into the final script."""

    episode: int
    script_filename: str
    entry_ids: tuple[str, ...]
    removed: tuple[str, ...]


class ScriptPlanNotFoundError(FileNotFoundError):
    """The episode's script plan file is missing (including when only the pre-structured old split table remains): the plan loaders of all three routes raise this type.

    Still a subclass of ``FileNotFoundError``, so callers treating it as a missing file are unaffected; callers that need
    to tell "missing plan" from "missing project / other file" catch this type.
    """


@dataclass(frozen=True)
class PlanningVideoFacts:
    """Video request facts read by script planning: read-side evaluation results for each task-type bucket of this route.

    The storyboard route has only the one bucket the project's generation mode falls into; the reference-to-video route
    evaluates the r2v (with available reference images) and i2v (no images) buckets, and units, once bucketed by available
    reference images, each read their own bucket. Failure objects are kept as is and only raised as
    :class:`VideoRequestFactsError` at checkpoints that need successful facts, with problem codes in the same family as
    preflight and execution.
    """

    by_bucket: Mapping[VideoGenerationType, VideoRequestFacts | VideoRequestFactsFailure]

    def result(self, generation_type: VideoGenerationType) -> VideoRequestFacts | VideoRequestFactsFailure:
        return self.by_bucket[generation_type]

    def require(self, generation_type: VideoGenerationType) -> VideoRequestFacts:
        """Successful facts of this bucket; raises :class:`VideoRequestFactsError` when it can't be resolved."""
        return require_video_request_facts(self.result(generation_type))

    def planning_durations(self, generation_type: VideoGenerationType) -> list[int]:
        """Duration options selectable for planning in this bucket (borrowing planning options when endpoint-fixed); raises when it can't be resolved."""
        return planning_durations(self.require(generation_type))


def _require_overwrite_acknowledged(
    targets: PromptAuthoringTargets, baseline: str | None, overwrite_revision: str | None
) -> None:
    """When an explicit rewrite would replace existing visual layer content, the overwrite token must match the final script fingerprint from when the target was read."""
    overwritten = targets.selection.overwritten
    if overwritten and (overwrite_revision is None or fingerprint_of_revision(overwrite_revision) != baseline):
        raise PromptOverwriteRequired(PromptOverwrite(fingerprint=baseline, entries=overwritten))


class ScriptGenerator:
    """
    Script generator

    Prompt authoring fills pending authoring entries of the final script; content review mechanically converts the
    script plan into the final script; ad generates the whole script when there is no final script yet
    """

    # Class attribute default, so instances built bypassing __init__ also read None; resolution falls back to the production ConfigResolver as needed.
    config_resolver: ConfigResolver | None = None

    def __init__(
        self,
        project_path: str | Path,
        generator: Optional["TextGenerator"] = None,
        *,
        config_resolver: ConfigResolver | None = None,
    ):
        """
        Initialize the generator

        Args:
            project_path: project dir path, e.g. projects/test0205
            generator: TextGenerator instance (optional). If None, only build_prompt() dry-run is supported.
            config_resolver: capability resolver; when omitted, a ConfigResolver connected to the production database is
                built at resolution time.


        Args:
        """
        self.project_path = Path(project_path)
        self.generator = generator
        self.config_resolver = config_resolver
        self._script_plan_fingerprint: str | None = None
        #: Top-level ``new_assets`` of the script plan read by the loader; used at materialization to rewrite references and register.
        self._script_plan_new_assets: object = None
        self._artifact_basis: ArtifactBasisDescriptor | None = None
        self._script_plan_input_claim: ArtifactInputClaim | None = None

        self.project_json = self._load_project_json()
        self.content_mode = self.project_json.get("content_mode", "narration")

    @property
    def generation_mode(self) -> str | None:
        """Project generation mode (top-level project.json field): fixed at creation, immutable afterwards, independent of episode number."""
        return self.project_json.get("generation_mode")

    def _episode_entry(self, episode: int) -> dict:
        """Get the project.json episodes entry by episode number; missing returns an empty dict."""
        return episode_ledger_entry(self.project_json, episode)

    @staticmethod
    def _entry_outline(entry: dict) -> dict:
        """Normalize the ledger entry's outline field to a dict (missing/malformed returns an empty dict)."""
        return ledger_outline(entry)

    @classmethod
    async def create(
        cls,
        project_path: str | Path,
        *,
        config_resolver: ConfigResolver | None = None,
    ) -> "ScriptGenerator":
        """Async factory method; loads provider config from the DB automatically to create a TextGenerator."""
        project_name = Path(project_path).name
        generator = await TextGenerator.create(TextTaskType.SCRIPT, project_name, purpose=CallPurpose.SCRIPT_GENERATION)
        # Episode and storyboard prompts are written from the project's style: a style picture still waiting for its
        # text analysis gets it now (a text provider is configured by this stage; without a vision-capable model the
        # step fails with that reason). Generation itself does not check (lib/project/style_analysis.py).
        from lib.project.style_analysis import ensure_style_description

        await ensure_style_description(project_name)
        return await asyncio.to_thread(
            cls,
            project_path,
            generator,
            config_resolver=config_resolver,
        )

    def _formal_script_baseline(self, episode: int, output_filename: str | None) -> tuple[str, str | None]:
        """File name and write-baseline fingerprint of the episode's final script (fingerprint None when the file doesn't exist)."""
        filename = output_filename or formal_script_filename(self.project_path, self.project_json, episode)
        return filename, content_fingerprint(self.project_path / "scripts" / filename)

    def _save_script(self, script_data: dict[str, Any], filename: str, **kwargs: Any) -> Path:
        """Save the script via the unified write entry; ProjectManager creates dirs on construction, so must be called in a thread."""
        pm = ProjectManager.for_project_dir(self.project_path)
        return pm.save_script(self.project_path.name, script_data, filename, **kwargs)

    def _load_prompt_authoring_targets(
        self,
        episode: int,
        filename: str,
        entry_ids: Iterable[str] | None,
        *,
        rewrite: bool = False,
    ) -> PromptAuthoringTargets | None:
        """Read the final script and determine the entries to author this time; return None when the final script doesn't exist.

        When ``entry_ids`` is empty the scope is all entries with the pending authoring flag; when non-empty it is these
        entries, and any id not in the final script raises ``PromptAuthoringTargetError``. Entries in scope are selected for
        gap filling or explicit rewrite (see ``select_prompt_authoring``). Does not read the script plan.
        """
        resolver = active_artifact_currency_resolver(self.project_path, self.project_json)
        if (
            resolver.resolve_usable_entry(ArtifactKey.episode_script(episode), artifact_path=f"scripts/{filename}")
            is None
        ):
            return None
        pm = ProjectManager.for_project_dir(self.project_path)
        try:
            script = pm.load_script_readonly(self.project_path.name, filename)
        except FileNotFoundError:
            return None
        kind = resolve_declared_kind(self.content_mode, self.generation_mode)
        raw_items, id_field, _kind = resolve_kind_items(script, kind=kind)
        if not isinstance(raw_items, list):
            raise ValueError(
                f"episode (id={episode}): {kind} in the final script is not an entry array; cannot author prompts"
            )
        items = [item for item in cast(list[Any], raw_items) if isinstance(item, dict) and id_field in item]
        requested = tuple(dict.fromkeys(entry_ids or ()))
        known = {str(item[id_field]) for item in items}
        unknown = [entry_id for entry_id in requested if entry_id not in known]
        if unknown:
            raise PromptAuthoringTargetError(f"entry_ids not in the final script of episode (id={episode}): {unknown}")
        selection = select_prompt_authoring(items, kind=kind, id_field=id_field, entry_ids=requested, rewrite=rewrite)
        selected = {entry.entry_id for entry in selection.entries}
        entries = tuple(item for item in items if str(item[id_field]) in selected)
        return PromptAuthoringTargets(kind=kind, id_field=id_field, script=script, entries=entries, selection=selection)

    async def generate(
        self,
        episode: int,
        output_filename: str | None = None,
        *,
        instructions: str | None = None,
        entry_ids: Iterable[str] | None = None,
        rewrite: bool = False,
        overwrite_revision: str | None = None,
        rewritten_entry_ids: list[str] | None = None,
        skipped_entry_ids: list[str] | None = None,
        failed_units: list[dict[str, str]] | None = None,
        regenerate: bool = False,
        registered_assets: list[dict[str, str]] | None = None,
    ) -> Path:
        """
        Fill the visual layer of the final script (prompt authoring); generate the whole script when an ad project has no final script yet or a full redo is explicit.

        Input is the final script's own content fields; the script plan is not read. Entries authored this time only get their
        visual layer overwritten (reference-to-video units get their text rewritten) and the pending authoring flag cleared;
        content fields and user fields are kept as is; all other entries stay byte-identical. With no entries to author, the
        text model is not called and nothing is written.

        Args:
            episode: episode number
            output_filename: output file name, default episode_{episode}.json. Scripts are always written via the unified
                write entry into the project scripts/ dir, so this only decides the file name and accepts no directory.
            instructions: raw text of user-entered instructions; when non-empty, appended at the end of the prompt as a
                content_mode / generation modes.
            entry_ids: scope of this authoring; empty means all pending authoring entries. Any id not in the final script
                is an error, nothing is written. Naming only sets the scope: in gap-filling mode entries whose visual layer
                is complete are skipped as usual.
            rewrite: explicitly rewrite the whole visual layer of entries in scope; when False, fill gaps, writing only
                missing visual layer fields.
            overwrite_revision: final script fingerprint the caller acknowledged for overwrite (``revision`` from the loss
                list). When an explicit rewrite would replace existing visual layer content and this is missing or doesn't
                match the current final script, raises ``PromptOverwriteRequired`` without calling the model.
            rewritten_entry_ids: optional collector; when not None, filled in place with the entry ids authored this time
                (script order), for callers to list in the receipt. Stays empty for ad whole-script generation.
            skipped_entry_ids: optional collector; when not None, filled in place with ids of entries in scope not authored
                because their visual layer was complete.
            regenerate: ad only: full redo, replacing the existing final script. When a final script exists,
                ``overwrite_revision`` must equal the ``revision`` of its loss list, otherwise raises
                ``AdScriptOverwriteRequired`` without calling the model.
            registered_assets: optional collector; for ad whole-script generation, filled in place with the new assets and
                base look/derivative).

        Returns:
            path of the final script JSON file



        Args:

        Returns:
        """
        if self.generator is None:
            raise RuntimeError("TextGenerator is not initialized; use the ScriptGenerator.create() factory method")

        # Honor the docstring contract "only decides the file name, accepts no directory": the write choke point _safe_subpath
        # blocks absolute paths and path traversal, but not subdirectories (the realpath of `subdir/x.json` is still inside
        # scripts/, which would write the script to scripts/subdir/x.json, breaking the flat layout). Fail fast at the public API
        # entry, honoring the contract and avoiding running the whole generation flow before hitting the error.
        # Explicitly reject `\\`: POSIX Path doesn't treat it as a separator but Windows does; defensive for cross-platform.
        # The empty string "" is also explicitly rejected: Path("").name == "" equals output_filename and passes the first two
        # checks, and an empty filename flowing to save_script would only crash at write time; failing fast at the entry keeps timing consistent.
        if output_filename is not None and (
            not output_filename or Path(output_filename).name != output_filename or "\\" in output_filename
        ):
            raise ValueError(
                "output_filename accepts a bare file name only; directories and path separators are not allowed: "
                f"{output_filename!r}"
            )

        self._script_plan_fingerprint = None
        self._artifact_basis = None
        self._script_plan_input_claim = None
        gen_mode = self.generation_mode
        # Baseline before reading the final script: the authoring snapshot and expected_fingerprint come from before the same
        # moment, so a concurrent save landing in between is rejected as a conflict at write time instead of being overwritten by this write-back.
        filename, formal_baseline = await asyncio.to_thread(self._formal_script_baseline, episode, output_filename)
        if regenerate:
            if self.content_mode != "ad":
                raise PromptAuthoringTargetError("a full redo applies to ad/short projects only; for other project types re-run script planning and confirm again")
            if entry_ids or rewrite:
                raise PromptAuthoringTargetError("a full redo cannot be combined with entry_ids / rewrite")
            overwrite = await asyncio.to_thread(formal_script_overwrite, self.project_path, self.project_json, episode)
            if overwrite is not None and fingerprint_of_revision(overwrite_revision) != overwrite.fingerprint:
                raise AdScriptOverwriteRequired(overwrite)
            prompt, schema = await self._compose_ad(episode, gen_mode, instructions)
            return await self._generate_and_save(
                prompt,
                schema,
                episode,
                output_filename,
                previous=overwrite,
                registered_assets=registered_assets,
            )
        targets = await asyncio.to_thread(
            functools.partial(self._load_prompt_authoring_targets, episode, filename, entry_ids, rewrite=rewrite)
        )
        if targets is None:
            if self.content_mode != "ad":
                raise PromptAuthoringTargetError(
                    f"episode (id={episode}) has no final script yet: finish script planning and confirm the content "
                    "in the web app; confirming creates the final script"
                )
            if entry_ids:
                raise PromptAuthoringTargetError(f"episode (id={episode}) has no final script yet; entry_ids cannot be matched")
            # Both ad generation modes generate in one click without script_plan; reference-to-video directly produces self-contained video_units.
            prompt, schema = await self._compose_ad(episode, gen_mode, instructions)
            return await self._generate_and_save(
                prompt,
                schema,
                episode,
                output_filename,
                registered_assets=registered_assets,
            )

        _require_overwrite_acknowledged(targets, formal_baseline, overwrite_revision)
        if failed_units is not None:
            failed_units.clear()
        if rewritten_entry_ids is not None:
            rewritten_entry_ids[:] = () if targets.kind == "video_units" and self.content_mode != "ad" else targets.ids
        if skipped_entry_ids is not None:
            skipped_entry_ids[:] = targets.selection.skipped
        output_path = self.project_path / "scripts" / filename
        if not targets.entries:
            logger.info("Episode %d has no entries to write, text model not called", episode)
            return output_path

        if targets.kind == "video_units":
            if self.content_mode == "ad":
                return await self._author_ad_reference_units(
                    episode,
                    filename,
                    targets,
                    formal_baseline=formal_baseline,
                    instructions=instructions,
                )
            return await self._author_reference_units(
                episode,
                filename,
                targets,
                formal_baseline=formal_baseline,
                instructions=instructions,
                written_ids=rewritten_entry_ids,
                failed_units=failed_units,
            )

        if targets.kind == "scenes":
            for scene in targets.entries:
                require_script_unit_admitted("scenes", scene, ignore_marker=True)
        logger.info(
            "Writing prompts for episode %d (%s, %d/%d entries)...",
            episode,
            targets.kind,
            len(targets.entries),
            len(targets.items),
        )
        result = await self._generate_text(
            TextGenerationRequest(
                prompt=await self._build_visual_prompt(episode, targets, instructions),
                response_schema=_VISUAL_RESPONSE_SCHEMA[targets.kind],
            )
        )
        authored = self._merge_visual_layer(targets, self._parse_visual_layer(result.text, targets), episode)
        script_data = self._authored_script(episode, targets, authored)
        saved_path = await run_sync_transaction(
            self._save_script,
            script_data,
            filename,
            validate=True,
            expected_fingerprint=formal_baseline,
        )
        self._quality_probe(script_data, episode)
        logger.info("Script saved to %s", saved_path)
        return saved_path

    async def _build_visual_prompt(
        self, episode: int, targets: PromptAuthoringTargets, instructions: str | None
    ) -> str:
        """Visual layer prompt for storyboard-type entries (segments / scenes / shots): input is the content fields of these entries in the final script."""
        entries = list(targets.entries)
        if targets.kind == "scenes":
            return self._build_drama_prompt_authoring_prompt(entries, episode, instructions)
        if targets.kind == "shots":
            return self._build_ad_shot_prompt_authoring_prompt(episode, targets, instructions)
        return build_narration_prompt(
            project_overview=self.project_json.get("overview", {}),
            style=self.project_json.get("style", ""),
            style_description=self.project_json.get("style_description", ""),
            characters=self._project_bucket("characters"),
            scenes=self._project_bucket("scenes"),
            props=self._project_bucket("props"),
            script_plan_segments=entries,
            aspect_ratio=self._resolve_aspect_ratio(),
            episode=episode,
            # Output language follows the project source_language, the same language as the content fields passed through from the final script (same as drama)
            target_language=self.project_json.get("source_language") or DEFAULT_SOURCE_LANGUAGE,
            instructions=instructions,
        )

    def _project_bucket(self, key: str) -> dict:
        bucket = self.project_json.get(key)
        return bucket if isinstance(bucket, dict) else {}

    def _parse_visual_layer(self, response_text: str, targets: PromptAuthoringTargets) -> list[dict]:
        """Strictly validate the visual layer response per skeleton kind; return per-entry visual layer dicts (id + image_prompt + video_prompt)."""
        text = strip_json_code_fences(response_text)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"prompt authoring visual layer: JSON parse failed: {e}") from e
        try:
            validated = _VISUAL_RESPONSE_SCHEMA[targets.kind].model_validate(data)
        except ValidationError as e:
            raise ValueError(f"prompt authoring visual layer: structure validation failed: {e}") from e
        return cast(list[dict], validated.model_dump()[targets.kind])

    @staticmethod
    def _merge_visual_layer(targets: PromptAuthoringTargets, visual_items: list[dict], episode: int) -> list[dict]:
        """Write the visual layer back into final script entries by entry id: only the visual layer fields selected this time, other fields kept as is.

        The visual layer must correspond one to one with the entries authored this time: missing, extra or duplicate all fail
        loud, ruling out mismatches and omissions.
        """
        id_field = targets.id_field
        visual_by_id: dict[str, dict] = {}
        for item in visual_items:
            entry_id = str(item[id_field])
            if entry_id in visual_by_id:
                raise ValueError(f"episode (id={episode}): duplicate {id_field} in visual layer: {entry_id}")
            visual_by_id[entry_id] = item
        missing = [entry_id for entry_id in targets.ids if entry_id not in visual_by_id]
        if missing:
            raise ValueError(f"episode (id={episode}): visual layer is missing entries authored in this run: {missing}")
        extra = sorted(set(visual_by_id) - set(targets.ids))
        if extra:
            raise ValueError(
                f"episode (id={episode}): visual layer contains {id_field} outside this run's scope: {extra}"
            )
        return [
            {
                **entry,
                **{
                    field: visual_by_id[str(entry[id_field])][field]
                    for field in targets.fields_of(str(entry[id_field]))
                },
            }
            for entry in targets.entries
        ]

    def _authored_script(
        self,
        episode: int,
        targets: PromptAuthoringTargets,
        authored: list[dict],
        *,
        reference_unit_durations: dict[str, int] | None = None,
        facts: PlanningVideoFacts | None = None,
    ) -> dict[str, Any]:
        """Put the entries authored this time back into the final script snapshot by id, and return the whole script to persist.

        Entry-level metadata (clearing the pending authoring flag, needs_replan re-check, reference unit duration option
        validation) only applies to the entries authored this time; script-level fields come from the snapshot, and metadata
        only refreshes ``updated_at`` and ``generator``.
        """
        finished = self._add_metadata(
            {targets.kind: authored},
            episode,
            reference_unit_durations=reference_unit_durations,
            facts=facts,
        )[targets.kind]
        # _add_metadata rewrites the id prefix per episode number; ids in the final script are the write-back anchors and don't change with authoring.
        replacements: dict[str, dict] = {}
        for entry_id, item in zip(targets.ids, finished, strict=True):
            item[targets.id_field] = entry_id
            replacements[entry_id] = item
        script = dict(targets.script)
        script[targets.kind] = [
            replacements.get(str(item.get(targets.id_field)), item) if isinstance(item, dict) else item
            for item in targets.items
        ]
        raw_metadata = script.get("metadata")
        metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}
        metadata["updated_at"] = datetime.now(UTC).isoformat()
        metadata["generator"] = self.generator.model if self.generator else "unknown"
        script["metadata"] = metadata
        return script

    async def _load_plan_entries_for_materialization(self, episode: int) -> tuple[ScriptPlanKind, list[dict]]:
        """按项目路线读脚本规划并过物化的准入断言，返回 (变体, 条目)。

        三条路线各自的加载器负责结构校验与规划指纹 / 输入登记的冻结；时长档位与
        发声准入按当前视频能力判定。参考生视频单元正文不按机器口径预判：单元以待编写落盘，正文由之后的
        提示词编写改写并在那里校验。
        """
        gen_mode = self.generation_mode
        if self.content_mode == "ad":
            raise ValueError("ad/short projects have no script planning step; content confirmation conversion does not apply")
        if gen_mode == "reference_video":
            facts = await self._fetch_video_request_facts()
            units = await run_sync_transaction(
                self._load_reference_script_plan, episode, self._reference_migration_durations(facts)
            )
            await asyncio.to_thread(functools.partial(self._assert_reference_script_plan_durations, units, facts=facts))
            return "reference_video", units
        if self.content_mode != "narration":
            content = await asyncio.to_thread(self._load_drama_script_plan_content, episode)
            raw_scenes = content.get("scenes")
            scenes: list = raw_scenes if isinstance(raw_scenes, list) else []
            for scene in scenes:
                require_script_unit_admitted("scenes", scene)
            await self._assert_drama_script_plan_durations(scenes)
            return "drama", scenes
        supported = self._storyboard_planning_durations(await self._fetch_video_request_facts())
        return "narration", await asyncio.to_thread(self._load_narration_script_plan, episode, supported)

    async def materialize_script_plan(
        self,
        episode: int,
        *,
        expected_plan_revision: str,
        expected_script_fingerprint: str | None,
        project_update: Callable[[dict[str, Any]], None],
        validate_locked: Callable[[dict[str, Any], Path], None] | None = None,
    ) -> ScriptPlanMaterializationReceipt:
        """At content review, convert the whole script plan into the final script: the old script (if any) is replaced entirely, no entry is carried over.

        Entry ids are always newly issued at persistence; ids are only allocated, never reused (``docs/adr/0090``).

        For the projection see ``lib.script.script_document.build_materialized_script``. ``expected_plan_revision`` is the
        script plan fingerprint the review record confirmed; if the loaded plan is not that one, ``ScriptPlanWriteConflict``
        is raised; ``expected_script_fingerprint`` is the final script fingerprint the caller saw when acknowledging the
        overwrite (None when no script), and a mismatch at persistence raises ``ScriptWriteConflict``. Artifacts under the old
        script's entries are unregistered with this write, and history versions and current media files move into the project
        trash. ``project_update`` modifies project.json in the same write transaction as the script, so the review record is
        persisted together with the final script.
        """
        self._script_plan_fingerprint = None
        self._script_plan_new_assets = None
        self._artifact_basis = None
        self._script_plan_input_claim = None
        plan_kind, plan_entries = await self._load_plan_entries_for_materialization(episode)
        # The loader froze the plan fingerprint read this time inside await; static narrowing doesn't see this rewrite.
        loaded_revision = cast(str | None, self._script_plan_fingerprint)
        if loaded_revision != expected_plan_revision:
            raise ScriptPlanWriteConflict(expected=expected_plan_revision, actual=loaded_revision, current_content=None)
        # New assets of this episode rewrite entry references per their handling decision and are registered into the project in the same write as the final script and the review record.
        new_assets = resolve_new_assets(self.project_json, self._script_plan_new_assets)
        plan_entries = new_assets.rewrite_entries(plan_entries)
        registered_project = copy.deepcopy(self.project_json)
        new_assets.apply_to_project(registered_project)
        unregistered = unregistered_references(registered_project, plan_entries, id_field=entry_id_field(plan_kind))
        if unregistered:
            raise UnregisteredReferencesError(unregistered)

        plan_path = script_plan_path(self.project_path, self.project_json, episode)
        if plan_path is None:
            raise FileNotFoundError(f"script planning does not apply to episode (id={episode})")

        def update_project(project: dict[str, Any]) -> None:
            if validate_locked is not None:
                validate_locked(project, plan_path)
            if resolve_new_assets(project, self._script_plan_new_assets) != new_assets:
                raise ValueError("the handling of this episode's new assets has changed; refresh and confirm again")
            new_assets.apply_to_project(project)
            project_update(project)

        filename = await asyncio.to_thread(formal_script_filename, self.project_path, self.project_json, episode)
        # Episode title comes from the episode ledger: titles the model put in the drama plan are filled but not adopted, so a derived episode name isn't frozen and the user's title isn't overwritten.
        script_data = build_materialized_script(
            self.project_json, episode, plan_kind=plan_kind, plan_entries=plan_entries, title=None
        )
        items_key = plan_variant(plan_kind).skeleton_kind
        id_field = entry_id_field(plan_kind)
        previous = await asyncio.to_thread(formal_script_overwrite, self.project_path, self.project_json, episode)
        previous_ids = tuple(entry.entry_id for entry in previous.entries) if previous is not None else ()
        claim = self._script_plan_input_claim

        def _commit() -> None:
            # Persist after rechecking the fingerprint under the script plan lock: a script plan saved, rerun or promoted after
            # loading must not materialize with old content, nor let the review record store a fingerprint that was already replaced.
            with formal_script_plan_lock(self.project_path, episode, plan_path):
                current_revision = content_fingerprint(plan_path)
                if current_revision != expected_plan_revision:
                    raise ScriptPlanWriteConflict(
                        expected=expected_plan_revision, actual=current_revision, current_content=None
                    )
                if claim is not None:
                    assert_current_artifact_input_claims_usable(self.project_path, (claim,))
                self._save_script(
                    script_data,
                    filename,
                    validate=True,
                    new_script_version=True,
                    expected_fingerprint=expected_script_fingerprint,
                    project_update=update_project,
                )

        await run_sync_transaction(_commit)
        entry_ids = tuple(str(item[id_field]) for item in script_data[items_key])
        removed = tuple(entry_id for entry_id in previous_ids if entry_id not in entry_ids)
        logger.info(
            "Episode %d converted in full from the script plan to the formal script on content confirmation (%d entries, %d old entries removed)",
            episode,
            len(entry_ids),
            len(removed),
        )
        return ScriptPlanMaterializationReceipt(
            episode=episode, script_filename=filename, entry_ids=entry_ids, removed=removed
        )

    async def _assert_drama_script_plan_durations(self, content_scenes: list) -> None:
        """Check that the decided shot durations of the drama script_plan are within the current capability set; out of range fails loud.

        Symmetric with narration (``_load_narration_script_plan``) and reference_video (``_load_reference_script_plan``):
        drama durations are likewise finalized by script_plan, prompt_authoring only outputs the visual layer and passes them
        through, and the static validation before persistence only requires positive integers. Without this check, a
        script_plan split at one resolution and then run through prompt_authoring after the project switched to a stricter
        resolution would carry out-of-range durations all the way into the script, rejected only when the video is enqueued.

        Values follow the **normalization of the final schema** (``TypeAdapter(int)``, the one used by the non-strict ``int``
        field of ``DramaSceneContent``) rather than ``isinstance(..., int)``: the latter skips ``"4"`` and ``4.0`` entirely,
        yet they'd be normalized to 4 and stored in the script, opening a detour for out-of-range values. Missing keys and
        explicit ``null`` both take the field's declared default -- not filled doesn't mean not checked, the default is exactly
        what persistence fills in. Normalization failures (e.g. ``"abc"``) are not reported here, but left to the static
        validation before persistence to fail loud uniformly.
        """
        supported = self._storyboard_planning_durations(await self._fetch_video_request_facts())
        allowed = {int(d) for d in supported}
        seen: set[int] = set()
        for scene in content_scenes:
            if not isinstance(scene, dict):
                continue
            raw = scene.get("duration_seconds")
            try:
                seen.add(_DURATION_ADAPTER.validate_python(_DRAMA_DEFAULT_DURATION if raw is None else raw))
            except ValidationError:
                continue
        bad = sorted(seen - allowed)
        if bad:
            raise ValueError(
                f"script_plan has invalid fixed shot durations (not in {sorted(allowed)}): {bad}; "
                "these durations are unavailable for the current resolution and model; call generate_script_plan to "
                "normalize to the current capabilities"
            )

    def _build_drama_prompt_authoring_prompt(
        self, content_scenes: list, episode: int, instructions: str | None = None
    ) -> str:
        """Build the drama prompt_authoring (visual layer) prompt: render script_plan content as input, asking only for image_prompt / video_prompt."""
        characters = self.project_json.get("characters")
        characters = characters if isinstance(characters, dict) else {}
        scenes = self.project_json.get("scenes")
        scenes = scenes if isinstance(scenes, dict) else {}
        props = self.project_json.get("props")
        props = props if isinstance(props, dict) else {}
        return build_drama_prompt(
            project_overview=self.project_json.get("overview", {}),
            style=self.project_json.get("style", ""),
            style_description=self.project_json.get("style_description", ""),
            scenes_content=render_drama_content_for_prompt_authoring(content_scenes),
            episode=episode,
            aspect_ratio=self._resolve_aspect_ratio(),
            # Output language follows the project source_language, same as script_plan (normalize), so non-Chinese projects don't get script_plan content and prompt_authoring visuals in different languages
            target_language=self.project_json.get("source_language") or DEFAULT_SOURCE_LANGUAGE,
            characters=characters,
            scenes=scenes,
            props=props,
            instructions=instructions,
        )

    async def _generate_and_save(
        self,
        prompt: str,
        schema: type,
        episode: int,
        output_filename: str | None,
        *,
        previous: FormalScriptOverwrite | None = None,
        registered_assets: list[dict[str, str]] | None = None,
    ) -> Path:
        """Tail of ad whole-script generation: call TextBackend -> parse and validate -> settle new assets -> add metadata -> save via the unified write entry.

        Output violations (unparseable, wrong structure, references not resolving to assets, unparseable handling decisions
        for new assets, empty entries) all raise ``AdScriptRejected``: no final script written, no assets registered, no draft
        stored. ``needs_replan`` units are written as usual. ``previous`` is the old final script the user acknowledged
        overwriting: its fingerprint is the write baseline, and artifacts under the old entries are unregistered with the
        write. Entry ids are issued by the server at persistence (ids only allocated, never reused).
        """
        assert self.generator is not None
        if previous is None:
            filename, formal_baseline = await asyncio.to_thread(self._formal_script_baseline, episode, output_filename)
        else:
            filename = output_filename or await asyncio.to_thread(
                formal_script_filename, self.project_path, self.project_json, episode
            )
            formal_baseline = previous.fingerprint
        logger.info("Generating script for episode %d...", episode)
        result = await self._generate_text(
            TextGenerationRequest(
                prompt=prompt,
                response_schema=schema,
            )
        )
        response_text = result.text
        if self.generation_mode == "reference_video":
            script_data, new_assets = self._parse_ad_reference_response(response_text, episode)
        else:
            script_data, new_assets = self._parse_ad_storyboard_response(response_text, episode)
        # An empty final script is valid for hand-written ones, but AI whole-script generation must produce entries: "non-empty" is only checked here.
        items, id_field, _kind = resolve_kind_items(script_data)
        if not isinstance(items, list) or not items:
            raise AdScriptRejected([f"the AI-generated script for episode {episode} has no entries"])
        registered_project = self._settle_ad_new_assets(script_data, new_assets, id_field)
        # Units with non-compliant speaker attribution are carried by needs_replan and written as usual: the flag is judged on entries after reference rewriting.
        script_data = self._add_metadata(script_data, episode)
        structure = validate_script_structure(script_data)
        if not structure.valid:
            raise AdScriptRejected(structure.errors)
        # The basis includes the asset table: frozen against the project after registering this run's new assets, so the written final script is current.
        self._freeze_ad_artifact_basis(episode, registered_project)

        # Save via the unified write entry: whole-episode generation has no "before", validated by strict structure (equivalent to
        # the old response_schema Pydantic validation), and inherits metadata recomputation, locking, filename<->episode
        # consistency and project.json sync -- eliminating the "bare json.dump bypass", making _write_script_unlocked the single script write point.
        # New assets of this run are registered into the project in the same write transaction as the final script.
        # Ids given by the model are only placeholders: entries of a whole-script generation always get new ids never used in this episode, and old script entries move wholesale into the project trash.
        def _issue_and_save() -> Path:
            return self._save_script(
                script_data,
                filename,
                validate=True,
                artifact_basis=self._artifact_basis,
                expected_fingerprint=formal_baseline,
                new_script_version=True,
                project_update=new_assets.apply_to_project,
            )

        output_path = await run_sync_transaction(_issue_and_save)
        if registered_assets is not None:
            registered_assets[:] = new_assets.registered()
        self._quality_probe(script_data, episode)
        logger.info("Script saved to %s", output_path)
        return output_path

    def _settle_ad_new_assets(
        self, script_data: dict[str, Any], new_assets: NewAssetResolution, id_field: str
    ) -> dict[str, Any]:
        """Rewrite references in script entries per handling decision; return the project view after registering this run's new assets.

        Rewritten references must be registered or be new assets / derivatives registered this time; products are not in the
        new-asset scope, ``products_in_shot`` only accepts registered products. Any reference not resolving to an asset
        raises ``AdScriptRejected``.
        """
        items, _id_field, kind = resolve_kind_items(script_data)
        if not all(isinstance(item, dict) for item in items):
            raise AdScriptRejected([f"{kind} contains entries that are not objects"])
        entries = new_assets.rewrite_entries(items)
        script_data[kind] = entries
        registered_project = copy.deepcopy(self.project_json)
        new_assets.apply_to_project(registered_project)
        problems = [
            f"{reference.item_id} references names that are neither registered nor among this run's new assets: {', '.join(reference.names)}"
            for reference in unregistered_references(registered_project, entries, id_field=id_field)
        ]
        products = registered_project.get("products")
        known_products = (
            {asset_name_comparison_key(str(name)) for name in products} if isinstance(products, Mapping) else set()
        )
        for entry in entries:
            named = entry.get("products_in_shot")
            unknown = [
                name
                for name in (named if isinstance(named, list) else ())
                if isinstance(name, str) and asset_name_comparison_key(name) not in known_products
            ]
            if unknown:
                problems.append(f"{entry.get(id_field)} references unregistered products: {', '.join(unknown)}")
        if problems:
            raise AdScriptRejected(problems)
        return registered_project

    async def _compose_ad(self, episode: int, gen_mode: str | None, instructions: str | None) -> tuple[str, type]:
        """Build (prompt, response_schema) for the ad branch, shared by generate/build_prompt.

        The reference path doesn't consume provider capabilities (unit planned duration isn't quantized to provider options),
        so the capability query is skipped; the storyboard path resolves supported_durations once, so the prompt duration
        enum and the schema enum share a source.
        """
        if gen_mode == "reference_video":
            supported = None
            schema: type = AdReferenceFlatScript
        else:
            supported = self._storyboard_planning_durations(await self._fetch_video_request_facts())
            schema = with_new_assets_field(build_episode_script_model("ad", supported))
        return self._build_ad_prompt(episode, gen_mode, supported, instructions), schema

    def _build_ad_prompt(
        self, episode: int, gen_mode: str | None, supported: list[int] | None, instructions: str | None
    ) -> str:
        """Build the ad/short prompt: brief + product info + approved ratio table, without reading script_plan intermediate files.

        The storyboard path writes supported_durations into the prompt as the per-shot duration enum; reference-to-video
        directly outputs video units in the unified writing syntax, with the eight-part structure only as content planning,
        not persisted.
        """
        direct_inputs = project_ad_episode_script_inputs(episode, project=self.project_json)
        # Asset descriptions and aliases only help the model recognize who's who and list new assets, they don't enter the artifact basis: editing a description doesn't make generated scripts stale.
        common = {
            **self._ad_prompt_common(episode, instructions),
            "target_duration": direct_inputs["target_duration"],
            "asset_registry": {
                key: bucket if isinstance(bucket := self.project_json.get(key), dict) else {}
                for key in ("characters", "scenes", "props")
            },
        }
        if gen_mode == "reference_video":
            return build_ad_reference_prompt(**common)
        return build_ad_prompt(
            **common,
            generation_mode=gen_mode,
            supported_durations=supported,
            speech_rate_override=cast(float | None, direct_inputs["speech_rate_override"]),
        )

    def prompt_overwrite(
        self,
        episode: int,
        *,
        entry_ids: Iterable[str] | None = None,
        rewrite: bool = False,
        overwrite_revision: str | None = None,
    ) -> None:
        """Overwrite preflight before submit: same target selection as ``generate``; an unacknowledged overwrite raises ``PromptOverwriteRequired``.

        Named entries not in the final script likewise raise ``PromptAuthoringTargetError``; no check when there's no final
        script yet.
        """
        filename = formal_script_filename(self.project_path, self.project_json, episode)
        baseline = content_fingerprint(self.project_path / "scripts" / filename)
        targets = self._load_prompt_authoring_targets(episode, filename, entry_ids, rewrite=rewrite)
        if targets is not None:
            _require_overwrite_acknowledged(targets, baseline, overwrite_revision)

    async def build_prompt(
        self,
        episode: int,
        *,
        instructions: str | None = None,
        entry_ids: Iterable[str] | None = None,
        rewrite: bool = False,
    ) -> str:
        """
        Build the prompt (for dry-run mode)

        Same target selection as `generate()`: when an ad has no final script yet, render the whole-script generation prompt;
        otherwise render only the entries to author this time (``entry_ids`` or all pending authoring entries); with no entries
        to author, answer with that fact instead of rendering an empty prompt that would never be sent. ``instructions`` is
        injected the same way as in `generate()`. Dry-run always uses the final script bound to the episode: it doesn't
        persist, so there is no ``output_filename`` to speak of.
        """

        def load_targets() -> PromptAuthoringTargets | None:
            filename = formal_script_filename(self.project_path, self.project_json, episode)
            return self._load_prompt_authoring_targets(episode, filename, entry_ids, rewrite=rewrite)

        targets = await asyncio.to_thread(load_targets)
        if targets is None:
            if self.content_mode != "ad":
                raise PromptAuthoringTargetError(
                    f"episode (id={episode}) has no final script yet: finish script planning and confirm the content "
                    "in the web app; confirming creates the final script"
                )
            if entry_ids:
                raise PromptAuthoringTargetError(
                    f"episode (id={episode}) has no final script yet; entry_ids cannot be matched"
                )
            prompt, _schema = await self._compose_ad(episode, self.generation_mode, instructions)
            return prompt
        if not targets.entries:
            return _NO_ENTRY_TO_AUTHOR_NOTE
        if targets.kind != "video_units":
            return await self._build_visual_prompt(episode, targets, instructions)
        if self.content_mode == "ad":
            return self._build_ad_reference_prompt_authoring_prompt(episode, targets, instructions)
        facts = await self._fetch_video_request_facts()
        return self._build_reference_prompt_authoring_prompt(episode, targets, facts, instructions)

    @property
    def _storyboard_bucket(self) -> VideoGenerationType:
        """Task-type bucket of the storyboard route (narration / drama / ad storyboard) per the project generation mode."""
        return video_bucket_for_generation_mode(self.generation_mode)

    async def _fetch_video_request_facts(self) -> PlanningVideoFacts:
        """Evaluate read-side video request facts bucket by bucket per route, the same narrowing result as preflight and execution.

        Identity is resolved from the current config (through the bucket capability gate); buckets that can't be resolved
        keep a failure object, without raising or falling back to the project's self-reported identity or the registry: durations
        and reference image counts written from another source would be rejected by the same gate at execution anyway, and an
        error carrying a problem code and fix hint is simpler than writing a script doomed to fail. The reference-to-video
        route evaluates the r2v and i2v buckets, and units, once bucketed by available reference images, each read their own.
        """
        resolver = self.config_resolver or ConfigResolver(async_session_factory)
        route: VideoRoute
        buckets: tuple[VideoGenerationType, ...]
        if self.generation_mode == "reference_video":
            route, buckets = "reference_video", ("r2v", "i2v")
        else:
            route, buckets = "storyboard", (self._storyboard_bucket,)
        by_bucket: dict[VideoGenerationType, VideoRequestFacts | VideoRequestFactsFailure] = {}
        for bucket in buckets:
            by_bucket[bucket] = await read_video_request_facts(
                self.project_json,
                route=route,
                generation_type=bucket,
                resolver=resolver,
            )
        return PlanningVideoFacts(by_bucket=by_bucket)

    def _storyboard_planning_durations(self, facts: PlanningVideoFacts) -> list[int]:
        """Duration options selectable for storyboard route planning: already narrowed by resolution before going to the prompt / dynamic schema.

        ``supported_durations`` is the model's full duration set, without "resolution<->duration" coupling constraints;
        without narrowing, a Veo project set to 1080p would produce 4/6-second shots in the script, rejected by the backend
        only when the video is enqueued, when the user no longer has a single place to fix it. Raises
        :class:`VideoRequestFactsError` when it can't be resolved.
        """
        return facts.planning_durations(self._storyboard_bucket)

    def _unit_duration_off_every_tier(
        self, duration: int, *, facts: PlanningVideoFacts, generation_type: VideoGenerationType
    ) -> list[int] | None:
        """When the duration is out under both the with-image and without-image bucket options, return the options of the unit's bucket; if either is valid, return None.

        valid -- rejecting early would block generations that would have succeeded. Out in both buckets is a certain failure
        independent of reference images (caused by model or resolution config changes) and can be stopped before the paid
        call. Buckets that can't be resolved count as out.
        """
        for candidate in ("r2v", "i2v"):
            if self._unit_duration_off_tier(duration, facts=facts, generation_type=candidate) is None:
                return None
        return facts.planning_durations(generation_type)

    def _unit_duration_off_tier(
        self, duration: int, *, facts: PlanningVideoFacts, generation_type: VideoGenerationType
    ) -> list[int] | None:
        """When the duration falls outside this bucket's effective options, return that option set; if inside, return None.

        Effective options are computed per unit: a unit with available reference images right now goes r2v, without goes i2v;
        when that bucket's facts can't be resolved, return empty options.
        """
        result = facts.result(generation_type)
        if not isinstance(result, VideoRequestFacts):
            return []
        tiers = planning_durations(result)
        return None if resolve_duration_slot(duration, tiers).seconds == duration else tiers

    def _hydrate_reference_units(self, units: Sequence[dict]) -> tuple[ReferenceUnitHydration, ...]:
        """Hydrate declared references unit by unit with the same criterion as the execution side (file exists and claimed by the artifact manifest), yielding the bucket each unit falls into right now.

        Same criterion as the content review panel and batch admission: units whose text has ``@`` but whose reference lacks an
        image, or whose image isn't claimed by the manifest, fall into i2v.
        """
        return hydrate_reference_units(self.project_json, self.project_path, units)

    @staticmethod
    def _reference_migration_durations(facts: PlanningVideoFacts) -> list[int] | None:
        """Full duration set for structure absorption: union of the full sets declared by the r2v and i2v buckets; None when either bucket can't be resolved, then only structure absorption is done."""
        return reference_migration_durations(facts.result("r2v"), facts.result("i2v"))

    def _resolve_aspect_ratio(self) -> str:
        """Resolve the project's aspect_ratio, backward compatible. narration / ad default to portrait (ad matches the creation wizard default)."""
        if "aspect_ratio" in self.project_json and isinstance(self.project_json["aspect_ratio"], str):
            return self.project_json["aspect_ratio"]
        return "9:16" if self.content_mode in ("narration", "ad") else "16:9"

    @staticmethod
    def _resolve_max_refs(facts: PlanningVideoFacts) -> int | None:
        """带可用参考图的单元（r2v 桶）每请求可携带的参考图上限，取自该桶的视频请求事实。

        语义约定：None 为「未收录」（条目与通道都没有声明，上层不在 prompt 写硬性数量约束，且 executor 跳过裁剪）；
        0 为不接受参考图（这类模型进不了 r2v 桶），executor 同样不裁剪，交给执行时的校验拒绝。r2v 桶解析不出时
        按未声明处理——带图单元本身会在各检查点因事实缺失被拦下，不在此另起来源。
        """
        result = facts.result("r2v")
        return result.max_reference_images if isinstance(result, VideoRequestFacts) else None

    def _load_project_json(self) -> dict:
        """Load project.json"""
        path = self.project_path / "project.json"
        if not path.exists():
            raise FileNotFoundError(f"project.json not found: {path}")

        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def _freeze_script_plan_input_claim(self, episode: int, script_plan_path: Path, *, content_digest: str) -> None:
        """Bind parsed script_plan bytes to their formal identity for provider admission."""

        artifact_path = script_plan_path.relative_to(self.project_path).as_posix()
        claim = resolve_usable_artifact_input_claim(
            resolver=active_artifact_currency_resolver(self.project_path, self.project_json),
            key=ArtifactKey.episode_script_plan(episode),
            artifact_path=artifact_path,
            content_digest=content_digest,
        )
        if claim is None:
            raise ValueError(f"formal script_plan artifact is not registered: {artifact_path}")
        self._script_plan_input_claim = claim

    async def _generate_text(self, request: TextGenerationRequest, *, require_complete: bool = False) -> Any:
        """Call the paid text provider after one shared formal-input recheck."""

        assert self.generator is not None
        if self._script_plan_input_claim is not None:
            await asyncio.to_thread(
                assert_current_artifact_input_claims_usable,
                self.project_path,
                (self._script_plan_input_claim,),
            )
        if require_complete:
            return await self.generator.generate(request, project_name=self.project_path.name, require_complete=True)
        return await self.generator.generate(request, project_name=self.project_path.name)

    def _freeze_ad_artifact_basis(self, episode: int, project: Mapping[str, Any]) -> None:
        """Freeze the ad-specific canonical basis from the project the generated script is written against."""
        basis = build_ad_episode_script_basis(episode, project=project)
        self._artifact_basis = ArtifactBasisDescriptor.from_basis(basis)

    def _load_script_plan(self, episode: int) -> str:
        """Load the raw text of the drama-shaped two-stage structured intermediate file of the script plan.

        Each mode maps to exactly one expected file; when missing, raise explicitly naming the expected path -- no degrading to
        reading another mode's intermediate file (a silent fallback would generate the script from the wrong mode's
        intermediate artifact). This method only serves drama-shaped two-stage structured content; narration goes via
        ``_load_narration_script_plan`` and reference_video via ``_load_reference_script_plan``.
        """
        drafts_path = episode_drafts_dir(self.project_path, episode)
        # Take the registered structured file name per content_mode; dirty values fall back to drama.
        script_plan_path = drafts_path / SCRIPT_PLAN_FILENAMES.get(self.content_mode, SCRIPT_PLAN_FILENAMES["drama"])

        if not script_plan_path.exists():
            raise ScriptPlanNotFoundError(
                f"script planning intermediate file not found: {script_plan_path}; content_mode={self.content_mode} "
                f"expects this file; finish script planning for this episode first"
            )

        raw = script_plan_path.read_bytes()
        text = raw.decode("utf-8")
        self._freeze_script_plan_input_claim(episode, script_plan_path, content_digest=hashlib.sha256(raw).hexdigest())
        return text

    def _load_reference_script_plan(
        self,
        episode: int,
        supported_durations: list[int] | None,
    ) -> list[dict]:
        """Load and validate the reference_video script_plan structured intermediate file ``script_plan_reference_units.json``.

        Returns a list of unit dicts (unit_id / text / duration_seconds / source_text) for content review to convert wholesale
        into the final script. Validation: valid structure (``ReferenceScriptPlanDraft``), non-empty units, unique unit_id;
        ``supported_durations`` is only used to absorb legacy structure, duration admission is then checked against per-unit
        facts. When only the pre-structured old ``script_plan_reference_units.md`` exists, give a clear "rerun the split"
        error -- no md->json migrator is written (the old md predates the structured intermediate state, same decision as
        narration).
        """
        drafts_path = episode_drafts_dir(self.project_path, episode)
        script_plan_json = drafts_path / REFERENCE_VIDEO_SCRIPT_PLAN_FILENAME
        if not script_plan_json.exists():
            legacy_md = drafts_path / REFERENCE_VIDEO_SCRIPT_PLAN_LEGACY_FILENAME
            if legacy_md.exists():
                raise ScriptPlanNotFoundError(
                    f"only the legacy pre-structured split table {legacy_md} was found, not {script_plan_json}; "
                    f"call generate_script_plan to produce a structured {REFERENCE_VIDEO_SCRIPT_PLAN_FILENAME}"
                )
            raise ScriptPlanNotFoundError(
                f"script planning intermediate file not found: {script_plan_json}; generation_mode=reference_video "
                "expects this file; finish the video_unit split first"
            )

        pm = ProjectManager.for_project_dir(self.project_path)
        with pm.file_lock(script_plan_json):
            try:
                raw = json.loads(script_plan_json.read_text(encoding="utf-8"))
            except json.JSONDecodeError as e:
                raise ValueError(f"script_plan_reference_units.json parse failed: {e}") from e

            # Per-shot durations of legacy drafts are absorbed once to unit level and written back (a second load doesn't trigger it).
            # When i2v facts are available, absorb per structural options; when i2v is unknown, don't borrow r2v to rewrite seconds of image-less units.
            # When absorption rewrites durations the plan fingerprint drifts along, so materialization rechecks against the confirmed fingerprint and refuses, never persisting seconds the user hasn't seen.
            migrate_script_plan_draft_in_place(
                self.project_path,
                raw,
                episode=episode,
                update_project=lambda mutate: pm.update_project(self.project_path.name, mutate),
                supported_durations=supported_durations,
            )
            self._script_plan_fingerprint = content_fingerprint_of_data(raw)
            self._script_plan_new_assets = raw.get(NEW_ASSETS_FIELD) if isinstance(raw, dict) else None
            self._freeze_script_plan_input_claim(
                episode,
                script_plan_json,
                content_digest=sha256_file(script_plan_json),
            )

        try:
            draft = ReferenceScriptPlanDraft.model_validate(raw)
        except ValidationError as e:
            raise ValueError(f"script_plan_reference_units.json structure validation failed: {e}") from e

        units = [u.model_dump() for u in draft.units]
        if not units:
            raise ValueError("script_plan_reference_units.json units is empty")

        ids = [u["unit_id"] for u in units]
        dupes = sorted(uid for uid, count in Counter(ids).items() if count > 1)
        if dupes:
            raise ValueError(f"script_plan_reference_units.json duplicate unit_id: {dupes}")

        # Before persisting, _add_metadata rewrites the E\d+ prefix to the current episode: original ids differ but may collide after
        # rewriting (E1U01 and E2U01 both become E2U01 at episode=2). Fail loud early, so duplicate ids never persist silently.
        # Same rule as _load_narration_script_plan / _load_drama_script_plan_content.
        rewritten_ids = [str(rewrite_episode_prefix(uid, episode)) for uid in ids]
        rewritten_dupes = sorted(uid for uid, count in Counter(rewritten_ids).items() if count > 1)
        if rewritten_dupes:
            raise ValueError(
                f"script_plan_reference_units.json unit_id duplicates after rewriting to episode={episode}: "
                f"{rewritten_dupes}"
            )

        return units

    def _load_narration_script_plan(self, episode: int, supported_durations: list[int]) -> list[dict]:
        """Load and validate the narration script_plan structured intermediate file ``script_plan_segments.json``.

        Returns the shot list (dicts) with content fields such as verbatim ``novel_text``, duration and ``segment_break``, for
        prompt_authoring prompt rendering and visual layer merging -- novel_text passes through here and is not regenerated by
        the prompt_authoring LLM. Validation: valid structure, unique segment_id, ``duration_seconds`` ∈
        ``supported_durations`` (the duration constraint moved from the old prompt_authoring schema enum up to script_plan,
        since prompt_authoring no longer outputs that field). When only the pre-structured old ``script_plan_segments.md``
        exists, give a clear "rerun the split" error -- no md->json migrator (the old md predates the structured intermediate
        state and contains no manual edits).
        """
        drafts_path = episode_drafts_dir(self.project_path, episode)
        narration_json = SCRIPT_PLAN_FILENAMES["narration"]
        script_plan_json = drafts_path / narration_json
        if not script_plan_json.exists():
            legacy_md = drafts_path / SCRIPT_PLAN_LEGACY_FILENAMES["narration"][0]
            if legacy_md.exists():
                raise ScriptPlanNotFoundError(
                    f"only the legacy pre-structured split table {legacy_md} was found, not {script_plan_json}; "
                    f"call generate_script_plan to produce a structured {narration_json}"
                )
            raise ScriptPlanNotFoundError(
                f"script planning intermediate file not found: {script_plan_json}; "
                "content_mode=narration expects this file; finish the shot split first"
            )

        raw_bytes = script_plan_json.read_bytes()
        try:
            raw = json.loads(raw_bytes.decode("utf-8"))
        except json.JSONDecodeError as e:
            raise ValueError(f"script_plan_segments.json parse failed: {e}") from e
        self._script_plan_fingerprint = content_fingerprint_of_data(raw)
        self._script_plan_new_assets = raw.get(NEW_ASSETS_FIELD) if isinstance(raw, dict) else None
        self._freeze_script_plan_input_claim(
            episode,
            script_plan_json,
            content_digest=hashlib.sha256(raw_bytes).hexdigest(),
        )

        try:
            draft = NarrationScriptPlanDraft.model_validate(raw)
        except ValidationError as e:
            raise ValueError(f"script_plan_segments.json structure validation failed: {e}") from e

        segments = [s.model_dump() for s in draft.segments]
        if not segments:
            raise ValueError("script_plan_segments.json segments is empty")

        ids = [s["segment_id"] for s in segments]
        dupes = sorted(sid for sid, count in Counter(ids).items() if count > 1)
        if dupes:
            raise ValueError(f"script_plan_segments.json duplicate segment_id: {dupes}")

        # Before persisting, _add_metadata rewrites the E\d+ prefix to the current episode: original ids differ but may collide after
        # rewriting (E1S02_1 and E2S02_1 both become E2S02_1 at episode=2). Fail loud early, so duplicate ids never persist silently.
        rewritten_ids = [str(rewrite_episode_prefix(sid, episode)) for sid in ids]
        rewritten_dupes = sorted(sid for sid, count in Counter(rewritten_ids).items() if count > 1)
        if rewritten_dupes:
            raise ValueError(
                f"script_plan_segments.json segment_id duplicates after rewriting to episode={episode}: "
                f"{rewritten_dupes}"
            )

        allowed = {int(d) for d in supported_durations}
        bad = sorted({s["duration_seconds"] for s in segments if s["duration_seconds"] not in allowed})
        if bad:
            raise ValueError(f"script_plan_segments.json invalid duration_seconds (not in {sorted(allowed)}): {bad}")

        return segments

    def _load_drama_script_plan_content(self, episode: int) -> dict:
        """Load and parse the drama script_plan structured content (``script_plan_normalized_script.json``).

        Returns a ``{title, scenes: [...]}`` dict; a missing file raises FileNotFoundError (_load_script_plan); content that is
        not valid JSON / top level not an object / scenes not a non-empty list / non-object shot items / scene_id not a
        non-empty string / scene_id duplicated after rewriting to the current episode number all raise ValueError. Inner fields
        of each shot (utterances / source_text etc.) are guarded by save_script's structure validation after prompt_authoring
        merges; only the outermost shape is guarded here -- but scenes shape and scene_id must fail fast here, otherwise a bad
        script_plan would persist silently as an empty script, scene_id collisions would only surface in artifact file names /
        asset keys, or render/merge would raise internal exceptions instead of a clear script_plan validation error.
        """
        raw = self._load_script_plan(episode)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(
                f"script planning content file is not valid JSON (a drama script_plan must be structured content): {e}"
            ) from e
        if not isinstance(data, dict):
            raise ValueError(
                "script planning content file has an invalid structure: top level must be an object {title, scenes}"
            )
        self._script_plan_fingerprint = content_fingerprint_of_data(data)
        self._script_plan_new_assets = data.get(NEW_ASSETS_FIELD)
        scenes = data.get("scenes")
        if not isinstance(scenes, list) or not scenes:
            raise ValueError("script planning content file has an invalid structure: scenes must be a non-empty array of shot objects")
        scene_ids: list[str] = []
        for idx, scene in enumerate(scenes):
            if not isinstance(scene, dict):
                raise ValueError(
                    f"script planning content file has an invalid structure: scenes[{idx}] must be a shot object"
                )
            scene_id = scene.get("scene_id")
            if not isinstance(scene_id, str) or not scene_id:
                raise ValueError(
                    f"script planning content file has an invalid structure: scenes[{idx}].scene_id must be a "
                    "non-empty string"
                )
            scene_ids.append(scene_id)
        # Before persisting, _add_metadata rewrites the E\d+ prefix to the current episode: original ids differ but may collide after
        # rewriting (E1S02_1 and E2S02_1 both become E2S02_1 at episode=2). Fail loud early, so duplicate ids never persist silently
        # and downstream artifact file names / asset keys don't collide. Same rule as _load_narration_script_plan.
        rewritten_ids = [str(rewrite_episode_prefix(sid, episode)) for sid in scene_ids]
        rewritten_dupes = sorted(sid for sid, count in Counter(rewritten_ids).items() if count > 1)
        if rewritten_dupes:
            raise ValueError(
                f"script planning content file: scene_id duplicates after rewriting to episode={episode}: "
                f"{rewritten_dupes}"
            )
        return data

    def _assert_reference_script_plan_durations(
        self, script_plan_units: list[dict], *, facts: PlanningVideoFacts
    ) -> None:
        """Before converting to the final script, check that unit durations confirmed in the script plan are still within the current effective options; text is rewritten and validated by later prompt authoring.

        Units are bucketed by reference images available right now (no reference, reference lacking an image, or image not
        claimed by the manifest falls into i2v), and facts must exist for that bucket. Out of options raises
        N) in the content review panel), without internal unit IDs.
        """
        hydrations = self._hydrate_reference_units(script_plan_units)
        for position, (unit, hydration) in enumerate(zip(script_plan_units, hydrations, strict=True), start=1):
            bucket = hydration.hydrated_generation_type
            facts.require(bucket)
            duration = int(unit["duration_seconds"])
            off_tiers = self._unit_duration_off_every_tier(duration, facts=facts, generation_type=bucket)
            if off_tiers is not None:
                tiers = sorted(set(off_tiers))
                raise UnitDurationOffTier(
                    f"video unit {position}: confirmed duration {duration}s is not in the active duration tiers "
                    f"{tiers}; usually a model or resolution change narrowed the tiers. Restore the configuration, "
                    "or change this unit's duration in script planning to an allowed tier (or re-split the "
                    "episode's script_plan) and confirm the content again",
                    unit_id=str(unit["unit_id"]),
                    duration_seconds=duration,
                    tiers=tiers,
                    position=position,
                )

    def _assert_reference_units_authorable(self, units: list[dict], *, facts: PlanningVideoFacts) -> None:
        """付费编写前验证所选单元的时长档位和正文。"""
        for unit, hydration in zip(units, self._hydrate_reference_units(units), strict=True):
            bucket = hydration.hydrated_generation_type
            facts.require(bucket)
            duration = int(unit["duration_seconds"])
            # Stop durations that will surely fail before the paid call; stopping them only in _add_metadata would be after the TextBackend cost was incurred.
            off_tiers = self._unit_duration_off_every_tier(duration, facts=facts, generation_type=bucket)
            if off_tiers is not None:
                tiers = sorted(set(off_tiers))
                raise UnitDurationOffTier(
                    f"unit {unit['unit_id']}: duration {duration}s is not in the active duration tiers {tiers}; "
                    "usually a model or resolution change narrowed the tiers. Restore the configuration, "
                    "or change this unit's duration on the timeline to an allowed tier",
                    unit_id=str(unit["unit_id"]),
                    duration_seconds=duration,
                    tiers=tiers,
                )
        self._assert_reference_unit_text_valid(units, max_refs=self._resolve_max_refs(facts))

    def _unit_rejection(
        self, targets: PromptAuthoringTargets, exc: DraftViolation
    ) -> PromptAuthoringUnitRejected | None:
        """Turn a pre-check violation of a final script unit into the task failure problem code: dialogue that can't be spoken in time carries the estimated seconds, other violations only point to the unit.

        Returns None when the violation can't be located to a unit in the final script.
        """
        first = violation_items(exc)[0]
        found = find_item(targets.script, first.item_id) if first.item_id else None
        if found is None:
            return None
        position, unit = found
        params: dict[str, Any] = {"unit_id": first.item_id, "position": position}
        if first.code == "dialogue_overload":
            spoken = dialogue_spoken_seconds(
                str(unit.get("text") or ""),
                self.project_json.get("source_language"),
                project_speech_rate_override(self.project_json),
            )
            params.update(spoken_seconds=f"{spoken:.1f}", duration_seconds=int(unit["duration_seconds"]))
            return PromptAuthoringUnitRejected(str(exc), code="prompt_authoring_dialogue_overload", params=params)
        return PromptAuthoringUnitRejected(str(exc), code="prompt_authoring_unit_invalid", params=params)

    @staticmethod
    def _duration_rejection(
        targets: PromptAuthoringTargets, exc: UnitDurationOffTier
    ) -> PromptAuthoringUnitRejected | None:
        """Turn a unit duration outside the effective options into an edit-the-input failure: refer to the unit by UI position, with current duration and selectable options. Returns None when it can't be located."""
        found = find_item(targets.script, exc.unit_id)
        if found is None:
            return None
        params: dict[str, Any] = {
            "unit_id": exc.unit_id,
            "position": found[0],
            "duration_seconds": exc.duration_seconds,
            "tiers": " / ".join(str(tier) for tier in exc.tiers),
        }
        return PromptAuthoringUnitRejected(str(exc), code="prompt_authoring_duration_off_tier", params=params)

    def _assert_reference_unit_text_valid(self, units: list[dict], *, max_refs: int | None) -> None:
        """Pre-check each unit's text in the final script by the strict machine-output rules; on violation, point the location and the way out back to the timeline.

        Uses the same ``validate_unit_text`` as ``_merge_reference_visual``: one ruler for both places, avoiding the dead end
        "script_plan lets it through, prompt_authoring surely rejects". Only judges here, without taking derived results --
        reference images are derived from the text at execution, and only the text itself is persisted.

        Dialogue speaking time is also re-checked here: the split tool checked only once at output time, and shortening a unit
        duration or adding dialogue at content review both bypass it, while prompt_authoring keeps dialogue verbatim with no
        later speaking-time check -- without re-checking, units whose lines can't be spoken in time would persist all the way.
        """
        source_language = self.project_json.get("source_language")
        speech_rate_override = project_speech_rate_override(self.project_json)
        hint = "this text comes from the final script and prompt authoring keeps its dialogue verbatim; fix this unit's text or duration on the timeline first"
        for unit in units:
            label = f"final script unit {unit['unit_id']}"
            text = str(unit.get("text") or "")
            try:
                validate_unit_text(
                    label,
                    text,
                    self.project_json,
                    unit_id=str(unit["unit_id"]),
                    max_refs=max_refs,
                    tolerated_speakers=dialogue_speakers(text),
                )
                validate_dialogue_load(
                    label, text, int(unit["duration_seconds"]), source_language, speech_rate_override
                )
            except DraftViolation as exc:
                enriched = [
                    DraftViolation(
                        f"{item}; {hint}",
                        code=item.code,
                        label=label,
                        line=item.line,
                        locations=item.locations,
                        reason=item.reason,
                        action=item.action,
                        item_id=str(unit["unit_id"]),
                        params=item.params,
                    )
                    for item in violation_items(exc)
                ]
                if len(enriched) == 1:
                    raise enriched[0] from exc
                raise DraftViolations(enriched) from exc

    def _build_reference_prompt_authoring_prompt(
        self, episode: int, targets: PromptAuthoringTargets, facts: PlanningVideoFacts, instructions: str | None
    ) -> str:
        return build_reference_video_prompt(
            project_overview=self.project_json.get("overview", {}),
            style=self.project_json.get("style", ""),
            style_description=self.project_json.get("style_description", ""),
            characters=self._project_bucket("characters"),
            scenes=self._project_bucket("scenes"),
            props=self._project_bucket("props"),
            script_plan_units=list(targets.entries),
            max_refs=self._resolve_max_refs(facts),
            aspect_ratio=self._resolve_aspect_ratio(),
            episode=episode,
            target_language=self.project_json.get("source_language") or DEFAULT_SOURCE_LANGUAGE,
            instructions=instructions,
        )

    @staticmethod
    def _unit_durations(targets: PromptAuthoringTargets) -> dict[str, int]:
        """Durations of pending authoring units: authoring doesn't change durations; option validation recomputes against these values from the landed text."""
        return {str(unit["unit_id"]): int(unit["duration_seconds"]) for unit in targets.entries}

    async def _author_reference_units(
        self,
        episode: int,
        filename: str,
        targets: PromptAuthoringTargets,
        *,
        formal_baseline: str | None,
        instructions: str | None,
        written_ids: list[str] | None,
        failed_units: list[dict[str, str]] | None,
    ) -> Path:
        facts = await self._fetch_video_request_facts()
        capability_inputs = plan_capability_inputs(self.project_json)
        units = list(targets.entries)
        path = self.project_path / "scripts" / filename

        def preflight() -> None:
            ProjectManager.require_filename_episode_consistency(targets.script, filename)
            structure = validate_script_structure(targets.script)
            if not structure.valid:
                raise PromptAuthoringTargetError("; ".join(structure.errors))
            ids = [unit["unit_id"] for unit in targets.items]
            if len(set(ids)) != len(ids) or any(
                not uid.startswith(f"E{episode}U") or item_id_number(uid, episode) is None for uid in ids
            ):
                raise PromptAuthoringTargetError("the final script has duplicate or malformed unit_id values")
            try:
                self._assert_reference_units_authorable(units, facts=facts)
            except DraftViolation as exc:
                rejection = self._unit_rejection(targets, exc)
                if rejection is None:
                    raise
                raise rejection from exc
            except UnitDurationOffTier as exc:
                rejection = self._duration_rejection(targets, exc)
                if rejection is None:
                    raise
                raise rejection from exc

        await asyncio.to_thread(preflight)
        written: set[str] = set()
        failures: dict[str, dict[str, str]] = {}
        round_targets = targets
        reason = ""
        conflict = "formal_revision_conflict: the final script changed, write-back stopped"
        caps_changed = "The video model configuration has changed; write-back stopped, start the authoring again"

        def require_current_capabilities(project: dict[str, Any]) -> None:
            if plan_capability_inputs(project) != capability_inputs:
                raise PromptAuthoringTargetError(caps_changed)

        def validate_response(
            selected: PromptAuthoringTargets, response: str
        ) -> tuple[dict[str, dict], dict[str, dict[str, str]]]:
            require_current_capabilities(self._load_project_json())
            return self._reference_response_units(selected, response, facts)

        try:
            for attempt in range(2):
                if await asyncio.to_thread(content_fingerprint, path) != formal_baseline:
                    reason = conflict
                    break
                require_current_capabilities(await asyncio.to_thread(self._load_project_json))
                prompt = self._build_reference_prompt_authoring_prompt(episode, round_targets, facts, instructions)
                if attempt:
                    feedback = [failures[uid] for uid in round_targets.ids]
                    prompt += "\n请修正以下单元：" + json.dumps(feedback, ensure_ascii=False)
                result = await self._generate_text(
                    TextGenerationRequest(
                        prompt=prompt,
                        response_schema=ReferenceAuthoringResponse,
                    ),
                    require_complete=True,
                )

                if await run_noninterruptible_async(self._fetch_video_request_facts()) != facts:
                    raise PromptAuthoringTargetError(caps_changed)
                accepted, round_failures = await run_noninterruptible_sync(
                    validate_response, round_targets, result.text
                )
                failures.update(round_failures)
                if not accepted and await run_noninterruptible_sync(content_fingerprint, path) != formal_baseline:
                    reason = conflict
                    break
                if accepted:
                    script, formal_baseline = await run_noninterruptible_sync(
                        self._commit_reference_units,
                        round_targets,
                        accepted,
                        filename,
                        formal_baseline,
                        episode,
                        require_current_capabilities,
                    )
                    written.update(accepted)
                    for uid in accepted:
                        failures.pop(uid, None)
                    round_targets = replace(round_targets, script=script)
                retry_entries = tuple(
                    entry
                    for entry in round_targets.entries
                    if (failure := round_failures.get(entry["unit_id"]))
                    and failure["code"] != "invalid_response"
                    and "abort_reason" not in failure
                )
                if not retry_entries:
                    break
                round_targets = replace(round_targets, entries=retry_entries)
        except ScriptWriteConflict:
            reason = conflict
        except Exception as exc:
            if not written:
                raise
            logger.warning("Prompt authoring follow-up run for episode %d stopped", episode, exc_info=True)
            reason = f"{type(exc).__name__}: {exc}"

        if reason:
            for uid in targets.ids:
                if uid not in written:
                    failure = failures.setdefault(
                        uid, {"unit_id": uid, "code": "formal_revision_conflict", "message": "not written"}
                    )
                    failure["abort_reason"] = reason
        for failure in failures.values():
            failure["message"] += "; retry by naming them in entry_ids (a rewrite needs the overwrite approved again), or edit with patch_episode_script"
        if written_ids is not None:
            written_ids[:] = [uid for uid in targets.ids if uid in written]
        remaining = [failures[uid] for uid in targets.ids if uid in failures]
        if failed_units is not None:
            failed_units[:] = remaining
        if not written:
            raise ReferenceAuthoringFailed(remaining)
        return path

    def _commit_reference_units(
        self,
        targets: PromptAuthoringTargets,
        accepted: dict[str, dict],
        filename: str,
        baseline: str | None,
        episode: int,
        check_project: Callable[[dict[str, Any]], None],
    ) -> tuple[dict, str]:
        script = dict(targets.script)
        script["video_units"] = [accepted.get(item["unit_id"], item) for item in targets.items]
        script["metadata"] = {
            **(script.get("metadata") or {}),
            "generator": self.generator.model if self.generator else "unknown",
        }
        self._save_script(script, filename, expected_fingerprint=baseline, project_update=check_project)
        self._quality_probe(script, episode)
        return script, content_fingerprint_of_data(script)

    def _reference_response_units(
        self, targets: PromptAuthoringTargets, response: str, facts: PlanningVideoFacts
    ) -> tuple[dict[str, dict], dict[str, dict[str, str]]]:
        try:
            data = json.loads(strip_json_code_fences(response))
        except ValueError:
            data = None
        rows = data.get("units") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return {}, {
                uid: {"unit_id": uid, "code": "invalid_response", "message": "the model did not return a unit list"}
                for uid in targets.ids
            }
        by_id: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("unit_id"), str):
                by_id[row["unit_id"]].append(row)
        candidates = []
        failures = {}
        for unit in targets.entries:
            uid = unit["unit_id"]
            matches = by_id[uid]
            try:
                if len(matches) != 1:
                    code = "duplicate_unit" if matches else "missing_unit"
                    raise DraftViolation("模型重复返回单元" if matches else "模型漏返单元", code=code)
                candidate = AuthoredReferenceUnit.model_validate(matches[0])
                candidates.append((unit, {**unit, "text": candidate.text}))
            except (ValidationError, DraftViolation) as exc:
                failures[uid] = {
                    "unit_id": uid,
                    "code": exc.code if isinstance(exc, DraftViolation) else "schema_invalid",
                    "message": str(exc),
                }
        project = self._load_project_json()
        hydrations = hydrate_reference_units(project, self.project_path, (merged for _, merged in candidates))
        accepted = {}
        for (unit, merged), hydration in zip(candidates, hydrations, strict=True):
            uid = unit["unit_id"]
            try:
                bucket = hydration.hydrated_generation_type
                caps = facts.require(bucket)
                label = f"unit {uid}"
                validate_unit_text(
                    label,
                    merged["text"],
                    project,
                    max_refs=self._resolve_max_refs(facts),
                    max_speakers=VoiceRenderSettings.from_request_facts(caps).planning_speaker_limit,
                    tolerated_speakers=dialogue_speakers(unit["text"]),
                )
                assert_dialogue_preserved(label, unit["text"], merged["text"])
                tiers = self._unit_duration_off_tier(unit["duration_seconds"], facts=facts, generation_type=bucket)
                if tiers is not None:
                    allowed_tiers = sorted(set(tiers))
                    raise DraftViolation(
                        f"{label} duration is not among the currently available durations {allowed_tiers}",
                        code="duration_off_tier",
                        label=label,
                        params={"label": label, "duration": unit["duration_seconds"], "tiers": allowed_tiers},
                    )
                merged.pop("pending_authoring", None)
                merged.pop("needs_replan", None)
                accepted[uid] = merged
            except VideoRequestFactsError as exc:
                failures[uid] = {
                    "unit_id": uid,
                    "code": exc.code,
                    "message": exc.failure.summary(),
                    "abort_reason": "video model capabilities are unavailable",
                }
            except DraftViolation as exc:
                failures[uid] = {
                    "unit_id": uid,
                    "code": exc.code,
                    "message": str(exc),
                }
                if exc.code == "speakers_over_limit" and not self._reference_dialogue_fits_a_bucket(unit, facts):
                    failures[uid]["abort_reason"] = "the original lines' speaker count and the unit duration cannot both meet the available video models' limits"
        return accepted, failures

    def _reference_dialogue_fits_a_bucket(self, unit: dict, facts: PlanningVideoFacts) -> bool:
        speaker_count = len(dialogue_speakers(unit["text"]))
        for bucket, capability in facts.by_bucket.items():
            if not isinstance(capability, VideoRequestFacts):
                continue
            limit = VoiceRenderSettings.from_request_facts(capability).planning_speaker_limit
            if (limit is None or speaker_count <= limit) and self._unit_duration_off_tier(
                unit["duration_seconds"], facts=facts, generation_type=bucket
            ) is None:
                return True
        return False

    def _parse_unit_texts(self, response_text: str, episode: int) -> ReferencePromptAuthoringFlatScript:
        text = strip_json_code_fences(response_text)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"JSON parse failed: {e}") from e
        # The missing/blank title fallback must come before validation: title is not written back, and the model omitting the whole
        # field on a non-constrained decoding channel shouldn't fail a paid expansion (same fallback as _parse_response).
        if isinstance(data, dict):
            raw_title = data.get("title")
            if not (isinstance(raw_title, str) and raw_title.strip()):
                data["title"] = episode_title(self.project_json, episode)
        try:
            return ReferencePromptAuthoringFlatScript.model_validate(data)
        except ValidationError as e:
            raise ValueError(f"prompt_authoring structure validation failed: {e}") from e

    async def _author_ad_reference_units(
        self,
        episode: int,
        filename: str,
        targets: PromptAuthoringTargets,
        *,
        formal_baseline: str | None,
        instructions: str | None,
    ) -> Path:
        """广告/短片参考生视频的提示词编写：按 brief、商品信息与前后单元写出待编写单元的正文。

        时长沿用单元现值（ad 单元编排时长不按供应商档位量化）；单元里已有的台词逐字保留。
        违约直接报错。
        """
        logger.info(
            "Writing prompts for episode %d (ad video_units, %d/%d units)...",
            episode,
            len(targets.entries),
            len(targets.items),
        )
        result = await self._generate_text(
            TextGenerationRequest(
                prompt=self._build_ad_reference_prompt_authoring_prompt(episode, targets, instructions),
                response_schema=ReferencePromptAuthoringFlatScript,
            )
        )
        flat = self._parse_unit_texts(result.text, episode)
        if len(flat.units) != len(targets.entries):
            raise ValueError(
                f"prompt authoring returned {len(flat.units)} units, "
                f"but {len(targets.entries)} units were to be authored"
            )
        authored: list[dict] = []
        problems: list[str] = []
        for unit, flat_unit in zip(targets.entries, flat.units, strict=True):
            label = f"unit {unit['unit_id']}"
            try:
                assert_dialogue_preserved(label, str(unit.get("text") or ""), flat_unit.text)
                validate_unit_text(label, flat_unit.text, self.project_json, max_refs=None)
            except DraftViolation as exc:
                # Same pass-through rule as ad whole-script generation: speaker-attribution problems are carried by the needs_replan flag and don't block persistence.
                blocking = [item for item in violation_items(exc) if item.code not in _AD_UNIT_REPLAN_CODES]
                if blocking:
                    problems.extend(str(item) for item in blocking)
                    continue
            authored.append({**unit, "text": flat_unit.text})
        if problems:
            raise ValueError("prompt authoring returned invalid unit text: " + "; ".join(problems))
        script_data = self._authored_script(episode, targets, authored)
        output_path = await run_sync_transaction(
            self._save_script,
            script_data,
            filename,
            validate=True,
            expected_fingerprint=formal_baseline,
        )
        self._quality_probe(script_data, episode)
        logger.info("Script saved to %s", output_path)
        return output_path

    def _ad_prompt_common(self, episode: int, instructions: str | None) -> dict[str, Any]:
        """Persistent input slots shared by both ad prompts (whole-script generation and prompt authoring), same source as the artifact basis."""
        direct_inputs = project_ad_episode_script_inputs(episode, project=self.project_json)
        return {
            "project_overview": cast(dict[str, Any], direct_inputs["overview"]),
            "style": direct_inputs["style"],
            "style_description": direct_inputs["style_description"],
            "characters": cast(dict[str, Any], direct_inputs["characters"]),
            "scenes": cast(dict[str, Any], direct_inputs["scenes"]),
            "props": cast(dict[str, Any], direct_inputs["props"]),
            "products": cast(dict[str, Any], direct_inputs["products"]),
            "brief": direct_inputs["brief"],
            "episode": direct_inputs["episode"],
            "aspect_ratio": direct_inputs["aspect_ratio"],
            "target_language": direct_inputs["target_language"],
            "instructions": instructions,
        }

    def _build_ad_shot_prompt_authoring_prompt(
        self, episode: int, targets: PromptAuthoringTargets, instructions: str | None
    ) -> str:
        return build_ad_shot_prompt_authoring_prompt(
            **self._ad_prompt_common(episode, instructions),
            shots=[item for item in targets.items if isinstance(item, dict)],
            target_ids=targets.ids,
        )

    def _build_ad_reference_prompt_authoring_prompt(
        self, episode: int, targets: PromptAuthoringTargets, instructions: str | None
    ) -> str:
        return build_ad_reference_prompt_authoring_prompt(
            **self._ad_prompt_common(episode, instructions),
            units=[item for item in targets.items if isinstance(item, dict)],
            target_ids=targets.ids,
        )

    def _parse_response(self, response_text: str, episode: int) -> dict:
        """
        Parse and validate the TextBackend response

        Args:
            response_text: JSON text returned by the API
            episode: episode number

        Returns:
            validated script data dict


        Args:

        Returns:
        """
        text = strip_json_code_fences(response_text)

        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"JSON parse failed: {e}") from e
        if not isinstance(data, dict):
            raise ValueError(f"JSON top level must be an object, got {type(data).__name__}")

        # Missing/blank title fallback: on non-constrained decoding channels the model may omit the whole field. title is display only and
        # user-editable, not worth failing a whole-episode generation for; same fallback as _merge_narration_visual.
        title = data.get("title")
        if not (isinstance(title, str) and title.strip()):
            data["title"] = episode_title(self.project_json, episode)

        # The validation model determines the skeleton kind via canonical resolution (storyboard mode per content mode, reference-to-video uniformly video_units);
        # the kind->model mapping lives here (models are upper-layer dependencies, not in the narrow SKELETONS table).
        kind = resolve_declared_kind(self.content_mode, self.generation_mode)
        schema = _KIND_PARSE_SCHEMA[kind]
        try:
            parsed = schema.model_validate(data).model_dump()
        except ValidationError as e:
            logger.warning("Data validation warning: %s", e)
            return data
        # The script model doesn't take this episode's new assets; they come back with the output and are taken and resolved by the caller.
        if NEW_ASSETS_FIELD in data:
            parsed[NEW_ASSETS_FIELD] = data[NEW_ASSETS_FIELD]
        return parsed

    def _resolve_ad_new_assets(self, raw_items: object) -> NewAssetResolution:
        """Resolve the new assets brought out by whole-script generation against the current project; an unresolvable handling decision is a violation."""
        try:
            return resolve_new_assets(self.project_json, raw_items)
        except NewAssetsError as exc:
            raise AdScriptRejected([problem.message for problem in exc.problems]) from exc

    def _parse_ad_storyboard_response(self, response_text: str, episode: int) -> tuple[dict, NewAssetResolution]:
        """Parse the output of ad/short storyboard whole-script generation: the script and the handling decisions for this run's new assets.

        The episode title comes from the episode ledger (may be empty); the title the model gives is not adopted.
        """
        try:
            data = self._parse_response(response_text, episode)
        except ValueError as exc:
            raise AdScriptRejected([str(exc)]) from exc
        data["title"] = episode_title(self.project_json, episode)
        raw_new_assets = data.pop(NEW_ASSETS_FIELD, None)
        return data, self._resolve_ad_new_assets(raw_new_assets)

    def _parse_ad_reference_response(self, response_text: str, episode: int) -> tuple[dict, NewAssetResolution]:
        """Mechanically lift the flat LLM output of ad/short reference-to-video into self-contained ``video_units`` and resolve this run's new assets.

        with the new items. Speaker-attribution problems are carried by ``needs_replan``; other violations are collected and
        rejected together. The episode title comes from the episode ledger (may be empty); the model's title is not adopted.
        """
        text = strip_json_code_fences(response_text)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AdScriptRejected([f"ad reference script: JSON parse failed: {exc}"]) from exc
        try:
            flat = AdReferenceFlatScript.model_validate(data)
        except ValidationError as exc:
            raise AdScriptRejected([f"ad reference script: structure validation failed: {exc}"]) from exc
        raw_new_assets = [item.model_dump() for item in flat.new_assets]
        planning = planning_project(self.project_json, raw_new_assets)
        problems: list[str] = []
        for ordinal, source in enumerate(flat.units, start=1):
            try:
                validate_unit_text(f"unit E{episode}U{ordinal}", source.text, planning, max_refs=None)
            except DraftViolation as exc:
                problems.extend(str(item) for item in violation_items(exc) if item.code not in _AD_UNIT_REPLAN_CODES)
        new_assets = self._resolve_ad_new_assets(raw_new_assets)
        if problems:
            raise AdScriptRejected(problems)

        units: list[dict] = []
        for ordinal, source in enumerate(flat.units, start=1):
            unit: dict = {
                "unit_id": f"E{episode}U{ordinal}",
                "text": source.text,
                "duration_seconds": source.duration_seconds,
                "note": None,
                "generated_assets": {},
            }
            units.append(unit)

        script = ReferenceVideoScript.model_validate(
            {
                "title": episode_title(self.project_json, episode),
                "content_mode": "ad",
                "video_units": units,
            }
        ).model_dump()
        return script, new_assets

    def _add_metadata(
        self,
        script_data: dict,
        episode: int,
        *,
        reference_unit_durations: dict[str, int] | None = None,
        facts: PlanningVideoFacts | None = None,
    ) -> dict:
        """
        Add script metadata

        Args:
            script_data: script data
            episode: episode number
            reference_unit_durations: for the reference_video path, mechanically overrides the LLM-output unit durations by
                unit_id (after rewriting) -- the raw values confirmed in script_plan, not snapped to options; options are
                recomputed per unit below, see the comment where it's built in ``generate``
            facts: video request facts for taking effective options per unit; required when ``reference_unit_durations``
                is given, option validation is not skipped

        Returns:
            script data with metadata added


        Args:

        Returns:
        """
        gen_mode = self.generation_mode
        rewritten_output_ids = prepare_script_entries(script_data, project=self.project_json, episode=episode)

        if reference_unit_durations is not None:
            # Durations are only overridden when the unit_id set exactly matches script_plan: the LLM omitting a confirmed unit or
            # outputting unit_ids foreign to script_plan both mean the output is detached from the script_plan base, which overriding
            # durations can't hide -- same fail-loud rule as the shot visual layer write-back (_merge_visual_layer).
            dupes = sorted(uid for uid, count in Counter(rewritten_output_ids).items() if count > 1)
            if dupes:
                raise ValueError(f"reference_video output has duplicate unit_id: {dupes}")
            missing = sorted(set(reference_unit_durations) - set(rewritten_output_ids))
            if missing:
                raise ValueError(f"reference_video output is missing unit_id confirmed in script_plan: {missing}")
            unknown = sorted(set(rewritten_output_ids) - set(reference_unit_durations))
            if unknown:
                raise ValueError(f"reference_video output contains unknown unit_id outside script_plan: {unknown}")

            raw_rewrite_items, id_field, _kind = resolve_kind_items(
                script_data, kind=resolve_declared_kind(self.content_mode, gen_mode)
            )
            authored = [
                s
                for s in (raw_rewrite_items if isinstance(raw_rewrite_items, list) else [])
                if isinstance(s, dict) and id_field in s
            ]
            if facts is None:
                raise ValueError("reference_video duration tier check requires video request facts")
            # is decided by the LLM in the prompt_authoring output and may differ from script_plan; the bucket is judged by the
            # reference images available for that text right now, same criterion as the content review panel and execution, each reading its bucket's video request facts.
            for s, hydration in zip(authored, self._hydrate_reference_units(authored), strict=True):
                target_duration = reference_unit_durations[s[id_field]]
                bucket = hydration.hydrated_generation_type
                try:
                    facts.require(bucket)
                except VideoRequestFactsError as exc:
                    # A video model config problem rather than a text violation: state the reason and way out per problem code; the Web view localizes per problem code.
                    params: dict[str, Any] = exc.params
                    raise DraftViolation(
                        f"unit {s[id_field]}: {translate(exc.code, **params)} ({exc.failure.summary()})",
                        code=exc.code,
                        label=f"unit {s[id_field]}",
                        item_id=str(s[id_field]),
                        params=params,
                    ) from exc
                unit_tiers = self._unit_duration_off_tier(target_duration, facts=facts, generation_type=bucket)
                if unit_tiers is not None:
                    # Effective options narrowed to exclude the confirmed value: don't silently snap and rewrite -- the duration/cost the user
                    # approved must not be persisted as a value never seen. Raise a content violation (rather than a bare ValueError) so the
                    # reference path stores this paid output as an invalid draft: the cause is usually that this generation added/removed an
                    # `@` reference for this unit, fixable by editing the reference in the draft text, not by discarding and re-rolling.
                    raise DraftViolation(
                        f"unit {s[id_field]} confirmed duration {target_duration}s is not among the currently available durations "
                        f"{sorted(set(unit_tiers))}; usually this generation added or removed references for the unit, "
                        "so adjust the `@` references in the unit text to return to that duration; if the references "
                        "are meant to be this way, the model capabilities have changed and the episode script_plan must be re-split",
                        code="duration_off_tier",
                        label=f"unit {s[id_field]}",
                        item_id=str(s[id_field]),
                        params={
                            "label": f"unit {s[id_field]}",
                            "duration": target_duration,
                            "tiers": sorted(set(unit_tiers)),
                        },
                    )
                if s.get("duration_seconds") != target_duration:
                    logger.warning(
                        "unit %s duration differs from the confirmed script_plan value (LLM output %s, overwritten with the confirmed value %s)",
                        s[id_field],
                        s.get("duration_seconds"),
                        target_duration,
                    )
                s["duration_seconds"] = target_duration
        return finish_script_document(
            script_data,
            project=self.project_json,
            episode=episode,
            generator=self.generator.model if self.generator else "unknown",
        )

    def _quality_probe(self, script_data: dict, episode: int) -> None:
        """Lightweight quality probe after persistence: log only, no blocking, no retry.

        Counts extremely short samples (scene/action/shot text character count below threshold), flagging "content too short"
        risk. Thresholds only catch "clearly abnormal"; normal complete descriptions should be far above them. Outer
        try/except fallback: when _parse_response returns a raw dict after validation failure and nested field types don't
        match the schema (e.g. image_prompt is a string), the probe only warns and doesn't block generate.
        """
        try:
            short_ids: list[str] = []

            # The skeleton is discriminated via canonical resolution; the entry array and id field come from resolve_kind_items (same as the _add_metadata
            # id rewrite). Too-short samples of video_units sit in the unit text, a different data shape from the image_prompt/video_prompt
            # probes of narration/drama/ad flat entries -- structural branches distinguish explicitly by kind, not by skeleton dispatch.
            kind = resolve_declared_kind(self.content_mode, self.generation_mode)
            raw_items, id_key, _kind = resolve_kind_items(script_data, kind=kind)
            # In a raw dict saved in degraded mode, arrays may be non-list dirty values; `... or []` doesn't stop truthy scalars,
            # and the isinstance guard avoids the `for` iteration crashing (the outer try/except would swallow it but wrongly skip the whole probe).
            items = raw_items if isinstance(raw_items, list) else []
            if kind == "video_units":
                for u in items:
                    if not isinstance(u, dict):
                        continue
                    uid = str(u.get(id_key) or "?")
                    if len(str(u.get("text") or "")) < _QUALITY_PROBE_UNIT_TEXT_MIN_LEN:
                        short_ids.append(uid)
            else:
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    iid = str(item.get(id_key) or "?")
                    img_p = item.get("image_prompt")
                    vid_p = item.get("video_prompt")
                    img_p = img_p if isinstance(img_p, dict) else {}
                    vid_p = vid_p if isinstance(vid_p, dict) else {}
                    scene = str(img_p.get("scene") or "")
                    action = str(vid_p.get("action") or "")
                    if len(scene) < _QUALITY_PROBE_SCENE_MIN_LEN or len(action) < _QUALITY_PROBE_ACTION_MIN_LEN:
                        short_ids.append(iid)

            if short_ids:
                logger.warning(
                    "episode %d quality probe: short=%s",
                    episode,
                    sorted(set(short_ids)),
                )

            # Observe ad total duration deviation: the script total should be close to target_duration, but quantization error of the
            # provider duration enum makes an exact hit unrealistic. WARN only, no blocking/retry/frontend push.
            if self.content_mode == "ad":
                target = self.project_json.get("target_duration")
                if isinstance(target, int) and not isinstance(target, bool) and target > 0:
                    total = script_duration_total(kind, items)
                    delta_ratio = abs(total - target) / target
                    if delta_ratio > AD_TARGET_DURATION_DRIFT_THRESHOLD:
                        logger.warning(
                            "episode %d target_duration drift: target=%d actual=%d delta=%.1f%%",
                            episode,
                            target,
                            total,
                            delta_ratio * 100,
                        )
        except Exception as exc:
            logger.warning("episode %d quality probe skipped due to unexpected data shape: %s", episode, exc)
