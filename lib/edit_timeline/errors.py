"""Domain errors for edit timeline commands: problem codes are stable; HTTP and Agent tools each map them."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

type EditTimelineErrorCode = Literal[
    "project_not_found",
    "episode_not_found",
    "script_invalid",
    "timeline_not_found",
    "revision_not_found",
    "timeline_name_invalid",
    "timeline_name_conflict",
    "timeline_invalid",
    "operation_invalid",
    "revision_conflict",
    "revision_summary_invalid",
    "revision_unchanged",
]


class EditTimelineError(Exception):
    """An edit timeline command cannot complete; ``code`` is for adapter mapping, ``params`` carries locating info."""

    def __init__(self, code: EditTimelineErrorCode, message: str, **params: Any) -> None:
        super().__init__(message)
        self.code: EditTimelineErrorCode = code
        self.params = params


# Creator-facing error codes -> translation keys: project and episode reuse the generic keys. Restore's revision_unchanged occurs on both sides.
# Batch-edit errors (revision_conflict, operation_invalid, revision_summary_invalid) reach creators too since the
# web UI writes operations (the Edit view's clip menu, the shots strip's leave-out): their messages are generic.
_MESSAGE_KEYS: dict[str, str] = {
    "project_not_found": "project_not_found",
    "episode_not_found": "episode_not_found",
    "timeline_not_found": "edit_timeline_not_found",
    "revision_not_found": "edit_timeline_revision_not_found",
    "revision_unchanged": "edit_timeline_revision_unchanged",
    "timeline_name_conflict": "edit_timeline_name_conflict",
    "timeline_name_invalid": "edit_timeline_name_invalid",
    "script_invalid": "edit_timeline_script_invalid",
    "timeline_invalid": "edit_timeline_invalid",
    "revision_conflict": "edit_timeline_revision_conflict",
    "operation_invalid": "edit_timeline_operation_invalid",
    "revision_summary_invalid": "edit_timeline_operation_invalid",
}


def edit_timeline_message(code: str, params: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Translation key and interpolation params for an error code; None when it is not a creator-facing edit timeline error code."""
    key = _MESSAGE_KEYS.get(code)
    if key is None:
        return None
    values = dict(params)
    if "project" in values:
        values["name"] = values.pop("project")
    return key, values


__all__ = ["EditTimelineError", "EditTimelineErrorCode", "edit_timeline_message"]
