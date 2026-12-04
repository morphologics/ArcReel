"""
Data validation tools

Validates the structural integrity and reference consistency of project.json and episode JSON.

The errors / warnings produced are locale-neutral ``ValidationMessage`` (key + params), rendered at each consuming
boundary: the archive router renders in the request language, the Agent and CLI use the default language.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Container, Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from pydantic import ValidationError

from arcreel_market_core.validation_messages import MessageJoin, MessagePart, MessageRef, ValidationMessage
from lib.agent.profile_manifest import VALID_CONTENT_MODES as _VALID_CONTENT_MODES
from lib.episode.episode_ledger import (
    LEDGER_STATUSES,
    EpisodeOutline,
    SourceRange,
    parse_positive_episode_num,
)
from lib.episode.episode_sources import (
    SOURCE_ORIGIN_FIELD,
    SOURCE_ORIGINS,
    WHOLE_SOURCE_FILES_KEY,
    SourceOrigin,
    is_whole_source_file_path,
)
from lib.episode.episode_target_duration import (
    EPISODE_TARGET_DURATION_FIELD,
    MAX_EPISODE_TARGET_DURATION,
    MIN_EPISODE_TARGET_DURATION,
    is_valid_episode_target_duration,
)
from lib.episode.source_kinds import SOURCE_KIND_FIELD, SOURCE_KINDS, is_source_kind
from lib.infra.json_io import load_json_or_none
from lib.infra.path_safety import PathTraversalError, safe_join
from lib.infra.validation_messages import ValidationResult
from lib.project.asset_types import (
    ASSET_SPECS,
    DERIVATIVES_FIELD,
    asset_name_comparison_key,
    project_asset_name_conflicts,
)
from lib.project.project_manager import VALID_GENERATION_MODES as _VALID_GENERATION_MODES
from lib.project.project_migrations.backups import is_versioned_backup_name
from lib.references.reference_catalog import ReferenceCatalog, build_reference_catalog
from lib.script.script_models import (
    AD_TARGET_DURATION_DRIFT_THRESHOLD,
    REFERENCE_UNIT_DURATION_RANGE,
    ad_script_total_duration,
    resolve_content_mode,
)
from lib.script.script_skeleton import (
    STORYBOARD_ITEM_ID_PATTERN,
    SkeletonRouteMismatchError,
    ensure_route_skeleton,
    resolve_declared_kind,
    resolve_script_kind,
)
from lib.speech.speech_rate import (
    MAX_SPEECH_RATE_UPS,
    MIN_SPEECH_RATE_UPS,
    SPEECH_RATE_FIELD,
    estimate_spoken_seconds,
    is_valid_speech_rate,
    project_speech_rate_override,
)

__all__ = [
    "DataValidator",
    "validate_episode",
    "validate_project",
]

#: One-sided upper-bound tolerance (ratio) of a drama shot's speech volume (dialogue lines + voiceover) against the
#: shot duration. Speech-rate estimation (single source of truth ``lib.speech.speech_rate``) is approximate; a 20%
#: margin warns only when the speech clearly exceeds the visual duration (long dialogue stuffed into fixed seconds
#: can't be finished / speech rate abnormally fast). One-sided upper bound: only warns "can't finish", ignores "too
#: little speech" -- duration is driven by visuals, pauses are legitimate, and this constraint doesn't rewrite it in
#: reverse. Consumed only by DataValidator; same order of magnitude and same "warn only, don't block" semantics as the
#: ad total-duration drift threshold.
DRAMA_SPEECH_OVERFLOW_TOLERANCE = 0.20

logger = logging.getLogger(__name__)


def _m(key: str, **params: Any) -> ValidationMessage:
    """Build one validation message (key + params); no language rendering at the point of production."""
    return ValidationMessage(key, params)


def _asset(asset_type: str) -> MessageRef:
    """Nested translation key for asset category nouns, reusing the single ``asset_type_*`` vocabulary."""
    return MessageRef(f"asset_type_{asset_type}")


def _allowed(values: Iterable[str]) -> str:
    """Stable text of the list of allowed values. Substituting a set directly would go through ``repr``, and with string
    hash randomization the order varies per process.
    """
    return ", ".join(sorted(values))


def _pydantic_error_summary(exc: ValidationError) -> MessageJoin:
    """Compress a ValidationError into ``field: reason`` summary fragments, for embedding in the errors list.

    Custom validators raise failure reasons as translation keys (see ``lib.episode.episode_ledger``); these are
    restored here to ``MessageRef`` so the reason follows the request language; Pydantic's built-in errors have no
    translatable structure and are merged in as-is.
    """
    parts: list[MessagePart] = []
    for err in exc.errors():
        location = ".".join(str(part) for part in err["loc"]) or "<root>"
        reason = _custom_error_key(err)
        if reason:
            parts.append(MessageJoin((f"{location}: ", MessageRef(reason)), separator=""))
        else:
            parts.append(f"{location}: {err['msg']}")
    return MessageJoin(tuple(parts))


def _custom_error_key(err: Mapping[str, Any]) -> str | None:
    """Translation key raised by a custom validator; None for built-in errors or unregistered texts."""
    if err.get("type") != "value_error":
        return None
    candidate = str(err.get("ctx", {}).get("error", ""))
    return candidate if candidate.startswith("val_") else None


def _is_parseable_iso_timestamp(value: str) -> bool:
    """Check that the string can be parsed as an ISO8601 point in time, not just "is a string".

    The frontend ``computeVoiceLegacyNotice`` parses such fields with ``new Date(iso).getTime()`` for time comparison;
    a parse failure yields ``NaN`` -- comparisons involving NaN are always false, making the banner silently stop
    working instead of erroring, which is subtler than a wrong field type, so the value itself must be validated too.
    """
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _validate_source_kind(item: Mapping[str, Any], prefix: str, errors: list[ValidationMessage]) -> None:
    """The source file type may be missing (read as novel); only invalid values (such as ``screen_play``) are blocked."""
    value = item.get(SOURCE_KIND_FIELD)
    if value is not None and not is_source_kind(value):
        errors.append(_m("val_source_kind_invalid", prefix=prefix, value=value, allowed=", ".join(SOURCE_KINDS)))


class DataValidator:
    """Data validator"""

    # content_mode strictly expresses only the "content type"; the "video source" dimension is expressed by the
    # project-level generation_mode field. The source of truth for the allowed set is lib.agent.profile_manifest, so the
    # two enums don't drift apart.
    VALID_CONTENT_MODES: ClassVar[set[str]] = set(_VALID_CONTENT_MODES)
    # Allowed set of generation modes (storyboard / reference_video); the source of truth is
    # lib.project.project_manager (the creating writer), so the two enums don't drift apart. Required: existing projects
    # get an explicit value back-filled by the v4->v5 migration; missing is invalid.
    VALID_GENERATION_MODES: ClassVar[set[str]] = set(_VALID_GENERATION_MODES)
    # Structural plausibility range of reference-to-video unit durations; same source of truth as above (option
    # membership checks depend on runtime model capabilities and aren't done at the archive layer).
    VALID_UNIT_DURATION_RANGE = REFERENCE_UNIT_DURATION_RANGE
    ID_PATTERN = STORYBOARD_ITEM_ID_PATTERN
    EXTERNAL_URI_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
    ALLOWED_ROOT_ENTRIES: ClassVar[set[str]] = {
        "project.json",
        "style_reference.png",
        "style_reference.jpg",
        "style_reference.jpeg",
        "style_reference.webp",
        "source",
        "scripts",
        "drafts",
        "edit_timelines",
        "characters",
        "scenes",
        "props",
        "products",
        "reference_videos",
        "storyboards",
        "end_frames",
        "videos",
        "audio",
        "subtitles",
        "presentations",
        "thumbnails",
        "output",
        "versions",
        "grids",
        "auditions",   # YouReel G27
        "bgm",
        "renders",
    }

    def __init__(self, projects_dir: str | Path | None = None):
        """
        Initialize the validator

        Args:
            projects_dir: projects directory; defaults to the projects directory of the current data-root layout.


        Args:
        """
        if projects_dir is None:
            from lib.infra.data_root_layout import DataRootLayout

            self.projects_dir = DataRootLayout.current().projects_dir
        else:
            self.projects_dir = Path(projects_dir)

    @staticmethod
    def _is_hidden_path(path: Path) -> bool:
        return any(part.startswith(".") or part == "__MACOSX" for part in path.parts)

    def _resolve_existing_path(
        self,
        project_dir: Path,
        raw_path: str,
        *,
        default_dir: str | None = None,
        missing_ok: bool = False,
        confine_to_default_dir: bool = False,
    ) -> tuple[str | None, tuple[str, dict[str, Any]] | None]:
        """Return ``(relative path, failure reason)``; the failure reason is ``(key, params)``, and ``field`` is filled in by
        the caller.
        """
        normalized = str(raw_path).strip().replace("\\", "/")
        if not normalized:
            return None, ("val_path_empty", {})

        candidate_paths = [Path(normalized)]
        if default_dir and len(candidate_paths[0].parts) == 1:
            candidate_paths.append(Path(default_dir) / candidate_paths[0])

        confine_root = (
            safe_join(project_dir, default_dir, allow_base=True) if confine_to_default_dir and default_dir else None
        )

        seen: set[str] = set()
        saw_out_of_confine = False
        for candidate in candidate_paths:
            candidate_key = candidate.as_posix()
            if candidate_key in seen:
                continue
            seen.add(candidate_key)

            try:
                resolved = safe_join(project_dir, candidate)
            except PathTraversalError:
                return None, ("val_path_traversal", {"path": normalized})

            if confine_root is not None:
                try:
                    resolved.relative_to(confine_root)
                except ValueError:
                    saw_out_of_confine = True
                    continue

            if resolved.is_file():
                return candidate.as_posix(), None

        if saw_out_of_confine:
            return None, ("val_path_outside_dir", {"dir": default_dir, "path": normalized})
        if missing_ok:
            return None, None
        return None, ("val_path_missing", {"path": normalized})

    def _validate_local_reference(
        self,
        project_dir: Path,
        value: Any,
        errors: list[ValidationMessage],
        field_name: str,
        *,
        default_dir: str | None = None,
        allow_external: bool = False,
        missing_ok: bool = False,
        confine_to_default_dir: bool = False,
    ) -> str | None:
        if value in (None, ""):
            return None
        if not isinstance(value, str):
            errors.append(_m("val_field_must_be_string", field=field_name))
            return None

        raw_value = value.strip()
        if not raw_value:
            return None

        if self.EXTERNAL_URI_PATTERN.match(raw_value):
            if allow_external:
                return raw_value
            errors.append(_m("val_path_must_be_relative", field=field_name, path=raw_value))
            return None

        resolved_path, error = self._resolve_existing_path(
            project_dir,
            raw_value,
            default_dir=default_dir,
            missing_ok=missing_ok,
            confine_to_default_dir=confine_to_default_dir,
        )
        if error:
            key, params = error
            errors.append(ValidationMessage(key, {**params, "field": field_name}))
        return resolved_path

    @staticmethod
    def _validate_episode_ledger_fields(episode: dict[str, Any], prefix: str, errors: list[ValidationMessage]) -> None:
        """Shape validation of episode ledger fields (all may be missing = the episode has no position record); the shape's
        source of truth reuses the lib.episode.episode_ledger model.

        ``ledger_status`` is only type-checked: it is an advisory consumption state; the position truth is in
        ``source_range``. Values outside the current status set are tolerated as "no status" without error -- existing
        project.json files may hold now-obsolete status values written by older versions, and declaring whole old projects
        corrupt for that isn't worth it.
        """
        ledger_status = episode.get("ledger_status")
        if ledger_status is not None and not isinstance(ledger_status, str):
            errors.append(_m("val_ledger_status_type", prefix=prefix, value=repr(ledger_status)))
        elif isinstance(ledger_status, str) and ledger_status not in LEDGER_STATUSES:
            logger.debug("%s: ledger_status value %r is not in the current status set, treating it as no status", prefix, ledger_status)

        source_origin = episode.get(SOURCE_ORIGIN_FIELD)
        if source_origin is not None and source_origin not in SOURCE_ORIGINS:
            errors.append(
                _m(
                    "val_source_origin_invalid",
                    prefix=prefix,
                    value=source_origin,
                    allowed=", ".join(SOURCE_ORIGINS),
                )
            )

        _validate_source_kind(episode, prefix, errors)

        source_range = episode.get("source_range")
        if source_range is not None and source_origin in (SourceOrigin.OWN.value, SourceOrigin.NONE.value):
            errors.append(_m("val_source_range_requires_whole_source", prefix=prefix))
        if source_range is not None:
            try:
                SourceRange.model_validate(source_range)
            except ValidationError as exc:
                errors.append(
                    _m("val_field_invalid", field=f"{prefix}: source_range", detail=_pydantic_error_summary(exc))
                )

        hook = episode.get("hook")
        if hook is not None and not isinstance(hook, str):
            errors.append(_m("val_field_must_be_string", field=f"{prefix}: hook"))

        outline = episode.get("outline")
        if outline is not None:
            try:
                EpisodeOutline.model_validate(outline)
            except ValidationError as exc:
                errors.append(_m("val_field_invalid", field=f"{prefix}: outline", detail=_pydantic_error_summary(exc)))

    @staticmethod
    def _validate_ad_project_fields(
        project: dict[str, Any],
        content_mode: Any,
        errors: list[ValidationMessage],
    ) -> None:
        """Fields specific to ad/short projects and the always-single-episode constraint.

        target_duration / brief are held only by ad projects; ad projects don't hold default_duration (shots are planned
        one by one against the target total duration budget, a per-shot preference is meaningless) or
        episode_target_duration (the whole episode's volume is already expressed by the target_duration budget; two
        coexisting total-amount bases would compete), and episodes is always a single entry for episode 1.
        """
        if content_mode != "ad":
            if project.get("target_duration") is not None:
                errors.append(_m("val_ad_only_field", field="target_duration"))
            if project.get("brief") is not None:
                errors.append(_m("val_ad_only_field", field="brief"))
            return

        target_duration = project.get("target_duration")
        if target_duration is None:
            errors.append(_m("val_ad_missing_target_duration"))
        elif not isinstance(target_duration, int) or isinstance(target_duration, bool) or target_duration <= 0:
            errors.append(_m("val_ad_target_duration_invalid", value=repr(target_duration)))

        brief = project.get("brief")
        if brief is not None and not isinstance(brief, str):
            errors.append(_m("val_field_must_be_string", field="brief"))

        if project.get("default_duration") is not None:
            errors.append(_m("val_ad_no_default_duration"))

        if project.get(EPISODE_TARGET_DURATION_FIELD) is not None:
            errors.append(_m("val_ad_no_episode_target_duration"))

        if project.get("grid_storyboard") is True:
            errors.append(_m("val_ad_no_grid_storyboard"))

        episodes = project.get("episodes")
        if not isinstance(episodes, list) or (
            len(episodes) != 1 or not isinstance(episodes[0], dict) or episodes[0].get("episode") != 1
        ):
            errors.append(_m("val_ad_episodes_single"))

    def _validate_project_payload(
        self,
        project: dict[str, Any],
        errors: list[ValidationMessage],
        warnings: list[ValidationMessage],
    ) -> None:
        if "title" not in project:
            errors.append(_m("val_missing_field", field="title"))
        elif not isinstance(project["title"], str):
            errors.append(_m("val_field_type_string", field="title"))

        content_mode = project.get("content_mode")
        if not content_mode:
            errors.append(_m("val_missing_field", field="content_mode"))
        elif not isinstance(content_mode, str) or content_mode not in self.VALID_CONTENT_MODES:
            errors.append(
                _m("val_content_mode_invalid", value=content_mode, allowed=_allowed(self.VALID_CONTENT_MODES))
            )

        # Generation mode is a required binary: existing projects get an explicit value back-filled by the v4->v5 migration
        # (including grid re-encoding); there are no default semantics
        generation_mode = project.get("generation_mode")
        if not generation_mode:
            errors.append(_m("val_missing_field", field="generation_mode"))
        elif not isinstance(generation_mode, str) or generation_mode not in self.VALID_GENERATION_MODES:
            errors.append(
                _m("val_generation_mode_invalid", value=generation_mode, allowed=_allowed(self.VALID_GENERATION_MODES))
            )

        grid_storyboard = project.get("grid_storyboard")
        if grid_storyboard is not None and not isinstance(grid_storyboard, bool):
            errors.append(_m("val_field_type_bool", field="grid_storyboard"))

        # Project-level speech rate override (reading units / second): optional; when absent it falls back to the language
        # default; when present it must be within the hard range.
        speech_rate = project.get(SPEECH_RATE_FIELD)
        if speech_rate is not None:
            if isinstance(speech_rate, bool) or not isinstance(speech_rate, (int, float)):
                errors.append(_m("val_field_type_number", field=SPEECH_RATE_FIELD))
            elif not is_valid_speech_rate(speech_rate):
                errors.append(
                    _m(
                        "val_field_out_of_range",
                        field=SPEECH_RATE_FIELD,
                        value=speech_rate,
                        min=MIN_SPEECH_RATE_UPS,
                        max=MAX_SPEECH_RATE_UPS,
                    )
                )

        # Per-episode target duration (seconds): optional; absent means no target set; when present it must be an integer
        # number of seconds within the hard range. Same shape as SPEECH_RATE_FIELD, only the unit is integer -- float seconds
        # are reported as a type error, not silently rounded.
        episode_target_duration = project.get(EPISODE_TARGET_DURATION_FIELD)
        if episode_target_duration is not None:
            if isinstance(episode_target_duration, bool) or not isinstance(episode_target_duration, int):
                errors.append(_m("val_field_type_integer", field=EPISODE_TARGET_DURATION_FIELD))
            elif not is_valid_episode_target_duration(episode_target_duration):
                errors.append(
                    _m(
                        "val_field_out_of_range",
                        field=EPISODE_TARGET_DURATION_FIELD,
                        value=episode_target_duration,
                        min=MIN_EPISODE_TARGET_DURATION,
                        max=MAX_EPISODE_TARGET_DURATION,
                    )
                )

        self._validate_ad_project_fields(project, content_mode, errors)

        # Style isn't required: both missing and empty string are valid states (no style chosen, custom style image). When
        # present it must be a string; explicit null isn't allowed either: the v13->v14 migration keeps non-string values
        # as-is for this to report, and artifact planning would throw on them. When a style template is selected, style must
        # be the expanded snapshot (ADR 0023); an empty snapshot would make the generation side drop the chosen style; an
        # empty-string template id is equivalent to null (the create API decides whether to expand the template by
        # truthiness).
        style = project.get("style")
        style_template_id = project.get("style_template_id")
        if style_template_id is not None and not isinstance(style_template_id, str):
            errors.append(_m("val_field_type_string", field="style_template_id"))
            style_template_id = None
        if "style" in project and not isinstance(style, str):
            errors.append(_m("val_field_type_string", field="style"))
        elif style_template_id and not (style or "").strip():
            errors.append(_m("val_missing_field", field="style"))

        episodes = project.get("episodes", [])
        if not isinstance(episodes, list):
            errors.append(_m("val_field_must_be_array", field="episodes"))
        else:
            for index, episode in enumerate(episodes):
                prefix = f"episodes[{index}]"
                if not isinstance(episode, dict):
                    errors.append(_m("val_item_format_object", prefix=prefix))
                    continue

                episode_num = episode.get("episode")
                if not isinstance(episode_num, int) or isinstance(episode_num, bool):
                    errors.append(_m("val_episode_missing_num_at", prefix=prefix))
                # title may be an empty string: writers (script sync / orphan entry registration) write "" when the title is unknown,
                # to be named later by the user or the Agent
                if not isinstance(episode.get("title"), str):
                    errors.append(_m("val_episode_missing_title_at", prefix=prefix))

                script_file = episode.get("script_file")
                if not script_file:
                    errors.append(_m("val_missing_field_at", prefix=prefix, field="script_file"))
                elif not isinstance(script_file, str):
                    errors.append(_m("val_field_must_be_string", field=f"{prefix}: script_file"))

                self._validate_episode_ledger_fields(episode, prefix, errors)

        whole_source = project.get(WHOLE_SOURCE_FILES_KEY)
        if whole_source is not None:
            if not isinstance(whole_source, list):
                errors.append(_m("val_field_must_be_array", field=WHOLE_SOURCE_FILES_KEY))
            else:
                for index, item in enumerate(whole_source):
                    if not isinstance(item, dict) or not is_whole_source_file_path(item.get("source_file")):
                        errors.append(_m("val_whole_source_file_invalid", index=index))
                    else:
                        _validate_source_kind(item, f"{WHOLE_SOURCE_FILES_KEY}[{index}]", errors)

        for first, duplicate in project_asset_name_conflicts(project):
            errors.append(
                _m(
                    "val_asset_name_duplicate",
                    first_type=_asset(first.asset_type),
                    first_name=first.name,
                    duplicate_type=_asset(duplicate.asset_type),
                    duplicate_name=duplicate.name,
                )
            )

        characters = project.get("characters", {})
        if isinstance(characters, dict):
            char_spec = ASSET_SPECS["character"]
            char_extra_fields = char_spec.extra_string_fields
            for char_name, char_data in characters.items():
                if not isinstance(char_data, dict):
                    errors.append(_m("val_asset_format_object", asset_type=_asset("character"), name=char_name))
                    continue
                self._validate_asset_description(char_data, "character", char_name, errors)
                for field_name in char_extra_fields:
                    # extra_string_fields declared by the spec (voice_style / reference_image etc.), if present, must be strings (may be
                    # empty), otherwise downstream consumers (e.g. joining reference_image as a path) crash at runtime. None counts as
                    # "not set" and passes; non-str types fail loudly.
                    val = char_data.get(field_name)
                    if val is not None and not isinstance(val, str):
                        errors.append(
                            _m(
                                "val_asset_field_must_be_string",
                                asset_type=_asset("character"),
                                name=char_name,
                                field=field_name,
                                actual=type(val).__name__,
                            )
                        )
                    elif field_name == "voice_notice_dismissed_at" and val and not _is_parseable_iso_timestamp(val):
                        errors.append(
                            _m(
                                "val_asset_field_bad_timestamp",
                                asset_type=_asset("character"),
                                name=char_name,
                                field=field_name,
                                value=repr(val),
                            )
                        )
                # voice_updated_at isn't in extra_string_fields (a system-only stamp field, deliberately not open to generic PATCH
                # overwrites), but its type and value still need validating: if an externally edited/imported project.json writes it
                # as a non-string or unparseable string, the date parsing in the frontend's computeVoiceLegacyNotice silently yields
                # NaN.
                voice_updated_at = char_data.get("voice_updated_at")
                if voice_updated_at is not None and not isinstance(voice_updated_at, str):
                    errors.append(
                        _m(
                            "val_asset_field_must_be_string",
                            asset_type=_asset("character"),
                            name=char_name,
                            field="voice_updated_at",
                            actual=type(voice_updated_at).__name__,
                        )
                    )
                elif voice_updated_at and not _is_parseable_iso_timestamp(voice_updated_at):
                    errors.append(
                        _m(
                            "val_asset_field_bad_timestamp",
                            asset_type=_asset("character"),
                            name=char_name,
                            field="voice_updated_at",
                            value=repr(voice_updated_at),
                        )
                    )
                self._validate_asset_list_fields(
                    char_data, char_spec.extra_list_fields, _asset("character"), char_name, errors
                )
                if char_spec.supports_derivatives:
                    self._validate_derivatives(char_data, "character", char_name, errors)

        if project.get("clues") is not None:
            errors.append(_m("val_deprecated_clues"))

        self._validate_project_catalog(project.get("scenes") or {}, errors, field_label="scenes")
        self._validate_project_catalog(project.get("props") or {}, errors, field_label="props")
        self._validate_project_catalog(project.get("products") or {}, errors, field_label="products")

    @staticmethod
    def _validate_asset_description(
        entry: dict[str, Any],
        asset_type: str,
        entry_name: str,
        errors: list[ValidationMessage],
    ) -> None:
        """The description is an input for sheet generation and is only required to be non-empty at that step; here only its
        type is guarded.

        Empty string and absence are both valid; when present the field must be a string, null is rejected too.
        description is a field the LLM writes directly; an Agent mistakenly passing a number / object must be rejected at
        the guard, otherwise it would be stored as a valid asset and only crash when consumed downstream as text.
        """
        if "description" not in entry:
            return
        value = entry["description"]
        if not isinstance(value, str):
            errors.append(
                _m(
                    "val_asset_field_must_be_string",
                    asset_type=_asset(asset_type),
                    name=entry_name,
                    field="description",
                    actual=type(value).__name__,
                )
            )

    @staticmethod
    def _validate_derivatives(
        entry: dict[str, Any],
        asset_type: str,
        entry_name: str,
        errors: list[ValidationMessage],
    ) -> None:
        """Validate the structure of the derivative table in asset entries with the derivative capability.

        The derivative table is a nested dict "derivative name -> {description, <sheet_field>}": both fields are consumed
        downstream as text (description goes into the image edit instruction, the sheet field is joined into a path), so a
        non-string would only crash at the point of consumption. Missing counts as not set and passes -- migration adds an
        empty table to existing entries, and new registrations go through the derivative sub-resource.
        """
        spec = ASSET_SPECS[asset_type]
        kind = _asset(asset_type)
        table = entry.get(DERIVATIVES_FIELD)
        if table is None:
            return
        if not isinstance(table, dict):
            errors.append(
                _m("val_asset_field_must_be_object", asset_type=kind, name=entry_name, field=DERIVATIVES_FIELD)
            )
            return
        for derivative_name, derivative in table.items():
            qualified = f"{entry_name}/{derivative_name}"
            if not isinstance(derivative, dict):
                errors.append(_m("val_asset_format_object", asset_type=kind, name=qualified))
                continue
            for field_name in ("description", spec.sheet_field):
                value = derivative.get(field_name)
                if value is not None and not isinstance(value, str):
                    errors.append(
                        _m(
                            "val_asset_field_must_be_string",
                            asset_type=kind,
                            name=qualified,
                            field=field_name,
                            actual=type(value).__name__,
                        )
                    )

    @staticmethod
    def _validate_asset_list_fields(
        data: dict,
        list_fields: tuple[str, ...],
        kind: MessageRef,
        name: str,
        errors: list[ValidationMessage],
    ) -> None:
        for field_name in list_fields:
            # extra_list_fields declared by the spec (aliases / reference_images / selling_points etc.), if present, must be lists
            # of strings: downstream joins elements as paths / injects them into prompts as text, and a mixed-in non-str would
            # crash at runtime. None counts as "not set" and passes; other types fail loudly.
            val = data.get(field_name)
            if val is None:
                continue
            if not isinstance(val, list):
                errors.append(
                    _m(
                        "val_asset_field_must_be_string_list",
                        asset_type=kind,
                        name=name,
                        field=field_name,
                        actual=type(val).__name__,
                    )
                )
                continue
            for idx, item in enumerate(val):
                if not isinstance(item, str):
                    errors.append(
                        _m(
                            "val_asset_field_item_must_be_string",
                            asset_type=kind,
                            name=name,
                            field=field_name,
                            index=idx,
                            actual=type(item).__name__,
                        )
                    )

    def _validate_project_catalog(
        self,
        catalog: Any,
        errors: list[ValidationMessage],
        *,
        field_label: str,
    ) -> None:
        if not isinstance(catalog, dict):
            errors.append(_m("val_field_must_be_object", field=field_label))
            return
        # scene/prop extra_string_fields are currently both empty tuples (see ASSET_SPECS), but are still taken from the spec
        # to keep "validator in sync with spec" -- adding extra fields to scenes/props in future needs no change here.
        asset_type = field_label.rstrip("s")  # "scenes" → "scene"; "products" → "product"
        spec = ASSET_SPECS.get(asset_type)
        extra_fields = spec.extra_string_fields if spec else ()
        extra_list_fields = spec.extra_list_fields if spec else ()
        kind = _asset(asset_type)
        for name, data in catalog.items():
            if not isinstance(data, dict):
                errors.append(_m("val_asset_format_object", asset_type=kind, name=name))
                continue
            self._validate_asset_description(data, asset_type, name, errors)
            for field_name in extra_fields:
                val = data.get(field_name)
                if val is not None and not isinstance(val, str):
                    errors.append(
                        _m(
                            "val_asset_field_must_be_string",
                            asset_type=kind,
                            name=name,
                            field=field_name,
                            actual=type(val).__name__,
                        )
                    )
            self._validate_asset_list_fields(data, extra_list_fields, kind, name, errors)

    def _unregistered_refs(self, refs: list[Any], registered: Container[str]) -> list[Any]:
        """Pick out unregistered asset references by the comparison coordinates (NFC) of ``lib.project.asset_types``.

        Names in scripts and asset keys in project.json may be in either NFC or NFD form (the registration gate stores NFC;
        existing scripts and buckets aren't migrated), so both sides must be normalized to judge correctly; downstream
        collectors index after normalizing too, so the validation layer and the collection layer reach the same conclusion
        on the same data. ``registered`` always comes from :class:`lib.references.reference_catalog.ReferenceCatalog`,
        whose names are already in these coordinates, so this function only normalizes the script side. All asset reference
        equality goes through here; never take set differences of raw strings at individual fields.
        """
        return [r for r in refs if not isinstance(r, str) or asset_name_comparison_key(r) not in registered]

    def _validate_segment_refs(
        self,
        prefix: str,
        refs: Any,
        catalog: ReferenceCatalog,
        errors: list[ValidationMessage],
        warnings: list[ValidationMessage],
        *,
        field_label: str,
        asset_type: str,
    ) -> None:
        """Validate optional shot asset reference fields: a warning when missing, an error when not an array or a reference is
        unregistered.
        """
        if refs is None:
            warnings.append(_m("val_missing_defaults_empty_array", prefix=prefix, field=field_label))
            return
        if not isinstance(refs, list):
            errors.append(_m("val_field_must_be_array", field=f"{prefix}: {field_label}"))
            return
        invalid = self._unregistered_refs(refs, catalog.reference_names(asset_type))
        if invalid:
            errors.append(
                _m(
                    "val_refs_unregistered",
                    prefix=prefix,
                    field=field_label,
                    asset_type=_asset(asset_type),
                    names=invalid,
                )
            )

    def validate_project_payload(self, project: dict[str, Any]) -> ValidationResult:
        """Structurally validate an in-memory project.json dict (no disk read).

        Reused for pre-write validation -- `patch_project` calls this inside `update_project`'s mutation after applying
        changes and before writing; if invalid the write is aborted, avoiding "write first, validate later, leaving dirty
        data on failure".
        """
        errors: list[ValidationMessage] = []
        warnings: list[ValidationMessage] = []
        self._validate_project_payload(project, errors, warnings)
        return ValidationResult(valid=len(errors) == 0, error_messages=errors, warning_messages=warnings)

    def validate_asset_definitions(self, project: dict[str, Any]) -> ValidationResult:
        """Validate the asset-entry subset of an in-memory project payload."""
        result = self.validate_project_payload(project)
        errors = [message for message in result.error_messages if message.key.startswith("val_asset_")]
        return ValidationResult(valid=not errors, error_messages=errors)

    def validate_project(self, project_name: str) -> ValidationResult:
        """Validate project.json"""
        return self.validate_project_dir(self.projects_dir / project_name)

    def validate_project_dir(self, project_dir: Path) -> ValidationResult:
        """Validate the project.json in the given directory."""
        errors: list[ValidationMessage] = []
        warnings: list[ValidationMessage] = []

        project_path = Path(project_dir) / "project.json"
        project = load_json_or_none(project_path)
        if project is None:
            return ValidationResult(
                valid=False,
                error_messages=[_m("val_cannot_load_project_json", path=project_path)],
            )

        self._validate_project_payload(project, errors, warnings)
        return ValidationResult(valid=len(errors) == 0, error_messages=errors, warning_messages=warnings)

    def _validate_generated_assets(
        self,
        project_dir: Path,
        prefix: str,
        assets: Any,
        errors: list[ValidationMessage],
    ) -> None:
        if assets in (None, ""):
            return
        if not isinstance(assets, dict):
            errors.append(_m("val_field_must_be_object", field=f"{prefix}.generated_assets"))
            return

        self._validate_local_reference(
            project_dir,
            assets.get("storyboard_image"),
            errors,
            f"{prefix}.generated_assets.storyboard_image",
            default_dir="storyboards",
        )
        self._validate_local_reference(
            project_dir,
            assets.get("storyboard_last_image"),
            errors,
            f"{prefix}.generated_assets.storyboard_last_image",
            default_dir="storyboards",
        )
        self._validate_local_reference(
            project_dir,
            assets.get("video_clip"),
            errors,
            f"{prefix}.generated_assets.video_clip",
            default_dir="videos",
        )
        self._validate_local_reference(
            project_dir,
            assets.get("video_uri"),
            errors,
            f"{prefix}.generated_assets.video_uri",
            default_dir="videos",
            allow_external=True,
        )
        self._validate_local_reference(
            project_dir,
            assets.get("narration_audio"),
            errors,
            f"{prefix}.generated_assets.narration_audio",
            default_dir="audio",
        )

        # video_generated_at is what the frontend's computeVoiceLegacyNotice uses to compare, by time, the video generation
        # time against the character voice update time; a non-string or unparseable string yields NaN when parsed there, and
        # comparisons involving NaN are always false, so the check silently stops working instead of erroring.
        video_generated_at = assets.get("video_generated_at")
        field_name = f"{prefix}.generated_assets.video_generated_at"
        if video_generated_at is not None and not isinstance(video_generated_at, str):
            errors.append(
                _m("val_field_must_be_string_typed", field=field_name, actual=type(video_generated_at).__name__)
            )
        elif video_generated_at and not _is_parseable_iso_timestamp(video_generated_at):
            errors.append(_m("val_field_bad_timestamp", field=field_name, value=repr(video_generated_at)))

    def _validate_end_frame_image(
        self,
        project_dir: Path,
        prefix: str,
        item: dict[str, Any],
        errors: list[ValidationMessage],
    ) -> None:
        """Validate a shot entry's end-frame snapshot path: out of bounds, missing, or outside the directory all report errors
        (missing means a dangling reference, not tolerated).

        Unlike path fields in generated_assets: the end-frame field only accepts `end_frames/` snapshot paths written by
        the service layer (`confine_to_default_dir`), not files that happen to exist in other directories like
        storyboards/scripts -- otherwise the field would bypass the snapshot copy and reference the source image directly,
        defeating the decoupling design.
        """
        self._validate_local_reference(
            project_dir,
            item.get("end_frame_image"),
            errors,
            f"{prefix}.end_frame_image",
            default_dir="end_frames",
            confine_to_default_dir=True,
        )

    def _validate_segments(
        self,
        segments: Any,
        catalog: ReferenceCatalog,
        errors: list[ValidationMessage],
        warnings: list[ValidationMessage],
        *,
        project_dir: Path | None = None,
    ) -> None:
        """Validate segments (narration)"""
        if not isinstance(segments, list):
            errors.append(_m("val_field_must_be_array", field="segments"))
            return

        for index, segment in enumerate(segments):
            prefix = f"segments[{index}]"
            if not isinstance(segment, dict):
                errors.append(_m("val_item_must_be_object", prefix=prefix))
                continue

            segment_id = segment.get("segment_id")
            if not segment_id:
                errors.append(_m("val_missing_field_at", prefix=prefix, field="segment_id"))
            elif not self.ID_PATTERN.match(segment_id):
                errors.append(_m("val_id_format", prefix=prefix, field="segment_id", value=segment_id))

            duration = segment.get("duration_seconds")
            if duration is None:
                warnings.append(_m("val_missing_duration_default", prefix=prefix, default=4))
            elif not isinstance(duration, int) or isinstance(duration, bool) or duration <= 0:
                errors.append(_m("val_duration_invalid", prefix=prefix, value=duration))

            if not segment.get("novel_text"):
                errors.append(_m("val_missing_field_at", prefix=prefix, field="novel_text"))

            chars_in_segment = segment.get("characters_in_segment")
            if chars_in_segment is None:
                errors.append(_m("val_missing_field_at", prefix=prefix, field="characters_in_segment"))
            elif not isinstance(chars_in_segment, list):
                errors.append(_m("val_field_must_be_array", field=f"{prefix}: characters_in_segment"))
            else:
                invalid = self._unregistered_refs(chars_in_segment, catalog.reference_names("character"))
                if invalid:
                    errors.append(
                        _m(
                            "val_refs_unregistered",
                            prefix=prefix,
                            field="characters_in_segment",
                            asset_type=_asset("character"),
                            names=invalid,
                        )
                    )

            self._validate_segment_refs(
                prefix,
                segment.get("scenes"),
                catalog,
                errors,
                warnings,
                field_label="scenes",
                asset_type="scene",
            )
            self._validate_segment_refs(
                prefix,
                segment.get("props"),
                catalog,
                errors,
                warnings,
                field_label="props",
                asset_type="prop",
            )

            if project_dir is not None:
                self._validate_generated_assets(
                    project_dir,
                    prefix,
                    segment.get("generated_assets"),
                    errors,
                )
                self._validate_end_frame_image(project_dir, prefix, segment, errors)

    def _validate_scenes(
        self,
        scenes: Any,
        catalog: ReferenceCatalog,
        errors: list[ValidationMessage],
        warnings: list[ValidationMessage],
        *,
        project_dir: Path | None = None,
        language: str | None = None,
        speech_rate_override: float | None = None,
    ) -> None:
        """Validate scenes (drama).

        ``language`` is the project's ``source_language`` (the speech rate for the speech-volume upper-bound warning is
        taken from it, same basis as subtitle derivation); ``speech_rate_override`` is the project-level speech rate
        override; None falls back to the language default.
        """
        if not isinstance(scenes, list):
            errors.append(_m("val_field_must_be_array", field="scenes"))
            return

        for index, scene in enumerate(scenes):
            prefix = f"scenes[{index}]"
            if not isinstance(scene, dict):
                errors.append(_m("val_item_must_be_object", prefix=prefix))
                continue

            scene_id = scene.get("scene_id")
            if not scene_id:
                errors.append(_m("val_missing_field_at", prefix=prefix, field="scene_id"))
            elif not self.ID_PATTERN.match(scene_id):
                errors.append(_m("val_id_format", prefix=prefix, field="scene_id", value=scene_id))

            duration = scene.get("duration_seconds")
            if duration is None:
                warnings.append(_m("val_missing_duration_default", prefix=prefix, default=8))
            elif not isinstance(duration, int) or isinstance(duration, bool) or duration <= 0:
                errors.append(_m("val_duration_invalid", prefix=prefix, value=duration))

            chars_in_scene = scene.get("characters_in_scene")
            if chars_in_scene is None:
                errors.append(_m("val_missing_field_at", prefix=prefix, field="characters_in_scene"))
            elif not isinstance(chars_in_scene, list):
                errors.append(_m("val_field_must_be_array", field=f"{prefix}: characters_in_scene"))
            else:
                invalid = self._unregistered_refs(chars_in_scene, catalog.reference_names("character"))
                if invalid:
                    errors.append(
                        _m(
                            "val_refs_unregistered",
                            prefix=prefix,
                            field="characters_in_scene",
                            asset_type=_asset("character"),
                            names=invalid,
                        )
                    )

            self._validate_segment_refs(
                prefix,
                scene.get("scenes"),
                catalog,
                errors,
                warnings,
                field_label="scenes",
                asset_type="scene",
            )
            self._validate_segment_refs(
                prefix,
                scene.get("props"),
                catalog,
                errors,
                warnings,
                field_label="props",
                asset_type="prop",
            )

            # utterances are the shot-level ordered speech sources; this layer allows the field to be missing; when present it
            # validates the structure and the kind <-> speaker constraint, same basis as characters_in_scene above (append per
            # item, don't raise).
            self._validate_utterances(scene.get("utterances"), prefix, errors)

            # One-sided upper-bound warning of speech volume (dialogue lines + voiceover) against shot duration: when the
            # estimated speech duration exceeds duration x tolerance, only hint "can't finish"; don't block or rewrite duration
            # (duration is driven by visuals).
            self._warn_scene_speech_overflow(scene, prefix, language, speech_rate_override, warnings)

            # source_text (verbatim source anchor) and scene_description (visual adaptation description) are filled in by the
            # script plan and passed through by conversion. Mirrors the str fields of the shared model (explicit null is also
            # rejected under extra=forbid) -- if the key exists it must be a string, explicit null is rejected as well; a missing
            # key passes (default empty string, existing data lacks the field). Uses `in` to distinguish missing from explicit
            # null.
            errors.extend(
                _m("val_field_must_be_string", field=f"{prefix}: {text_field}")
                for text_field in ("source_text", "scene_description")
                if text_field in scene and not isinstance(scene[text_field], str)
            )

            if project_dir is not None:
                self._validate_generated_assets(
                    project_dir,
                    prefix,
                    scene.get("generated_assets"),
                    errors,
                )
                self._validate_end_frame_image(project_dir, prefix, scene, errors)

    @staticmethod
    def _validate_utterances(utterances: Any, prefix: str, errors: list[ValidationMessage]) -> None:
        """Validate the structure of drama shot-level utterances and the kind <-> speaker constraint (missing passes).

        Each must be ``{kind, speaker, text}``: kind in {dialogue, voiceover}, text a non-empty string; dialogue must have
        a non-empty speaker, voiceover must not have a speaker. Append per item, don't raise.
        """
        if utterances is None:
            return
        if not isinstance(utterances, list):
            errors.append(_m("val_field_must_be_array", field=f"{prefix}: utterances"))
            return
        for ui, item in enumerate(utterances):
            uprefix = f"{prefix}: utterances[{ui}]"
            if not isinstance(item, dict):
                errors.append(_m("val_utterance_must_be_object", prefix=uprefix))
                continue
            kind = item.get("kind")
            if kind not in ("dialogue", "voiceover"):
                errors.append(_m("val_utterance_kind_invalid", prefix=uprefix))
            text = item.get("text")
            if not isinstance(text, str) or not text.strip():
                errors.append(_m("val_utterance_text_invalid", prefix=uprefix))
            speaker = item.get("speaker")
            if speaker is not None and not isinstance(speaker, str):
                # speaker only allows a string or null (mirroring the type constraint Utterance.speaker: str | None): numbers /
                # booleans / objects fail type validation at the Pydantic layer, and here they fail loudly on the same basis, so an
                # invalid shape doesn't silently pass structural validation only to crash in Pydantic. Setting has_speaker=True means
                # "a speaker was provided", so dialogue doesn't additionally report "missing speaker" (the type error is the root
                # cause).
                errors.append(_m("val_utterance_speaker_type", prefix=uprefix))
                has_speaker = True
            else:
                # String (empty / whitespace-only normalized to "no speaker" on the same basis as Utterance._normalize_speaker) or None
                has_speaker = isinstance(speaker, str) and bool(speaker.strip())
            if kind == "dialogue" and not has_speaker:
                errors.append(_m("val_utterance_dialogue_speaker", prefix=uprefix))
            elif kind == "voiceover" and has_speaker:
                errors.append(_m("val_utterance_voiceover_speaker", prefix=uprefix))

    @staticmethod
    def _warn_scene_speech_overflow(
        scene: dict[str, Any],
        prefix: str,
        language: str | None,
        speech_rate_override: float | None,
        warnings: list[ValidationMessage],
    ) -> None:
        """Only warn when the scene's estimated speech duration (dialogue lines + voiceover) exceeds
        ``duration x (1 + tolerance)`` (one-sided upper bound, not blocking).

        Speech duration is the sum over utterances by ``estimate_spoken_seconds`` (single source of truth for speech-rate
        estimation), same basis as drama subtitle span derivation; empty / whitespace-only / dirty entries count as 0
        seconds. duration is still driven by visuals and not rewritten in reverse by this constraint. One-sided: only warns
        "can't finish" (estimate exceeds the upper bound), ignores "too little speech". Skipped when duration isn't a
        positive integer or there are no utterances -- like the ad total-duration drift check, "warn only, don't block",
        not pushed to the frontend.
        """
        duration = scene.get("duration_seconds")
        if not isinstance(duration, int) or isinstance(duration, bool) or duration <= 0:
            return
        utterances = scene.get("utterances")
        if not isinstance(utterances, list):
            return
        spoken = 0.0
        for item in utterances:
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            if isinstance(text, str):
                spoken += estimate_spoken_seconds(text, language, speech_rate_override)
        budget = duration * (1 + DRAMA_SPEECH_OVERFLOW_TOLERANCE)
        if spoken > budget:
            warnings.append(
                _m(
                    "val_scene_speech_overflow",
                    prefix=prefix,
                    spoken=spoken,
                    duration=duration,
                    tolerance=DRAMA_SPEECH_OVERFLOW_TOLERANCE,
                    budget=budget,
                )
            )

    def _validate_shots(
        self,
        shots: Any,
        catalog: ReferenceCatalog,
        errors: list[ValidationMessage],
        warnings: list[ValidationMessage],
        *,
        project_dir: Path | None = None,
    ) -> None:
        """Validate shots (ad/short): a flat list of shots, voice-over copy first-class, products referenced by name.

        Duration membership checks for the storyboard path are at the generation schema layer (supported_durations enum;
        the validator can't see provider capabilities and only enforces a positive integer). Reference-to-video uses
        ``video_units`` and doesn't go through this function.

        Asset references are always compared after NFC normalization (see ``_validate_segment_refs``), same basis as the
        collectors of both generation paths.
        """
        if not isinstance(shots, list):
            errors.append(_m("val_ad_shots_missing"))
            return

        for index, shot in enumerate(shots):
            prefix = f"shots[{index}]"
            if not isinstance(shot, dict):
                errors.append(_m("val_item_must_be_object", prefix=prefix))
                continue

            shot_id = shot.get("shot_id")
            if not shot_id:
                errors.append(_m("val_missing_field_at", prefix=prefix, field="shot_id"))
            elif not isinstance(shot_id, str) or not self.ID_PATTERN.match(shot_id):
                errors.append(_m("val_id_format", prefix=prefix, field="shot_id", value=shot_id))

            duration = shot.get("duration_seconds")
            if duration is None:
                warnings.append(_m("val_shot_duration_missing_zero", prefix=prefix))
            elif not isinstance(duration, int) or isinstance(duration, bool) or duration <= 0:
                errors.append(_m("val_duration_invalid", prefix=prefix, value=duration))

            if "voiceover_text" not in shot:
                errors.append(_m("val_shot_missing_voiceover_text", prefix=prefix))
            elif not isinstance(shot.get("voiceover_text"), str):
                errors.append(_m("val_field_must_be_string", field=f"{prefix}: voiceover_text"))

            section = shot.get("section")
            if section is not None and not isinstance(section, str):
                errors.append(_m("val_field_must_be_string", field=f"{prefix}: section"))

            self._validate_segment_refs(
                prefix,
                shot.get("characters_in_shot"),
                catalog,
                errors,
                warnings,
                field_label="characters_in_shot",
                asset_type="character",
            )
            self._validate_segment_refs(
                prefix,
                shot.get("scenes"),
                catalog,
                errors,
                warnings,
                field_label="scenes",
                asset_type="scene",
            )
            self._validate_segment_refs(
                prefix,
                shot.get("props"),
                catalog,
                errors,
                warnings,
                field_label="props",
                asset_type="prop",
            )
            self._validate_segment_refs(
                prefix,
                shot.get("products_in_shot"),
                catalog,
                errors,
                warnings,
                field_label="products_in_shot",
                asset_type="product",
            )

            # Ad/short shots may have empty prompts only while pending authoring; for other shots, missing or empty prompts on
            # either side mean an incomplete structure.
            if shot.get("pending_authoring") is not True:
                if not shot.get("image_prompt"):
                    errors.append(_m("val_missing_field_at", prefix=prefix, field="image_prompt"))
                if not shot.get("video_prompt"):
                    errors.append(_m("val_missing_field_at", prefix=prefix, field="video_prompt"))

            if project_dir is not None:
                self._validate_generated_assets(
                    project_dir,
                    prefix,
                    shot.get("generated_assets"),
                    errors,
                )
                self._validate_end_frame_image(project_dir, prefix, shot, errors)

    @staticmethod
    def _warn_ad_target_duration_drift(
        project: dict[str, Any],
        shots: Any,
        warnings: list[ValidationMessage],
    ) -> None:
        """When the ad script's total duration deviates from target_duration beyond the threshold, only warn, don't block
        (lightweight observation, not pushed to the frontend).
        """
        target = project.get("target_duration")
        if not isinstance(target, int) or isinstance(target, bool) or target <= 0:
            return
        total = ad_script_total_duration(shots)
        if total <= 0:
            return
        delta_ratio = abs(total - target) / target
        if delta_ratio > AD_TARGET_DURATION_DRIFT_THRESHOLD:
            warnings.append(
                _m(
                    "val_ad_duration_drift",
                    total=total,
                    target=target,
                    delta=delta_ratio,
                    threshold=AD_TARGET_DURATION_DRIFT_THRESHOLD,
                )
            )

    @staticmethod
    def _check_unit_id_unique(
        unit_id: Any,
        seen_unit_ids: set[str],
        prefix: str,
        errors: list[ValidationMessage],
        *,
        missing_key: str,
    ) -> None:
        """Validate the existence and uniqueness of a single unit_id.

        Uniformly validates the existence and uniqueness of ``video_units``' unit_id.
        """
        if not unit_id or not isinstance(unit_id, str):
            errors.append(_m(missing_key, prefix=prefix))
            return
        if unit_id in seen_unit_ids:
            errors.append(_m("val_unit_id_duplicate", prefix=prefix, value=unit_id))
        seen_unit_ids.add(unit_id)

    def _validate_reference_video_script(
        self,
        video_units: Any,
        errors: list[ValidationMessage],
        warnings: list[ValidationMessage],
        *,
        project_dir: Path | None = None,
    ) -> None:
        """Validate video_units (reference-to-video)"""
        if not isinstance(video_units, list):
            errors.append(_m("val_video_units_missing"))
            return

        seen_unit_ids: set[str] = set()

        for index, unit in enumerate(video_units):
            prefix = f"video_units[{index}]"
            if not isinstance(unit, dict):
                errors.append(_m("val_item_must_be_object", prefix=prefix))
                continue

            self._check_unit_id_unique(
                unit.get("unit_id"),
                seen_unit_ids,
                prefix,
                errors,
                missing_key="val_unit_id_missing",
            )

            duration = unit.get("duration_seconds")
            needs_replan = unit.get("needs_replan", False)
            if not isinstance(needs_replan, bool):
                errors.append(_m("val_field_type_bool", field=f"{prefix}: needs_replan"))
            text = unit.get("text")
            if not isinstance(text, str):
                errors.append(_m("val_field_must_be_string", field=f"{prefix}: text"))
            elif not text.strip() and needs_replan is not True:
                errors.append(_m("val_field_must_be_nonempty_string", field=f"{prefix}: text"))

            if "source_text" in unit and not isinstance(unit["source_text"], str):
                errors.append(_m("val_field_must_be_string", field=f"{prefix}: source_text"))

            low, high = self.VALID_UNIT_DURATION_RANGE
            blank_shell = needs_replan is True and (not isinstance(text, str) or not text.strip())
            valid_duration = False
            if isinstance(duration, int) and not isinstance(duration, bool):
                valid_duration = duration == 0 if blank_shell else low <= duration <= high
            if not valid_duration:
                errors.append(_m("val_unit_duration_range", prefix=prefix, low=low, high=high))

            if project_dir is not None:
                self._validate_generated_assets(
                    project_dir,
                    prefix,
                    unit.get("generated_assets"),
                    errors,
                )

    def _validate_episode_payload(
        self,
        project_dir: Path,
        project: dict[str, Any],
        episode: dict[str, Any],
        errors: list[ValidationMessage],
        warnings: list[ValidationMessage],
        *,
        validate_artifacts: bool = True,
        validate_route: bool = True,
        reference_catalog: Any | None = None,
    ) -> None:
        if not isinstance(episode.get("episode"), int):
            errors.append(_m("val_episode_missing_num"))

        # Title may be an empty string: the episode name for an empty title is derived by the presentation layer from the
        # episode order position.
        if "title" not in episode:
            errors.append(_m("val_missing_field", field="title"))
        elif not isinstance(episode["title"], str):
            errors.append(_m("val_field_type_string", field="title"))

        content_mode = resolve_content_mode(episode, project)

        warnings.extend(
            _m("val_deprecated_field_removable", field=deprecated_field)
            for deprecated_field in ("characters_in_episode", "scenes_in_episode", "props_in_episode")
            if episode.get(deprecated_field) is not None
        )

        novel = episode.get("novel")
        if novel is not None and not isinstance(novel, dict):
            errors.append(_m("val_novel_must_be_object"))

        # The speech rate for the drama speech-volume upper-bound warning comes from the single source of truth
        # lib.speech.speech_rate: the project-level override takes priority, otherwise the language default for the project's
        # source_language (missing / dirty values fall back to the default speech rate).
        source_language = project.get("source_language")
        scene_language = source_language if isinstance(source_language, str) else None
        scene_speech_rate = project_speech_rate_override(project)

        # The "video source" dimension is a project-level fact (generation_mode), not carried by the script; the skeleton kind
        # is resolved uniformly by resolve_declared_kind. Ad/short reference-to-video uses video_units; with generation mode
        # `storyboard` it uses shots.
        gen_mode = project.get("generation_mode")
        try:
            kind = resolve_declared_kind(content_mode, gen_mode)
        except ValueError:
            # content_mode present but invalid (legacy/dirty data): resolve_declared_kind fails loudly on this, but the
            # validator's contract is to report dirty data as structured errors rather than let exceptions propagate. Skip the
            # subsequent checks that depend on the skeleton kind -- without a valid kind there's no telling which of
            # segments/scenes/shots to read.
            errors.append(
                _m("val_content_mode_invalid", value=content_mode, allowed=_allowed(self.VALID_CONTENT_MODES))
            )
            return
        if validate_route:
            try:
                # The gate lets through historical forms within the family (narration data under the scenes key) and returns the
                # script's actual skeleton; subsequent dispatch uses that actual kind -- using the declared kind would read such
                # scripts via nonexistent segments as empty, validating no data at all.
                kind = ensure_route_skeleton(episode, content_mode, gen_mode)
            except SkeletonRouteMismatchError as exc:
                # Mismatched script (skeleton and project generation mode in different families): the array required by the
                # generation mode isn't in the script at all, and reporting "missing segments" field by field would bury the cause --
                # give the structural conclusion and re-split guidance directly, and skip the subsequent skeleton-based checks. The
                # same gate refuses generation at the generation entry point; here the same fact is just reported.
                errors.append(exc.to_validation_message())
                return
        else:
            # The edit/view flow must be able to fix existing scripts with a generation mode mismatch; reference validation
            # dispatches by the actual on-disk skeleton, and the generation entry point still refuses to put such scripts into
            # production via the generation mode gate, which is on by default.
            kind = resolve_script_kind(episode)
        artifact_root = project_dir if validate_artifacts else None
        if kind == "video_units":
            self._validate_reference_video_script(
                episode.get("video_units", []),
                errors,
                warnings,
                project_dir=artifact_root,
            )
        else:
            catalog = build_reference_catalog(project) if reference_catalog is None else reference_catalog
            if kind == "segments":
                self._validate_segments(
                    episode.get("segments", []),
                    catalog,
                    errors,
                    warnings,
                    project_dir=artifact_root,
                )
            elif kind == "shots":
                shots = episode.get("shots", [])
                self._validate_shots(
                    shots,
                    catalog,
                    errors,
                    warnings,
                    project_dir=artifact_root,
                )
                self._warn_ad_target_duration_drift(project, shots, warnings)
            elif kind == "scenes":
                self._validate_scenes(
                    episode.get("scenes", []),
                    catalog,
                    errors,
                    warnings,
                    project_dir=artifact_root,
                    language=scene_language,
                    speech_rate_override=scene_speech_rate,
                )
            # resolve_declared_kind only returns four skeletons; an unhandled fifth raises
            else:  # pragma: no cover
                raise ValueError(f"Unhandled skeleton kind: {kind!r}")

    def validate_episode(self, project_name: str, episode_file: str) -> ValidationResult:
        """Validate episode JSON"""
        return self.validate_episode_file(self.projects_dir / project_name, episode_file)

    def validate_episode_payload(
        self,
        project_dir: Path,
        project: dict[str, Any],
        episode: dict[str, Any],
        *,
        validate_artifacts: bool = True,
        validate_route: bool = True,
        reference_catalog: Any | None = None,
    ) -> ValidationResult:
        """Validate an already loaded episode without reading or rewriting project files.

        Callers that classify artifact readiness separately can disable filesystem artifact
        checks while retaining the shared episode structure and reference validation. Editing
        flows can also disable the generation-mode gate while validating references against
        the supplied episode's actual skeleton.
        """
        errors: list[ValidationMessage] = []
        warnings: list[ValidationMessage] = []
        self._validate_episode_payload(
            Path(project_dir),
            project,
            episode,
            errors,
            warnings,
            validate_artifacts=validate_artifacts,
            validate_route=validate_route,
            reference_catalog=reference_catalog,
        )
        return ValidationResult(valid=len(errors) == 0, error_messages=errors, warning_messages=warnings)

    def validate_episode_file(
        self,
        project_dir: Path,
        episode_file: str | Path,
    ) -> ValidationResult:
        """Validate the script file in the given directory."""
        project_dir = Path(project_dir)
        project_path = project_dir / "project.json"
        project = load_json_or_none(project_path)
        if project is None:
            return ValidationResult(
                valid=False,
                error_messages=[_m("val_cannot_load_project_json", path=project_path)],
            )

        resolved_episode_path, error = self._resolve_existing_path(
            project_dir,
            str(episode_file),
            default_dir="scripts",
        )
        if error or resolved_episode_path is None:
            return ValidationResult(
                valid=False,
                error_messages=[_m("val_cannot_load_script", path=project_dir / str(episode_file))],
            )

        episode_path = project_dir / resolved_episode_path
        episode = load_json_or_none(episode_path)
        if episode is None:
            return ValidationResult(
                valid=False,
                error_messages=[_m("val_cannot_load_script", path=episode_path)],
            )

        return self.validate_episode_payload(project_dir, project, episode)

    def validate_project_tree(self, project_dir: str | Path) -> ValidationResult:
        """
        Validate the complete project directory.

        Besides the project.json / episode structure, also validates local file references and top-level additional files.
        """
        project_dir = Path(project_dir)
        project_result = self.validate_project_dir(project_dir)
        errors = list(project_result.error_messages)
        warnings = list(project_result.warning_messages)

        project_path = project_dir / "project.json"
        project = load_json_or_none(project_path)
        if project is None:
            return ValidationResult(valid=False, error_messages=errors, warning_messages=warnings)

        self._validate_local_reference(
            project_dir,
            project.get("style_image"),
            errors,
            "project.style_image",
        )

        characters = project.get("characters", {})
        if isinstance(characters, dict):
            for char_name, char_data in characters.items():
                if not isinstance(char_data, dict):
                    continue
                self._validate_local_reference(
                    project_dir,
                    char_data.get("character_sheet"),
                    errors,
                    f"characters[{char_name}].character_sheet",
                    default_dir="characters",
                )
                self._validate_local_reference(
                    project_dir,
                    char_data.get("reference_image"),
                    errors,
                    f"characters[{char_name}].reference_image",
                    default_dir="characters/refs",
                )
                self._validate_local_reference(
                    project_dir,
                    char_data.get("reference_audio"),
                    errors,
                    f"characters[{char_name}].reference_audio",
                    default_dir="characters/refs_audio",
                )

        scenes_dict = project.get("scenes", {})
        if isinstance(scenes_dict, dict):
            for scene_name, scene_data in scenes_dict.items():
                if not isinstance(scene_data, dict):
                    continue
                self._validate_local_reference(
                    project_dir,
                    scene_data.get("scene_sheet"),
                    errors,
                    f"scenes[{scene_name}].scene_sheet",
                    default_dir="scenes",
                )

        props_dict = project.get("props", {})
        if isinstance(props_dict, dict):
            for prop_name, prop_data in props_dict.items():
                if not isinstance(prop_data, dict):
                    continue
                self._validate_local_reference(
                    project_dir,
                    prop_data.get("prop_sheet"),
                    errors,
                    f"props[{prop_name}].prop_sheet",
                    default_dir="props",
                )

        episodes = project.get("episodes", [])
        if isinstance(episodes, list):
            for index, episode_meta in enumerate(episodes):
                if not isinstance(episode_meta, dict):
                    continue

                script_file = episode_meta.get("script_file")
                if not isinstance(script_file, str) or not script_file.strip():
                    continue

                resolved_path = self._validate_local_reference(
                    project_dir,
                    script_file,
                    errors,
                    f"episodes[{index}].script_file",
                    default_dir="scripts",
                    # The ledger entry's script_file is a forward-looking contract (the real value is back-filled when the script is
                    # generated); splitting before the script exists is a by-design state; out-of-bounds paths are still reported as
                    # usual. ledger_status doesn't take part in the decision -- the v2->v3 migration no longer back-fills the field, so
                    # entries of upgraded old projects may never have ledger_status; a valid shape (episode number parses as a positive
                    # integer) counts as a normal ledger entry
                    missing_ok=parse_positive_episode_num(episode_meta.get("episode")) is not None,
                )
                if not resolved_path:
                    continue

                episode = load_json_or_none(project_dir / resolved_path)
                if episode is None:
                    errors.append(_m("val_cannot_load_script", path=project_dir / resolved_path))
                    continue

                episode_errors: list[ValidationMessage] = []
                episode_warnings: list[ValidationMessage] = []
                self._validate_episode_payload(
                    project_dir,
                    project,
                    episode,
                    episode_errors,
                    episode_warnings,
                )
                errors.extend(episode_errors)
                warnings.extend(episode_warnings)

        if project_dir.exists():
            for child in sorted(project_dir.iterdir(), key=lambda item: item.name):
                if self._is_hidden_path(Path(child.name)) or is_versioned_backup_name(child.name):
                    continue
                if child.name not in self.ALLOWED_ROOT_ENTRIES:
                    warnings.append(_m("val_unrecognized_entry", name=child.name))

        return ValidationResult(valid=len(errors) == 0, error_messages=errors, warning_messages=warnings)


def validate_project(
    project_name: str,
    projects_dir: str | None = None,
) -> ValidationResult:
    """Validate project.json"""
    validator = DataValidator(projects_dir)
    return validator.validate_project(project_name)


def validate_episode(
    project_name: str,
    episode_file: str,
    projects_dir: str | None = None,
) -> ValidationResult:
    """Validate episode JSON"""
    validator = DataValidator(projects_dir)
    return validator.validate_episode(project_name, episode_file)


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: python data_validator.py <project_name> [episode_file]")
        print("  Validate project.json: python data_validator.py my_project")
        print("  Validate episode JSON: python data_validator.py my_project episode_1.json")
        sys.exit(1)

    project_name = sys.argv[1]

    if len(sys.argv) >= 3:
        episode_file = sys.argv[2]
        result = validate_episode(project_name, episode_file)
        print(f"Validating {project_name}/scripts/{episode_file}:")
    else:
        result = validate_project(project_name)
        print(f"Validating {project_name}/project.json:")

    print(result)
    sys.exit(0 if result.valid else 1)
