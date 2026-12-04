"""Structured task-failure encoding for the generation worker.

The worker (lib layer) stores a machine-stable reason in ``Task.error_message``
instead of locale-locked text: a ``[code]`` token optionally followed by a JSON
object of parameters. The tasks API serialization path renders that reason via
the request Translator on read, so the same failed task shows zh/en/vi text per
``Accept-Language``.

Anything that is not a recognised ``[code]`` form — raw provider exception text
(``str(exc)``), or legacy rows written before this format — passes through
verbatim, so no stored reason is ever lost or mis-parsed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from lib.custom_provider.comfyui.artifacts import expected_suffixes_text
from lib.i18n import render_generation_input_error, render_message
from lib.i18n.display_names import DisplayNames
from lib.infra.error_params import (
    is_validation_message,
    nested_detail_slots,
    params_budget,
    shrink_json_strings,
    shrinkable_copy,
)

# Backend capability rejections (``ImageCapabilityError`` / ``VideoCapabilityError`` /
# ``ReferencePayloadFloorError``). Their ``.code`` is already an ``errors`` catalog key,
# so the mapping below is identity — no prefix indirection. Enumerated rather than
# derived so an unregistered code fails fast; ``tests/integration/lib/generation/test_task_failure_capability.py``
# AST-scans the raise sites and fails CI when a new code is added without registering it.
CAPABILITY_FAILURE_CODES: frozenset[str] = frozenset(
    {
        "image_aspect_ratio_not_supported",
        "image_capability_missing_i2i",
        "image_capability_missing_t2i",
        "image_dashscope_4k_t2i_only",
        "image_endpoint_mismatch_no_i2i",
        "image_endpoint_mismatch_no_t2i",
        "image_kling_api_key_required",
        "image_reference_images_exceeded",
        "image_reference_images_unreadable",
        "image_resolution_not_supported",
        "image_seedream_edits_unavailable",
        "ref_payload_floor_exceeded",
        "video_capability_missing_t2v",
        "video_duration_invalid",
        "video_duration_not_supported",
        "video_end_image_requires_start_image",
        "video_end_image_unreadable",
        "video_first_frame_unsupported",
        "video_kling_api_key_required",
        "video_last_frame_requires_pro",
        "video_last_frame_unsupported",
        "video_prompt_too_long",
        "video_reference_images_exceeded",
        "video_reference_images_required",
        "video_reference_images_unreadable",
        "video_reference_images_unsupported",
        "video_reference_images_with_frames_unsupported",
        "video_reference_resolution_unsupported",
        "video_reference_audio_duration_exceeded",
        "video_reference_audio_exceeded",
        "video_reference_audio_format_unsupported",
        "video_reference_audio_slots_insufficient",
        "video_reference_audio_unreadable",
        "video_reference_audio_unsupported",
        "video_reference_route_audio_unsupported",
        "video_aspect_ratio_not_supported",
        "video_audio_switch_not_supported",
        "video_resolution_not_supported",
        "video_start_image_unreadable",
    }
)

# Blocking codes emitted by ``ReferenceUnitRequestProjector``. The executor raises the
# canonical ``ProjectionProblem`` through ``ReferenceProjectionBlockedError``; this
# registry only authorizes those same codes for the persisted task-failure envelope.
REFERENCE_PROJECTION_FAILURE_CODES: frozenset[str] = frozenset(
    {
        "reference_asset_missing",
        "reference_asset_unregistered",
        "reference_capability_changed",
        "reference_capability_unavailable",
        "needs_replan",
        "reference_duration_confirmation_required",
        "reference_supported_durations_incompatible",
        "reference_supported_durations_invalid",
        "reference_supported_durations_missing",
        "video_audio_switch_not_supported",
        "video_capability_missing_i2v",
        "video_capability_missing_r2v",
        "video_capability_reference_unavailable",
    }
)

# When a generation input is refused (``lib.artifacts.generation_input.InputRefused``), the first gap code the executor
# raises via the server-side translation function; the same gap may also appear in the reference-to-video projection,
# and where the two registries overlap they are merged as a set.
GENERATION_INPUT_FAILURE_CODES: frozenset[str] = frozenset(
    {
        "asset_description_required",
        "asset_original_missing",
        "derivative_description_required",
        "derivative_owner_sheet_missing",
        "reference_asset_missing",
        "reference_asset_unregistered",
        "script_prompt_pending",
    }
)

# Problem codes of the storyboard-route family when evaluating video request facts (``lib.generation.video_request_facts``)
# fails: the executor blocks via ``VideoRequestFactsError`` and persists the original code, same code as the precheck.
# Codes of the reference-route family and the bucket capability gate are already registered above.
VIDEO_REQUEST_FACTS_FAILURE_CODES: frozenset[str] = frozenset(
    {
        "video_duration_end_frame_not_supported",
        "video_end_frame_durations_incompatible",
        "video_audio_switch_not_supported",
        "video_capability_unavailable",
        "video_supported_durations_incompatible",
        "video_supported_durations_invalid",
        "video_supported_durations_missing",
    }
)

PROVIDER_ASSET_FAILURE_CODES: frozenset[str] = frozenset(
    {
        "provider_asset_link_failed",
        "provider_asset_link_processing",
        "provider_input_asset_rejected_at",
        "provider_input_image_rejected",
        "provider_input_image_rejected_at",
    }
)

# Stable failure code -> i18n errors key. The code is agent-facing and persisted
# in the DB; the key resolves to zh/en/vi templates rendered at read time.
FAILURE_CODE_KEYS: dict[str, str] = {
    "submit_gateway_ambiguous": "submit_gateway_ambiguous",
    "reasoning_effort_unsupported_with_allowed": "reasoning_effort_unsupported_with_allowed",
    "reasoning_effort_unsupported_none": "reasoning_effort_unsupported_none",
    "text_wait_timeout": "text_wait_timeout",
    "text_default_model_not_set": "text_default_model_not_set",
    "audio_default_model_not_set": "audio_default_model_not_set",
    "image_default_model_not_set": "image_default_model_not_set",
    "video_default_model_not_set": "video_default_model_not_set",
    "internal_server_error": "internal_server_error",
    **{code: code for code in CAPABILITY_FAILURE_CODES},
    **{code: code for code in REFERENCE_PROJECTION_FAILURE_CODES},
    **{code: code for code in GENERATION_INPUT_FAILURE_CODES},
    **{code: code for code in VIDEO_REQUEST_FACTS_FAILURE_CODES},
    **{code: code for code in PROVIDER_ASSET_FAILURE_CODES},
    "provider_unsupported_media": "task_fail_provider_unsupported_media",
    "narration_tts_voice_invalid": "narration_tts_voice_invalid",
    "narration_tts_voice_required": "narration_tts_voice_required",
    "narration_tts_speed_invalid": "narration_tts_speed_invalid",
    "narration_tts_speed_out_of_range": "narration_tts_speed_out_of_range",
    "ark_agent_plan_tts_access_denied": "ark_agent_plan_tts_access_denied",
    "ark_agent_plan_tts_failed": "ark_agent_plan_tts_failed",
    "ark_agent_plan_tts_incomplete": "ark_agent_plan_tts_incomplete",
    "ark_agent_plan_tts_unreachable": "ark_agent_plan_tts_unreachable",
    # The style picture still needs its text analysis and no usable text model is configured
    # (lib/project/style_analysis.py).
    "style_image_needs_text_provider": "style_image_needs_text_provider",
    "vision_model_required": "vision_model_required",
    # A built-in provider's model reference is not in the model list (delisted or renamed): the reference is kept as is, for the user to choose again.
    "model_not_in_provider_catalog": "model_not_in_provider_catalog",
    "model_not_selected": "model_not_selected",
    "model_discontinued": "model_discontinued",
    # Deterministic upstream 4xx rejection. provider_reason in params is upstream's original text, redacted and truncated,
    # deliberately kept out of the translation template: it should not be translated, the read side shows it as is from a separate field.
    "provider_rejected": "task_fail_provider_rejected",
    "dispatch_provider_requeue_failed": "task_fail_dispatch_provider_requeue_failed",
    # The project was deleted while the task was running: the task gives up saving, see lib.project.task_project_claim.
    "project_deleted_during_task": "task_fail_project_deleted_during_task",
    "restart_lost_image": "task_fail_restart_lost_image",
    "restart_lost_audio": "task_fail_restart_lost_audio",
    "restart_lost_text": "task_fail_restart_lost_text",
    "restart_lost_render": "task_fail_restart_lost_render",
    "restart_lost_no_job_id": "task_fail_restart_lost_no_job_id",
    "restart_lost_resume_no_job_id": "task_fail_restart_lost_resume_no_job_id",
    "resume_unsupported_provider": "task_fail_resume_unsupported_provider",
    "resume_unsupported_capacity_zero": "task_fail_resume_unsupported_capacity_zero",
    "resume_unsupported_detail": "task_fail_resume_unsupported_detail",
    "resume_expired_detail": "task_fail_resume_expired_detail",
    "resume_endpoint_changed_detail": "task_fail_resume_endpoint_changed_detail",
    "declarative_template_render_failed": "task_fail_declarative_template_render_failed",
    "declarative_response_extract_failed": "task_fail_declarative_response_extract_failed",
    "declarative_image_save_failed": "task_fail_declarative_image_save_failed",
    "comfyui_reference_audio_invalid": "task_fail_comfyui_reference_audio_invalid",
    "comfyui_aspect_ratio_unmapped": "task_fail_comfyui_aspect_ratio_unmapped",
    # Graph adjustment failure when reference images or first/end frames are insufficient: the cascade reached the artifact node, and this workflow's output itself depends on that image.
    "comfyui_image_drop_unsupported": "task_fail_comfyui_image_drop_unsupported",
    "comfyui_upload_failed": "task_fail_comfyui_upload_failed",
    "comfyui_node_errors": "task_fail_comfyui_node_errors",
    "comfyui_job_lost": "task_fail_comfyui_job_lost",
    "comfyui_execution_error": "task_fail_comfyui_execution_error",
    "comfyui_interrupted": "task_fail_comfyui_interrupted",
    "comfyui_output_missing": "task_fail_comfyui_output_missing",
    # The image provider responded successfully but returned no image (mostly content safety filtering): see ImageOutputMissingError.
    "image_output_missing": "task_fail_image_output_missing",
    # The returned image format cannot be converted to a bitmap (e.g. vector SVG): see ImageOutputFormatError.
    "image_output_format_unsupported": "task_fail_image_output_format_unsupported",
    "comfyui_output_type_mismatch": "task_fail_comfyui_output_type_mismatch",
    "comfyui_output_container_mismatch": "task_fail_comfyui_output_container_mismatch",
    "artifact_download_failed": "task_fail_artifact_download_failed",
    "restart_lost_checkpoint_no_job_id": "task_fail_restart_lost_checkpoint_no_job_id",
    "execution_identity_unrecoverable": "task_fail_execution_identity_unrecoverable",
    # ScriptEditError.key is itself an errors.py key (see lib/script/script_editor.py); no prefix indirection needed.
    "script_edit_error": "script_edit_error",
    "script_edit_items_not_list": "script_edit_items_not_list",
    "script_edit_unit_lists_invalid": "script_edit_unit_lists_invalid",
    "script_edit_generated_assets_invalid": "script_edit_generated_assets_invalid",
    # Cascade failure (TaskRepository._cascade_failed_queued): reason stores, nested, the failure reason of the dependency
    # task that caused the cascade (possibly another structured encoded string), expanded recursively when rendering, see render_failure.
    "cascade_blocked_dependency": "task_fail_cascade_blocked_dependency",
}

# A structured reason is ``[code]`` optionally followed by a single space and a
# (non-JSON tail) and arbitrary exception text never match. DOTALL keeps the JSON
# group matching even if a param value contains an escaped newline.
_STRUCTURED_RE = re.compile(r"^\[(\w+)\](?:[ ](\{.*\}))?$", re.DOTALL)

CASCADE_FAILURE_CODE = "cascade_blocked_dependency"

_MAX_CASCADE_UNWRAP = 100


def encode_failure(code: str, /, **params: Any) -> str:
    """Encode a known failure code (+ params) into the stored machine string.

    ``[code]`` when there are no params, otherwise ``[code] {sorted-json}``.
    Raises ``KeyError`` for codes not declared in :data:`FAILURE_CODE_KEYS`, so a
    typo fails fast at the call site instead of silently storing an unrenderable
    reason.

    Param values are stringified when not JSON-native (``default=str``): capability
    codes carry whatever the caller rejected — e.g. ``video_duration_invalid`` echoes
    the raw payload value — and a failed task must still record a reason rather than
    have encoding raise inside the failure path.
    """
    if code not in FAILURE_CODE_KEYS:
        raise KeyError(f"unknown failure code: {code!r}")
    if params:
        return f"[{code}] {json.dumps(params, ensure_ascii=False, sort_keys=True, default=str)}"
    return f"[{code}]"


def collapse_cascade_reason(reason: str) -> str:
    """Collapse a nested cascade reason to the innermost root cause; call before cascade encoding.

    Wrapping layer by layer makes the string grow almost exponentially: each layer re-encodes the whole previous envelope
    into JSON, escaping doubles the length, and around seven layers it bursts the persistence budget; trimming can only cut
    characters from the tail, cutting the inner envelope mid-JSON -- the outer layer still parses, but the read side embeds
    the broken inner layer as plain text verbatim into the localised message.

    Intermediate layers only carry "the id of another task that was also blocked"; what the user can act on is the direct
    dependency and the root cause, and the former is kept by the outer layer's own ``dependency_task_id``. After collapsing,
    the string length is independent of dependency chain depth.
    """
    seen = 0
    while True:
        parsed = parse_failure(reason)
        if parsed is None or parsed[0] != CASCADE_FAILURE_CODE:
            return reason
        nested = parsed[1].get("reason")
        if not isinstance(nested, str):
            return reason
        reason = nested
        seen += 1
        if seen > _MAX_CASCADE_UNWRAP:
            # Normal chains never reach this depth (they are collapsed before bursting the budget). Actually hitting it means a
            # malformed or artificial deep string; stop right there: return the current layer, don't spin on the persistence path.
            return reason


def bound_reason(reason: str, limit: int) -> str:
    """Trim ``reason`` to within ``limit`` characters; call before cascade failure encoding.

    Truncating a valid ``[code] {params}`` structured string by characters directly would cut off the JSON tail, so
    :func:`render_failure` cannot parse it and the original text leaks untranslated to the UI (e.g. the ``detail``
    parameter of ``resume_expired_detail`` comes from a remote error response and can be thousands of characters long).
    This first trims the longest string parameter in the structured string, so it is still a valid ``[code] {params}``
    after re-encoding; for unstructured text or when still over the limit after trimming, fall back to raw character truncation.

    Overlong non-string parameters are first degraded to their own JSON text before taking part in trimming: container
    values can blow the budget too -- ``video_duration_invalid`` echoes the raw config value the caller rejected, which an
    imported or hand-edited ``project.json`` can make a big array -- and native JSON types don't pass through
    ``default=str``, so with no string parameter to narrow it would fall back to a bare slice, cutting the envelope mid-JSON.

    Trimming iterates to convergence on the actual re-encoded length, rather than a difference computed once: characters
    like ``"`` and ``\\`` take two columns after JSON escaping, so the excess length is not equal to the raw character count,
    and a one-shot estimate would misjudge a narrowable parameter as uncuttable.
    """
    if len(reason) <= limit:
        return reason
    match = _STRUCTURED_RE.match(reason)
    if match is None:
        return reason[:limit]
    code = match.group(1)
    if code not in FAILURE_CODE_KEYS:
        return reason[:limit]
    raw_params = match.group(2)
    if not raw_params:
        return reason[:limit]
    try:
        parsed = json.loads(raw_params)
    except (ValueError, RecursionError):
        # Malformed JSON, and params nested so deep that ``json.loads`` itself hits the recursion limit. Trimming happens on the
        # persistence path, and an escaping exception would leave the task stuck in running, so treat both as unparsable and fall back to character truncation.
        return reason[:limit]
    if not isinstance(parsed, dict):
        return reason[:limit]
    params = shrinkable_copy(parsed)

    gaps = parsed.get("gaps")
    kept_gaps: dict[str, dict[str, Any]] = {}
    if (
        code in GENERATION_INPUT_FAILURE_CODES
        and isinstance(gaps, list)
        and all(
            isinstance(gap, dict)
            and isinstance(gap.get("code"), str)
            and gap["code"] in GENERATION_INPUT_FAILURE_CODES
            and isinstance(gap.get("name"), str)
            and gap.get("asset_type") in (None, "character", "scene", "prop", "product")
            for gap in gaps
        )
    ):
        # When over the limit, keep one gap per reason plus the omitted count; machine codes and grouping structure don't take part in string trimming.
        for gap in gaps:
            kept_gaps.setdefault(gap["code"], {key: gap.get(key) for key in ("code", "asset_type", "name")})
        params["gaps"] = list(kept_gaps.values())
        omitted = parsed.get("gaps_omitted", 0)
        params["gaps_omitted"] = (omitted if isinstance(omitted, int) else 0) + len(gaps) - len(kept_gaps)

    shrinkable: list[tuple[dict[str, Any], str]] = [
        (params, key) for key, value in params.items() if isinstance(value, str)
    ]
    shrinkable.extend((gap, "name") for gap in kept_gaps.values())
    shrinkable.extend(nested_detail_slots(params))
    if not shrinkable:
        return reason[:limit]

    if not shrink_json_strings(params, shrinkable, params_budget(code, limit)):
        # All string parameters shaved empty and still over the limit means the budget can't even hold the envelope skeleton; only character truncation remains.
        return reason[:limit]
    return encode_failure(code, **params)


#: The two failure codes whose message includes "the extensions this endpoint should produce"; the list is computed at render time from the persisted media_type.
_COMFYUI_ARTIFACT_MISMATCH_CODES = frozenset({"comfyui_output_type_mismatch", "comfyui_output_container_mismatch"})


def failure_message_key(code: str, params: Mapping[str, Any]) -> str:
    """已登记失败码的文案 key。``model_discontinued`` 按参数里有没有下线日期与后继，选用省去对应一句的文案。"""
    key = FAILURE_CODE_KEYS[code]
    if code == "model_discontinued":
        if not params.get("shutdown_date"):
            key += "_undated"
        if not params.get("successor"):
            key += "_no_successor"
    return key


def render_failure(error_message: str | None, translate: Callable[..., str], names: DisplayNames) -> str | None:
    """Render a stored failure reason for display via the request Translator.

    Recognised ``[code]`` / ``[code] {params}`` strings render to localized text; cascade
    reasons nest the upstream reason in their ``reason`` param and are expanded
    recursively, so it is localized too. Everything else (raw exception text, legacy rows,
    malformed payloads) passes through unchanged.

    Cascade nesting is self-limiting: each layer re-encodes the previous envelope into JSON,
    so escaping makes the string grow super-linearly and the write side caps it well before
    the depth could threaten the recursion limit.

    Provider and model IDs in the params render as display names from ``names``; the stored
    params keep the IDs.

    The two ComfyUI artifact-mismatch codes take their ``expected`` extension list from the
    stored ``media_type`` here rather than from the row: the list is a projection of a static
    whitelist, so every stored row — including those written before the text listed it —
    renders with the whitelist this build actually enforces.
    """
    if not error_message:
        return error_message
    parsed = parse_failure(error_message)
    if parsed is None:
        return error_message
    code, params = parsed
    if code == CASCADE_FAILURE_CODE:
        nested_reason = params.get("reason")
        if isinstance(nested_reason, str):
            params = {**params, "reason": render_failure(nested_reason, translate, names)}
    if code in {"declarative_template_render_failed", "declarative_response_extract_failed"}:
        detail = params.get("detail")
        if is_validation_message(detail):
            params = {**params, "detail": render_message(detail["key"], detail["params"], translate, names)}
    if code in _COMFYUI_ARTIFACT_MISMATCH_CODES:
        media_type = params.get("media_type")
        params = {**params, "expected": expected_suffixes_text(media_type if isinstance(media_type, str) else "")}
    return render_generation_input_error(failure_message_key(code, params), params, translate, names)


def parse_failure(error_message: str | None) -> tuple[str, dict[str, Any]] | None:
    """Split a registered ``[code] {params}`` into machine code and parameters; raw/malformed reasons return ``None``."""
    if not error_message:
        return None
    match = _STRUCTURED_RE.match(error_message)
    if match is None:
        return None
    code = match.group(1)
    if code not in FAILURE_CODE_KEYS:
        return None
    raw_params = match.group(2)
    if not raw_params:
        return code, {}
    try:
        parsed = json.loads(raw_params)
    except (ValueError, RecursionError):
        # Malformed JSON, and payloads nested so deep that ``json.loads`` itself hits the recursion limit. Rendering happens
        # inside an HTTP request, and an escaping exception means a 500, so treat both as unrecognised: the caller passes it through as is, and the reason is not lost.
        return None
    if not isinstance(parsed, dict):
        return None
    return code, parsed
