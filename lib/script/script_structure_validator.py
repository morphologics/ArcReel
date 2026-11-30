"""Script structure validator (pure function).

Converges the question "is a script dict structurally well-formed" into one place: feed in a dict, get back a
`ValidationResult`, no disk reads, no dependency on project state. The unified write entry, tests and future write surfaces all reuse it.

It validates against the structural Pydantic models (`lib.script.script_models`), not the FS-aware `DataValidator`
-- the latter reads disk and rejects legitimate half-finished drafts (storyboard images not yet generated). The models already
encode all structural constraints (required fields, `duration_seconds` range, id format, prompt shape, reference unit
shots<->duration consistency); this validator only "picks the right model by mode" and converts Pydantic's `ValidationError`
into `ValidationResult`, without duplicating any constraint -- a model change is a validation change (single source of truth).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ValidationError
# pydantic does not re-export ErrorDetails at top level, so we have to depend on pydantic-core directly.
from pydantic_core import ErrorDetails

from arcreel_market_core.validation_messages import ValidationMessage
from lib.infra.validation_messages import ValidationResult
from lib.script.script_models import (
    AdEpisodeScript,
    DramaEpisodeScript,
    NarrationEpisodeScript,
    ReferenceVideoScript,
)
from lib.script.script_skeleton import resolve_script_kind


class ScriptStructureValidationError(ValueError):
    """Script structure validation failed. Carries a `ValidationResult` for the router to turn into an i18n 4xx response."""

    def __init__(self, result: ValidationResult) -> None:
        self.result = result
        super().__init__("; ".join(result.errors) or "script structure invalid")


_KIND_MODEL: dict[str, type[BaseModel]] = {
    "video_units": ReferenceVideoScript,
    "scenes": DramaEpisodeScript,
    "segments": NarrationEpisodeScript,
    "shots": AdEpisodeScript,
}


def _select_model(script: dict[str, Any]) -> type[BaseModel]:
    """Decide which script model to use by mode; the decision logic is centralized in `script_skeleton.resolve_script_kind` (evidence-based
    resolution, single source of truth, shared with the editing core and the unified write entry's metadata recomputation, no drift);
    the kind -> model mapping (`_KIND_MODEL`) stays local (models are not in the registry).

    The decision is **data shape first** (see the `resolve_script_kind` docstring): it routes to reference only when video_units
    alone exists, otherwise by content_mode -> segments/scenes (a drama with empty scenes still goes to DramaEpisodeScript).
    ``generation_mode`` does not take part -- the caller-side generation paths (server/media_tools/videos.py etc.) branch on
    generation_mode themselves; this function only decides which Pydantic model **structure validation** uses.
    """
    return _KIND_MODEL[resolve_script_kind(script)]


def _format_error(err: ErrorDetails) -> str:
    loc = ".".join(str(part) for part in err.get("loc", ()))
    msg = err.get("msg", "")
    return f"{loc}: {msg}" if loc else str(msg)


def validate_script_structure(script: dict[str, Any]) -> ValidationResult:
    """Validate that a script dict is structurally well-formed; return `ValidationResult`.

    Pure function: no disk reads, no file reference checks, no checks of character/scene name consistency across project.json
    (those are the archive-layer job of `DataValidator.validate_project_tree`).
    """
    model = _select_model(script)
    try:
        model.model_validate(script)
    except ValidationError as exc:
        # Pydantic errors are already finished text (no translatable structure); they are merged into the same message carrier via the literal channel.
        return ValidationResult(
            valid=False,
            error_messages=[ValidationMessage.literal(_format_error(e)) for e in exc.errors()],
        )
    return ValidationResult(valid=True)
