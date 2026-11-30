"""Shared mapping of whole-source file changes (``SourceFileChangeOutcome`` / ``SourceFileChangeError``) -> HTTP
responses.

Commands come out of two routers, ``episodes_view`` (the file bar of the "episodes" view) and ``files`` (upload,
write by file name and delete source files); the same result gets the same response shape.
"""

from collections.abc import Callable, Mapping
from typing import Any

from fastapi import HTTPException

from lib.episode.source_file_changes import (
    SourceFileChangeError,
    SourceFileChangeOutcome,
    render_source_file_impact_text,
)
from lib.infra.async_thread import run_sync_transaction
from server.i18n import Translator
from server.routers.episode_management import episode_has_active_tasks

_STATUS: dict[str, int] = {
    "source_file_not_found": 404,
    "source_file_unreadable": 422,
    "source_text_empty": 422,
}


def source_file_change_payload(
    outcome: SourceFileChangeOutcome, project: Mapping[str, Any], _t: Translator
) -> dict[str, Any]:
    """Returns ``status=applied`` when executed; when confirmation is needed, returns the server-written list of
    affected episodes and its ``revision``.

    ``project`` must be the project before the change; episodes in the confirmation list are referred to by their
    pre-change title or episode order.
    """
    impact = outcome.impact.to_dict()
    if outcome.applied:
        return {"status": "applied", "impact": impact}
    text = render_source_file_impact_text(impact, project, _t)
    return {"status": "confirmation_required", "impact": {**impact, "text": text}, "revision": outcome.revision}


def source_file_change_http_error(exc: SourceFileChangeError, _t: Translator) -> HTTPException:
    return HTTPException(status_code=_STATUS.get(exc.code, 409), detail=_t(f"source_file_change_{exc.code}"))


async def ensure_no_displaced_tasks(
    project_name: str,
    revision: str | None,
    preview: Callable[[], SourceFileChangeOutcome],
    _t: Translator,
) -> None:
    """Before executing with a ``revision``, recompute the list of affected episodes with ``preview`` (the command's
    ``dry_run``).

    Returns 409 without writing when the list matches the confirmed one but episodes to be retired or removed still
    have queued or running tasks. Without a ``revision``, or when the list has changed, do not block; let the
    command itself return the confirmation.
    """
    if revision is None:
        return
    outcome = await run_sync_transaction(preview)
    if outcome.revision != revision:
        return
    for episode in (*outcome.impact.retired, *outcome.impact.removed):
        if await episode_has_active_tasks(project_name, episode):
            raise HTTPException(status_code=409, detail=_t("source_file_change_tasks_active"))


__all__ = ["ensure_no_displaced_tasks", "source_file_change_http_error", "source_file_change_payload"]
