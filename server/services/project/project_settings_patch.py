"""Shared validation and transactional write entry point for project creative settings.

Web ``PATCH /api/v1/projects/{name}`` and the Agent's ``patch_project(settings=...)`` share the same
field validation, cross-field constraints (e.g. ad projects forbid ``default_duration`` / ``grid_storyboard``), backend and
text reasoning-effort validation, whole-group TTS overrides, style template resolution and reclaiming of old style reference images, and
commit atomically inside the ``update_project_reconciling_episode_bindings`` transaction lock.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lib.config.resolver import ConfigResolver, normalize_project_text_reasoning_effort
from lib.config.service import ConfigService
from lib.db import async_session_factory
from lib.episode.episode_target_duration import (
    EPISODE_TARGET_DURATION_FIELD,
    MAX_EPISODE_TARGET_DURATION,
    MIN_EPISODE_TARGET_DURATION,
    is_valid_episode_target_duration,
)
from lib.episode.episode_target_volume import EPISODE_TARGET_UNITS_FIELD
from lib.infra.api_errors import BadRequestError, UnprocessableError
from lib.infra.async_thread import EventLoopBridge, run_sync_transaction
from lib.material.formal_objects import reconcile_and_collect
from lib.project.aspect_ratios import SUPPORTED_ASPECT_RATIOS, is_supported_aspect_ratio
from lib.project.project_change_hints import ProjectChangeSource, project_change_source
from lib.project.project_manager import ProjectManager
from lib.prompts.style_templates import is_known_template, resolve_template_prompt
from lib.speech.character_voice import PROJECT_FIELD as CHARACTER_VOICE_BINDING_FIELD
from lib.speech.character_voice import VALID_CHARACTER_VOICE_BINDINGS
from lib.speech.narration_config import (
    NARRATION_DELIVERY_FIELD,
    TTS_BACKEND_FIELD,
    TTS_GROUP_FIELDS,
    NarrationConfigError,
)
from lib.speech.speech_rate import (
    MAX_SPEECH_RATE_UPS,
    MIN_SPEECH_RATE_UPS,
    SPEECH_RATE_FIELD,
    is_valid_speech_rate,
)
from server.routers._validators import validate_backend_value, validate_text_tier_reasoning_efforts
from server.services.project.narration_settings import apply_project_tts_patch

logger = logging.getLogger(__name__)

PROJECT_BACKEND_FIELDS = (
    "video_backend",
    "video_provider_i2v",
    "video_provider_r2v",
    "image_provider_t2i",
    "image_provider_i2i",
    "default_image_backend",
    "text_backend_simple",
    "text_backend_complex",
    "default_text_backend",
)

PROJECT_TEXT_REASONING_FIELDS = (
    "text_reasoning_effort_simple",
    "text_reasoning_effort_complex",
)

PROJECT_TEXT_VALIDATION_FIELDS = frozenset(
    {
        "default_text_backend",
        "text_backend_simple",
        "text_backend_complex",
        *PROJECT_TEXT_REASONING_FIELDS,
    }
)

SOURCE_LANGUAGE_VALUES = ("zh", "en", "vi", "ru")

AGENT_PROJECT_SETTINGS = (
    "title",
    "style",
    "style_template_id",
    "clear_style_image",
    "aspect_ratio",
    "default_duration",
    "target_duration",
    "grid_storyboard",
    "video_generate_audio",
    "speech_rate_units_per_second",
    EPISODE_TARGET_UNITS_FIELD,
    EPISODE_TARGET_DURATION_FIELD,
    "source_language",
    "brief",
    "audio_backend",
    "narration_delivery",
    "narration_voice",
    "narration_speed",
    "character_voice_binding",
    *PROJECT_BACKEND_FIELDS,
    *PROJECT_TEXT_REASONING_FIELDS,
    "model_settings",
)

_POSITIVE_INT_SETTINGS = frozenset({EPISODE_TARGET_UNITS_FIELD, "default_duration", "target_duration"})
_NULLABLE_STRING_FIELDS = frozenset(
    {
        *PROJECT_BACKEND_FIELDS,
        *PROJECT_TEXT_REASONING_FIELDS,
        "style_template_id",
        "brief",
        "audio_backend",
        "narration_voice",
    }
)


@dataclass(frozen=True, slots=True)
class ProjectSettingsPatchResult:
    project: dict[str, Any]
    diagnostics: dict[str, tuple[str, Any]]
    removed_remote_style: bool
    project_dir: Path


def _coerce_numeric_string(value: str, parser: Callable[[str], int | float], message: str) -> int | float:
    try:
        return parser(value.strip())
    except ValueError:
        raise ValueError(message) from None


def coerce_project_setting_value(key: str, value: Any) -> Any:
    """Type-check and normalise one settings value (a bool posing as a number is refused)."""
    if key in ("title", "style"):
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string, got {value!r}")
        return value
    if key == "aspect_ratio":
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"aspect_ratio must be a non-empty string, got {value!r}")
        return value.strip()
    if key in ("grid_storyboard", "clear_style_image"):
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be a boolean, got {value!r}")
        return value
    if key == "video_generate_audio":
        if value is not None and not isinstance(value, bool):
            raise ValueError(f"video_generate_audio must be a boolean or null, got {value!r}")
        return value
    if key == "model_settings":
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError(f"model_settings must be an object or null, got {value!r}")
        normalized: dict[str, dict[str, str | None]] = {}
        for media_key, entries in value.items():
            if not isinstance(media_key, str) or not isinstance(entries, dict):
                raise ValueError(f"model_settings[{media_key!r}] must be a key-value object")
            bucket: dict[str, str | None] = {}
            for setting_key, setting_val in entries.items():
                if not isinstance(setting_key, str) or (setting_val is not None and not isinstance(setting_val, str)):
                    raise ValueError(f"model_settings[{media_key!r}][{setting_key!r}] must be a string or null")
                bucket[setting_key] = setting_val
            normalized[media_key] = bucket
        return normalized
    if key in _POSITIVE_INT_SETTINGS:
        if value is None:
            return None
        if isinstance(value, str):
            value = _coerce_numeric_string(value, int, f"{key} must be a positive integer or null, got {value!r}")
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{key} must be a positive integer or null, got {value!r}")
        return value
    if key == EPISODE_TARGET_DURATION_FIELD:
        if value is None:
            return None
        message = (
            f"{EPISODE_TARGET_DURATION_FIELD} must be an integer of {MIN_EPISODE_TARGET_DURATION}-"
            f"{MAX_EPISODE_TARGET_DURATION} seconds or null, got {value!r}"
        )
        if isinstance(value, str):
            value = _coerce_numeric_string(value, int, message)
        if not is_valid_episode_target_duration(value):
            raise ValueError(message)
        return value
    if key == SPEECH_RATE_FIELD:
        if value is None:
            return None
        if isinstance(value, str):
            value = _coerce_numeric_string(value, float, f"{SPEECH_RATE_FIELD} must be a valid number or null, got {value!r}")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{SPEECH_RATE_FIELD} must be a valid number or null, got {value!r}")
        try:
            rate = float(value)
        except OverflowError:
            raise UnprocessableError(
                "speech_rate_out_of_range", min=MIN_SPEECH_RATE_UPS, max=MAX_SPEECH_RATE_UPS
            ) from None
        if not is_valid_speech_rate(rate):
            raise UnprocessableError("speech_rate_out_of_range", min=MIN_SPEECH_RATE_UPS, max=MAX_SPEECH_RATE_UPS)
        return rate
    if key == "source_language":
        if value is not None and (not isinstance(value, str) or value not in SOURCE_LANGUAGE_VALUES):
            raise ValueError(f"source_language must be one of {list(SOURCE_LANGUAGE_VALUES)} or null, got {value!r}")
        return value
    if key == CHARACTER_VOICE_BINDING_FIELD:
        if value is None:
            return None
        if not isinstance(value, str):
            raise UnprocessableError("character_voice_binding_invalid")
        normalized_binding = value.strip()
        if normalized_binding not in VALID_CHARACTER_VOICE_BINDINGS:
            raise UnprocessableError("character_voice_binding_invalid")
        return normalized_binding
    if key == NARRATION_DELIVERY_FIELD:
        if value not in ("post_production", "use_tts"):
            raise NarrationConfigError("narration_delivery_required")
        return value
    if key == "narration_speed":
        if value is None:
            return None
        if isinstance(value, str):
            value = _coerce_numeric_string(value, float, f"narration_speed must be a positive finite number or null, got {value!r}")
        is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
        try:
            is_valid = is_number and math.isfinite(value) and value > 0
        except OverflowError:
            is_valid = False
        if not is_valid:
            raise ValueError(f"narration_speed must be a positive finite number or null, got {value!r}")
        return value
    if key in _NULLABLE_STRING_FIELDS:
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{key} must be a string or null, got {value!r}")
        return value
    raise ValueError(f"settings field {key!r} has no type check")


async def _validate_project_text_reasoning(project: dict[str, Any]) -> None:
    async with async_session_factory() as session:
        settings = await ConfigService(session).get_all_settings()
        await validate_text_tier_reasoning_efforts(session, settings=settings, project=project)


def _require_positive_int(field: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise UnprocessableError("max_workers_must_be_positive_integer", field=field, value=value)
    return value


def _apply_episodes_patch(project: dict[str, Any], episodes_patch: Sequence[Any]) -> None:
    # Merge episodes: keep the full data of existing episodes and only update fields explicitly provided in the
    # request. Use model_fields_set (rather than exclude_none) to decide whether a field appeared explicitly, so
    # passing null can clear the field. Writable fields are defined by EpisodePatch itself (extra="ignore"): per-episode
    # statistics fields computed on read are not on the model and cannot get in even if the request carries them.
    # title is not writable either: its single source of truth is the script's top-level title, synced one way into
    # episodes[].title by _apply_episode_sync, and written through the dedicated endpoint PATCH /episodes/{episode}.
    existing_list = project.get("episodes", [])
    patch_map = {ep.episode: ep for ep in episodes_patch}
    new_episodes: list[dict[str, Any]] = []
    for existing_ep in existing_list:
        ep_num = existing_ep.get("episode")
        patch = patch_map.pop(ep_num, None)
        if patch is None:
            new_episodes.append(existing_ep)
            continue
        updated = dict(existing_ep)
        for field_name in patch.model_fields_set - {"episode"}:
            val = getattr(patch, field_name)
            if val is None:
                updated.pop(field_name, None)
            else:
                updated[field_name] = val
        new_episodes.append(updated)
    for unknown_ep in patch_map:
        logger.warning("Skipping patch for unknown episode %s", unknown_ep)
    project["episodes"] = new_episodes


def apply_project_settings_patch_sync(
    *,
    manager: ProjectManager,
    project_name: str,
    patch: Mapping[str, Any],
    bridge: EventLoopBridge,
    capabilities: ConfigResolver | None = None,
    episodes_patch: Sequence[Any] | None = None,
    change_source: ProjectChangeSource | None = None,
    brief_null_as_empty: bool = False,
) -> ProjectSettingsPatchResult:
    """Validate and apply a set of project settings changes inside the project write lock, together with the
    episode binding sync.

    YouReel fork: upstream also removes a cleared style reference picture from the media locator / object storage and
    invalidates a pending style upload here; both belong to features this fork did not take (media locator, the
    b02e26e6b style-upload race design), so a cleared style picture is left in place as before.
    """
    project_dir = manager.get_project_path(project_name)
    fields = set(patch.keys())
    cleared_style_images: list[str] = []
    removed_remote_style = False
    diagnostics: dict[str, tuple[str, Any]] = {}
    resolver = capabilities or ConfigResolver(async_session_factory)

    def _mutate(project: dict[str, Any]) -> None:
        # The whole read-modify-write happens inside a single _project_lock, avoiding lost updates from concurrent
        # PATCH / task write-backs
        is_ad = project.get("content_mode") == "ad"
        previous = {key: project[key] for key in fields if key in project}

        if "title" in fields and patch["title"] is not None:
            project["title"] = patch["title"]
        if "style" in fields and patch["style"] is not None:
            project["style"] = patch["style"]

        for field in PROJECT_BACKEND_FIELDS:
            if field in fields:
                value = patch[field]
                if value:
                    validate_backend_value(value, field)
                    project[field] = value
                else:
                    project.pop(field, None)

        for field in PROJECT_TEXT_REASONING_FIELDS:
            if field in fields:
                raw_effort = patch[field]
                try:
                    normalized = normalize_project_text_reasoning_effort(raw_effort)
                except ValueError as exc:
                    raise UnprocessableError("reasoning_effort_invalid", value=raw_effort) from exc
                if normalized is None:
                    project.pop(field, None)
                else:
                    project[field] = normalized

        if fields & PROJECT_TEXT_VALIDATION_FIELDS:
            bridge.run(_validate_project_text_reasoning(project))

        if "video_generate_audio" in fields:
            if patch["video_generate_audio"] is None:
                project.pop("video_generate_audio", None)
            else:
                project["video_generate_audio"] = bool(patch["video_generate_audio"])

        # How character voices are bound: enum; null / empty string = clear and fall back to the default (prompt soft
        # constraint)
        if CHARACTER_VOICE_BINDING_FIELD in fields:
            binding_raw = patch[CHARACTER_VOICE_BINDING_FIELD]
            binding = (binding_raw or "").strip() if isinstance(binding_raw, str) else ""
            if not binding:
                project.pop(CHARACTER_VOICE_BINDING_FIELD, None)
            elif binding in VALID_CHARACTER_VOICE_BINDINGS:
                project[CHARACTER_VOICE_BINDING_FIELD] = binding
            else:
                raise UnprocessableError("character_voice_binding_invalid")

        if fields & {NARRATION_DELIVERY_FIELD, *TTS_GROUP_FIELDS}:
            try:
                if NARRATION_DELIVERY_FIELD in fields:
                    delivery = patch[NARRATION_DELIVERY_FIELD]
                    if delivery is None:
                        raise NarrationConfigError("narration_delivery_required")
                    project[NARRATION_DELIVERY_FIELD] = delivery
                audio_backend = patch.get(TTS_BACKEND_FIELD)
                if audio_backend:
                    validate_backend_value(audio_backend, TTS_BACKEND_FIELD)
                apply_project_tts_patch(
                    project,
                    patch,
                    lambda provider, model: bridge.run(resolver.audio_model_profile(provider, model)),
                )
            except NarrationConfigError as exc:
                raise UnprocessableError(exc.code) from exc

        # Speech rate estimate (reading units / second): loose hard range; null = clear and fall back to the language
        # default
        if SPEECH_RATE_FIELD in fields:
            rate = patch[SPEECH_RATE_FIELD]
            if rate is None:
                project.pop(SPEECH_RATE_FIELD, None)
            else:
                rate_val = float(rate)
                if not is_valid_speech_rate(rate_val):
                    raise UnprocessableError(
                        "speech_rate_out_of_range", min=MIN_SPEECH_RATE_UPS, max=MAX_SPEECH_RATE_UPS
                    )
                project[SPEECH_RATE_FIELD] = rate_val

        if "aspect_ratio" in fields and patch["aspect_ratio"] is not None:
            # YouReel: refuse an aspect ratio outside SUPPORTED_ASPECT_RATIOS with 422 (empty = the default), so no
            # caller stores a shape the rest of the pipeline was not built for (owner 2026-11-24)
            ratio = patch["aspect_ratio"]
            if ratio != "" and not is_supported_aspect_ratio(ratio):
                raise UnprocessableError(
                    "aspect_ratio_unsupported", value=ratio, supported=", ".join(SUPPORTED_ASPECT_RATIOS)
                )
            project["aspect_ratio"] = ratio

        if "grid_storyboard" in fields:
            if is_ad and patch["grid_storyboard"]:
                raise BadRequestError("ad_grid_not_supported")
            # null means the same as false: the grid-off state is written to disk as an explicit false, the same form
            # as the create path
            project["grid_storyboard"] = bool(patch["grid_storyboard"])

        if "default_duration" in fields:
            # Ad projects reject the field's mere presence (including null): consistent with the create path's
            # "forbidden field" contract, so null does not take the delete branch and silently return 200
            if is_ad:
                raise BadRequestError("ad_no_default_duration")
            if patch["default_duration"] is None:
                project.pop("default_duration", None)
            else:
                project["default_duration"] = _require_positive_int("default_duration", patch["default_duration"])

        if EPISODE_TARGET_DURATION_FIELD in fields:
            if is_ad:
                raise BadRequestError("ad_no_episode_target_duration")
            target_dur = patch[EPISODE_TARGET_DURATION_FIELD]
            if target_dur is None:
                project.pop(EPISODE_TARGET_DURATION_FIELD, None)
            else:
                if not is_valid_episode_target_duration(target_dur):
                    raise UnprocessableError(
                        "episode_target_duration_out_of_range",
                        min=MIN_EPISODE_TARGET_DURATION,
                        max=MAX_EPISODE_TARGET_DURATION,
                    )
                project[EPISODE_TARGET_DURATION_FIELD] = target_dur

        if "target_duration" in fields:
            if not is_ad:
                raise BadRequestError("ad_only_field", field="target_duration")
            if patch["target_duration"] is None:
                raise BadRequestError("ad_target_duration_required")
            project["target_duration"] = _require_positive_int("target_duration", patch["target_duration"])

        if "brief" in fields:
            if not is_ad:
                raise BadRequestError("ad_only_field", field="brief")
            if patch["brief"] is None and not brief_null_as_empty:
                project.pop("brief", None)
            else:
                project["brief"] = patch["brief"] if patch["brief"] is not None else ""

        if EPISODE_TARGET_UNITS_FIELD in fields:
            if patch[EPISODE_TARGET_UNITS_FIELD] is None:
                project.pop(EPISODE_TARGET_UNITS_FIELD, None)
            else:
                project[EPISODE_TARGET_UNITS_FIELD] = _require_positive_int(
                    EPISODE_TARGET_UNITS_FIELD, patch[EPISODE_TARGET_UNITS_FIELD]
                )

        if "source_language" in fields:
            if patch["source_language"] is None:
                project.pop("source_language", None)
            else:
                project["source_language"] = patch["source_language"]

        if "style_template_id" in fields:
            template_id = patch["style_template_id"]
            if template_id is None:
                # Deselect the template: also clear the expanded style prompt, so no orphan text is left
                if "style_template_id" in project:
                    del project["style_template_id"]
                    if patch.get("style") is None:
                        project["style"] = ""
            else:
                if not is_known_template(template_id):
                    raise BadRequestError("unknown_style_template", template_id=template_id)
                old_style = project.get("style_image")
                if isinstance(old_style, str) and old_style:
                    cleared_style_images.append(old_style)
                project["style_template_id"] = template_id
                project["style"] = resolve_template_prompt(template_id)
                project.pop("style_image", None)
                project.pop("style_description", None)

        if patch.get("clear_style_image"):
            old_style = project.get("style_image")
            if isinstance(old_style, str) and old_style:
                cleared_style_images.append(old_style)
            project.pop("style_image", None)
            project.pop("style_description", None)

        if "model_settings" in fields:
            if patch["model_settings"] is None:
                project.pop("model_settings", None)
            else:
                project["model_settings"] = patch["model_settings"]

        if episodes_patch is not None:
            _apply_episodes_patch(project, episodes_patch)

        for key in fields:
            if key == "clear_style_image":
                diagnostics[key] = ("clear", None) if cleared_style_images else ("noop", None)
                continue
            saved = project.get(key)
            if key in previous and key not in project:
                diagnostics[key] = ("clear", None)
            elif saved != previous.get(key):
                diagnostics[key] = ("set", saved)
            else:
                diagnostics[key] = ("noop", saved)

    if change_source is not None:
        with project_change_source(change_source):
            # Field update and the cleanup of Manifest claims affected by episode binding are done inside a single
            # project lock; returns the upgraded fields, no second load_project needed.
            project = manager.update_project_reconciling_episode_bindings(project_name, _mutate)
    else:
        project = manager.update_project_reconciling_episode_bindings(project_name, _mutate)
    return ProjectSettingsPatchResult(
        project=project,
        diagnostics=diagnostics,
        removed_remote_style=removed_remote_style,
        project_dir=project_dir,
    )


async def patch_project_settings(
    *,
    manager: ProjectManager,
    project_name: str,
    patch: Mapping[str, Any],
    capabilities: ConfigResolver | None = None,
    episodes_patch: Sequence[Any] | None = None,
    change_source: ProjectChangeSource | None = None,
    brief_null_as_empty: bool = False,
) -> ProjectSettingsPatchResult:
    """Run the shared project settings transactional write asynchronously, and reclaim zero-reference objects after removing old remote style reference images."""
    bridge = EventLoopBridge.capture()
    result = await run_sync_transaction(
        lambda: apply_project_settings_patch_sync(
            manager=manager,
            project_name=project_name,
            patch=patch,
            bridge=bridge,
            capabilities=capabilities,
            episodes_patch=episodes_patch,
            change_source=change_source,
            brief_null_as_empty=brief_null_as_empty,
        )
    )
    if result.removed_remote_style:
        try:
            await reconcile_and_collect(project_name, result.project_dir)
        except Exception:
            logger.warning("reclaiming formal objects after clearing the style picture failed project=%s", project_name, exc_info=True)
    return result


__all__ = [
    "AGENT_PROJECT_SETTINGS",
    "PROJECT_BACKEND_FIELDS",
    "PROJECT_TEXT_REASONING_FIELDS",
    "PROJECT_TEXT_VALIDATION_FIELDS",
    "SOURCE_LANGUAGE_VALUES",
    "ProjectSettingsPatchResult",
    "apply_project_settings_patch_sync",
    "coerce_project_setting_value",
    "patch_project_settings",
]
