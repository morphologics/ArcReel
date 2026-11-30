"""The project's style picture and its text analysis.

Generation never sends the style picture itself to a model: it reads the text ``style_description`` that a text model
writes from the picture. Setting the picture must not depend on a text provider, so a picture can be stored with the
analysis still to do ("pending": ``style_image`` set, ``style_description`` empty), for smooth onboarding. The analysis
runs when the episode and storyboard prompts are written (:func:`ensure_style_description` from
``ScriptGenerator.create``): a text provider is configured by that stage. Generation (pictures, videos, Director's
auditions) does not check it (owner 2026-11-30).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from pathlib import Path

from lib.infra.api_errors import BadRequestError
from lib.infra.async_thread import run_sync_transaction

logger = logging.getLogger(__name__)

# One analysis at a time per project: the tasks of a batch would otherwise each run (and pay for) the same analysis.
_locks: dict[tuple[int, str], asyncio.Lock] = {}


def style_analysis_pending(project: Mapping[str, object]) -> bool:
    """A style picture is set but its text description has not been written yet."""
    image = project.get("style_image")
    description = project.get("style_description")
    return isinstance(image, str) and bool(image.strip()) and not (isinstance(description, str) and description.strip())


async def _style_generator(project_name: str):
    """The text generator for the style analysis; raises ``BadRequestError`` when no usable text model exists."""
    from lib.backends.providers import CallPurpose
    from lib.backends.text_backends.base import TextTaskType
    from lib.backends.text_generator import TextGenerator
    from lib.config.resolver import NoAvailableProviderError, VisionCapabilityError

    try:
        return await TextGenerator.create(TextTaskType.STYLE_ANALYSIS, project_name, purpose=CallPurpose.STYLE_ANALYSIS)
    except NoAvailableProviderError as exc:
        raise BadRequestError("style_image_needs_text_provider") from exc
    except VisionCapabilityError as exc:
        raise BadRequestError(
            "vision_model_required", provider=exc.provider_id, model=exc.model_id, task=exc.task_type.value
        ) from exc


async def analyse_style_picture(project_name: str, image_path: Path) -> str:
    """Run the text model over the style picture and return the style description (usage is recorded as usual)."""
    from lib.backends.text_backends.base import ImageInput, TextGenerationRequest
    from lib.prompts.prompt_templates.builtin import builtin_templates

    generator = await _style_generator(project_name)
    result = await generator.generate(
        TextGenerationRequest(
            prompt=builtin_templates.render("text/style_analysis"), images=[ImageInput(path=image_path)]
        ),
        project_name=project_name,
    )
    return result.text


def _load_project(project_name: str, project_manager=None) -> dict | None:
    if project_manager is None:
        from lib.project.project_manager import get_project_manager

        project_manager = get_project_manager()
    try:
        return project_manager.load_project(project_name)
    except FileNotFoundError:
        return None


async def ensure_style_description(project_name: str | None) -> None:
    """Write the style description from the style picture if it is still pending; no-op otherwise.

    Runs before the episode and storyboard prompts are written. The description is saved only if the same picture is still set and still
    pending when the analysis returns, so a picture replaced or cleared meanwhile is not described with the old one.
    """
    if not project_name:
        return
    project = await asyncio.to_thread(_load_project, project_name)
    if project is None or not style_analysis_pending(project):
        return
    lock = _locks.setdefault((id(asyncio.get_running_loop()), project_name), asyncio.Lock())
    async with lock:
        project = await asyncio.to_thread(_load_project, project_name)
        if project is None or not style_analysis_pending(project):
            return
        from lib.project.project_change_hints import project_change_source
        from lib.project.project_manager import get_project_manager

        style_image = str(project["style_image"])
        image_path = get_project_manager().get_project_path(project_name) / style_image
        description = await analyse_style_picture(project_name, image_path)

        def _save() -> None:
            def _mutate(project_data: dict) -> None:
                if project_data.get("style_image") == style_image and style_analysis_pending(project_data):
                    project_data["style_description"] = description

            with project_change_source("worker"):
                get_project_manager().update_project(project_name, _mutate)

        await run_sync_transaction(_save)
        logger.info("wrote the style description of project %s from its style picture", project_name)
