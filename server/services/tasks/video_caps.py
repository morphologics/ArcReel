"""Shared exit for project-level video capability resolution.

Resolves model-level capabilities from "the video backend currently configured for the project", used by pre-enqueue
prechecks (duration option selection, Voice_Profiles injection decision). At enqueue time the task's actual
provider/model has not been resolved yet; that resolution is deferred to worker execution (see ADR-0001), so the
execution layer should use the exact result of
``server.services.tasks.generation_context.resolve_generation_context`` instead.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from lib.config.resolver import (
    ConfigResolver,
    VideoGenerationType,
    caps_generation_mode,
    duration_endpoint_fixed_reason,
    video_bucket_for_generation_mode,
)
from lib.db import async_session_factory
from lib.generation.video_request_facts import (
    ResolutionOverride,
    VideoRequestFacts,
    VideoRequestFactsFailure,
    audio_switch_conflict,
    project_video_capabilities_with_facts,
)
from lib.project.project_manager import ProjectManager
from lib.script.reference_video.request_projection import (
    ReferenceRequestFactsLookup,
    configured_reference_request_facts,
)
from lib.script.reference_video.unit_capabilities import (
    evaluate_reference_unit_capabilities,
    reference_unit_capability_payloads,
)
from lib.script.reference_video.voice_settings import VoiceRenderSettings
from lib.video_runtime.resolution import VideoRuntime, read_video_request_facts

logger = logging.getLogger(__name__)


async def storyboard_request_facts(
    project: dict, config_resolver: ConfigResolver | None = None
) -> VideoRequestFacts | VideoRequestFactsFailure:
    """分镜路线读侧的视频请求事实：按项目生成模式定桶，消费单次解析能力快照与纯同步求值。"""
    return await read_video_request_facts(
        project,
        route="storyboard",
        generation_type=video_bucket_for_generation_mode(caps_generation_mode(project)),
        resolver=config_resolver or ConfigResolver(async_session_factory),
    )


async def resolve_project_video_capabilities_and_facts(
    project: dict | None,
    *,
    generation_type: VideoGenerationType,
    config_resolver: ConfigResolver,
    resolution_override: ResolutionOverride | None = None,
    include_planning: bool = False,
) -> tuple[dict[str, Any], VideoRequestFacts]:
    """单次解析视频能力快照并同步投影项目级能力、时长档位、尾帧档位与主桶事实。"""
    read = await VideoRuntime(config_resolver).read_bucket(project, generation_type)
    return project_video_capabilities_with_facts(
        read.snapshot,
        project,
        generation_type=generation_type,
        requested_audio=read.requested_audio,
        resolution_override=resolution_override,
        include_planning=include_planning,
    )


async def resolve_project_video_capabilities(
    project: dict | None,
    *,
    generation_type: VideoGenerationType,
    config_resolver: ConfigResolver,
    resolution_override: ResolutionOverride | None = None,
    include_planning: bool = False,
) -> dict[str, Any]:
    """单次解析视频能力快照并同步投影项目级能力、时长档位与尾帧档位。"""
    payload, _ = await resolve_project_video_capabilities_and_facts(
        project,
        generation_type=generation_type,
        config_resolver=config_resolver,
        resolution_override=resolution_override,
        include_planning=include_planning,
    )
    return payload


async def resolve_agent_video_capabilities(
    project: dict,
    *,
    config_resolver: ConfigResolver,
    projects: ProjectManager,
    project_name: str,
) -> dict[str, Any]:
    """在单次设置快照会话内投影项目视频能力并标注参考生视频分桶档位，复用已解析主桶事实。"""
    generation_type = video_bucket_for_generation_mode(caps_generation_mode(project))
    async with config_resolver.session(snapshot_settings=True) as resolver:
        payload, facts = await resolve_project_video_capabilities_and_facts(
            project,
            generation_type=generation_type,
            config_resolver=resolver,
        )
        await annotate_reference_unit_tiers(
            payload,
            project,
            config_resolver=resolver,
            projects=projects,
            project_name=project_name,
            initial_facts={generation_type: facts},
        )
    return payload


def reference_request_facts_lookup(
    project: dict,
    config_resolver: ConfigResolver | None = None,
    *,
    initial_facts: Mapping[VideoGenerationType, VideoRequestFacts | VideoRequestFactsFailure] | None = None,
) -> ReferenceRequestFactsLookup:
    """Per-bucket video request fact lookup on the read side; one shared copy per request, each bucket evaluated at
    most once.
    """
    return configured_reference_request_facts(
        project,
        config_resolver or ConfigResolver(async_session_factory),
        initial_facts=initial_facts,
    )


async def reference_unit_capabilities(
    project: dict,
    project_path: Path,
    units: Iterable[dict],
    *,
    request_facts: ReferenceRequestFactsLookup,
) -> dict[str, dict[str, object]]:
    """Per-unit bucket verdicts and the options of the bucket each falls into, indexed by ``unit_id`` (the same for Web
    and Agent).
    """
    return reference_unit_capability_payloads(
        await evaluate_reference_unit_capabilities(project, project_path, units, request_facts=request_facts)
    )


def reference_script_units(projects: ProjectManager, project_name: str, project: dict) -> list[dict]:
    """Video units of all registered scripts of a reference-to-video project; non-reference routes have no video units.

    Read only, no write-back of existing migrations. Episodes whose script file is missing are skipped: that means
    the episode has not produced a script yet, not a capability problem; episodes that cannot be read or parsed are
    likewise skipped and logged, so one corrupt episode does not bring down the whole capability query.
    """
    if project.get("generation_mode") != "reference_video":
        return []
    units: list[dict] = []
    for episode in project.get("episodes") or []:
        script_file = episode.get("script_file") if isinstance(episode, dict) else None
        if not script_file:
            continue
        try:
            script = projects.load_script_readonly(project_name, script_file)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            logger.warning("Capability annotation skipped unreadable script %s/%s: %s", project_name, script_file, exc)
            continue
        units.extend(unit for unit in script.get("video_units") or [] if isinstance(unit, dict))
    return units


def video_facts_problem(failure: VideoRequestFactsFailure) -> dict:
    return failure.problem_payload()


def facts_duration_endpoint_fixed(result: VideoRequestFacts | VideoRequestFactsFailure) -> bool:
    """Whether the duration of this bucket is fixed by the endpoint; False when evaluation fails (unknown is not
    misreported).
    """
    return isinstance(result, VideoRequestFacts) and result.duration_endpoint_fixed


async def annotate_reference_unit_tiers(
    payload: dict,
    project: dict,
    *,
    config_resolver: ConfigResolver | None,
    projects: ProjectManager,
    project_name: str,
    initial_facts: Mapping[VideoGenerationType, VideoRequestFacts | VideoRequestFactsFailure] | None = None,
) -> None:
    """Add effective duration tiers only for episode reference-video units.

    ``supported_durations`` remains the model-declared full set. The annotation
    gives script authors the narrower execution tiers for units with and without
    references, plus ``units``: the server-side bucket, tiers and reference split
    of every formal unit, keyed by ``unit_id``; ad projects do not use this
    duration enumeration.
    """
    if payload.get("generation_mode") != "reference_video" or payload.get("content_mode") == "ad":
        return
    durations = [int(d) for d in payload.get("supported_durations") or []]
    if not durations and not payload.get("duration_endpoint_fixed"):
        return
    request_facts = reference_request_facts_lookup(project, config_resolver, initial_facts=initial_facts)
    with_ref_facts = await request_facts("r2v")
    without_ref_facts = await request_facts("i2v")
    project_path, units = await asyncio.to_thread(
        lambda: (projects.get_project_path(project_name), reference_script_units(projects, project_name, project))
    )
    unit_capabilities = await reference_unit_capabilities(
        project,
        project_path,
        units,
        request_facts=request_facts,
    )
    with_refs_fixed = facts_duration_endpoint_fixed(with_ref_facts)
    without_refs_fixed = facts_duration_endpoint_fixed(without_ref_facts)
    payload["reference_unit_durations"] = {
        "with_references": (
            list(with_ref_facts.allowed_durations) if isinstance(with_ref_facts, VideoRequestFacts) else []
        ),
        "with_references_endpoint_fixed": with_refs_fixed,
        "with_references_endpoint_fixed_reason": duration_endpoint_fixed_reason(with_refs_fixed),
        "without_references": (
            list(without_ref_facts.allowed_durations) if isinstance(without_ref_facts, VideoRequestFacts) else None
        ),
        "without_references_endpoint_fixed": without_refs_fixed,
        "without_references_endpoint_fixed_reason": duration_endpoint_fixed_reason(without_refs_fixed),
        "excluded": (
            dict(without_ref_facts.excluded_durations) if isinstance(without_ref_facts, VideoRequestFacts) else None
        ),
        "problem": None if isinstance(without_ref_facts, VideoRequestFacts) else video_facts_problem(without_ref_facts),
        "units": unit_capabilities,
    }


async def project_video_caps(
    project: dict,
    *,
    degraded_to: str,
    generation_type: VideoGenerationType | None = None,
) -> dict:
    """Model-level capabilities of the project video backend; on resolution failure a partial dict is returned
    (possibly only ``requested_generate_audio``), and each caller degrades on its own.

    ``degraded_to`` is only used for logging, saying what behavior this resolution failure makes the caller degrade
    to. When ``generation_type`` is not given the bucket is decided by the project generation mode; when given, the
    specified bucket is resolved (the read side that takes options / prices for video units without reference images
    inside reference-to-video from the i2v bucket). ``requested_generate_audio`` is resolved independently of the
    capability API (see the implementation comment below); on double failure that key is ``False``.
    """
    resolver = ConfigResolver(async_session_factory)
    bucket = generation_type or video_bucket_for_generation_mode(caps_generation_mode(project))
    try:
        return await resolve_project_video_capabilities(
            project,
            generation_type=bucket,
            config_resolver=resolver,
        )
    except (ValueError, SQLAlchemyError) as exc:
        logger.info("Could not resolve video_capabilities, %s: %s", degraded_to, exc)
        caps: dict = {}
        # requested_generate_audio does not depend on the capability API and is resolved independently: a capability
        # resolution failure must not also drop the user's silent intent back to the default True, otherwise the
        # preview would miss sending ref_warn_silent_episode and diverge from the execution layer.
        try:
            caps["requested_generate_audio"] = await resolver.video_generate_audio_for_project(project)
        except (ValueError, SQLAlchemyError) as inner_exc:
            logger.info("Separate resolution of video_generate_audio also failed, %s: %s", degraded_to, inner_exc)
            caps["requested_generate_audio"] = False
        return caps


class AudioSwitchConflict(ValueError):
    """The intent to turn audio off falls on a model whose final output always has sound; the message is for the Agent
    to relay, and the attributes let the UI render by display name.
    """

    def __init__(self, provider_id: str, model_id: str) -> None:
        super().__init__(
            f"The final output of {provider_id}/{model_id} always has sound, so audio cannot be turned off; "
            "ask the user to switch audio back on in settings and retry (the current setting still produces sound, "
            "but drops the voice constraints)"
        )
        self.provider_id = provider_id
        self.model_id = model_id


async def resolve_audio_switch_conflict(project: dict, generation_type: VideoGenerationType) -> tuple[str, str] | None:
    """Whether the project's "audio off" intent falls on a model that cannot receive an audio track switch; returns
    ``(provider, model)`` on conflict.

    Models whose output always has sound (audio track form ``always_on``) have no audio switch to send in the
    request, so the off intent cannot reach the provider, yet it makes the orchestration layer drop all voice
    constraints along the silent path: the user gets a final cut with sound but without voice constraints. Each
    video generation submission entry point rejects before enqueueing based on this; the WebUI and Agent paths share
    this one criterion.

    The criterion reads the video request facts of the given bucket. Resolution failure still lets it through, to be
    handled by other capability prechecks.
    """
    # A module-level binding would fix the factory at import time; here it is deferred to call time and taken from
    # lib.db so tests can replace it.
    from lib.db import async_session_factory

    resolver = ConfigResolver(async_session_factory)
    try:
        result = await read_video_request_facts(
            project,
            route="reference_video" if project.get("generation_mode") == "reference_video" else "storyboard",
            generation_type=generation_type,
            resolver=resolver,
        )
        if isinstance(result, VideoRequestFactsFailure) or audio_switch_conflict(result) is None:
            return None
    except (ValueError, SQLAlchemyError):
        return None
    return result.provider_id, result.model_id


async def assert_audio_switch_supported(
    project: dict,
    generation_type: VideoGenerationType,
    *,
    request_facts: VideoRequestFacts | VideoRequestFactsFailure | None = None,
) -> None:
    """Audio switch precheck before the Agent enqueues video; raises :class:`AudioSwitchConflict` on conflict.

    Same source of criterion as the WebUI entry point ``server.routers._validators.require_audio_switch_supported``
    (:func:`resolve_audio_switch_conflict`); the only difference is the exit: the message here is for the Agent to
    relay and does not go through Translator.
    """
    if request_facts is None:
        conflict = await resolve_audio_switch_conflict(project, generation_type)
    elif isinstance(request_facts, VideoRequestFacts) and audio_switch_conflict(request_facts) is not None:
        conflict = request_facts.provider_id, request_facts.model_id
    else:
        conflict = None
    if conflict is None:
        return
    raise AudioSwitchConflict(*conflict)


async def resolve_project_is_silent(project: dict) -> bool:
    """Whether this episode is inaudible, used to decide before drama Voice_Profiles injection.

    The two silent paths (class C tiers whose model produces no audio, audio turned off for this episode) are the
    same in product terms; the criterion comes from ``VoiceRenderSettings.is_silent``, the same source as the
    reference-to-video render layer and the execution layer
    ``server.services.tasks.generation_context.VideoLaneResult.is_silent``.

    When capability resolution fails, the tier degrades to ``soft`` on the principle "no signal is not judged truly
    silent", while the silent switch is resolved independently by ``project_video_caps`` (only a double failure
    lands on ``False``); that is, when resolution fails across the board it is treated as silent, preferring to
    inject less voice style rather than treat audio the user turned off as audible.
    """
    caps = await project_video_caps(project, degraded_to="Voice_Profiles not injected (silent fallback)")
    return VoiceRenderSettings.from_caps(caps).is_silent
