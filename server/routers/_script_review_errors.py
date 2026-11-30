"""Shared mapping of content review domain errors → HTTP responses.

Content review domain errors surface from two routers: ``script_review`` (content review's own read/write endpoints)
and ``files`` (the generic draft endpoint reroutes reference-to-video script_plan to ``ScriptReviewService``). The
mapping lives in a shared module outside both, and each router takes it from here, so the same error code never gets
a different status code or text on different endpoints.
"""

from typing import NoReturn

from fastapi import HTTPException

from lib.infra.api_errors import ConflictError, UnprocessableError
from lib.script.script_review import overwrite_with_text
from server.i18n import Translator
from server.services.project.script_review import ScriptReviewError

# gate domain error code → HTTP status. invalid_content / episode_not_found carry parameters and are injected
# separately.
_ERROR_STATUS: dict[str, int] = {
    "not_applicable": 409,
    "no_script_plan": 409,
    "invalid_content": 422,
    "episode_not_found": 404,
    "conflict": 409,
    "speech_admission": 409,
}
# Only parameterless error codes go through this mapping; invalid_content / episode_not_found need parameters and are
# handled separately in raise_review_error. Read-only refusal (script_plan_confirmed) and the confirm-conversion error
# codes (overwrite_required / invalid_new_assets / unregistered_references / duration_off_tier / conversion_refused /
# conversion_conflict / video_request_facts / foreign_formal_script) carry diagnostics or a dedicated status and are
# likewise handled separately in raise_review_error.
_ERROR_I18N: dict[str, str] = {
    "not_applicable": "script_review_not_applicable",
    "no_script_plan": "script_review_no_script_plan",
    "conflict": "script_review_conflict",
}


def raise_review_error(exc: ScriptReviewError, episode: int, _t: Translator) -> NoReturn:
    """Raise ``ScriptReviewError`` as the matching ``HTTPException``; unregistered error codes fall to 400."""
    if exc.code == "overwrite_required":
        raise ConflictError("script_review_overwrite_required").with_diagnostic(
            {"script_overwrite": overwrite_with_text(exc.overwrite, _t)}
        )
    if exc.code == "invalid_new_assets":
        raise UnprocessableError("script_review_invalid_new_assets").with_diagnostic(exc.message)
    if exc.code == "unregistered_references":
        raise UnprocessableError("script_review_unregistered_references", details=exc.message)
    if exc.code == "duration_off_tier":
        raise UnprocessableError("script_review_duration_off_tier", **exc.params).with_diagnostic(exc.message)
    if exc.code == "conversion_refused":
        raise UnprocessableError("script_review_conversion_refused").with_diagnostic(exc.message)
    if exc.code == "video_request_facts" and exc.problem is not None:
        # The problem codes and parameters of video request facts are the persisted failure contract, shown with the
        # same codes as preflight and execution.
        raise UnprocessableError(exc.problem.code, **exc.problem.parameters())
    if exc.code == "foreign_formal_script":
        raise ConflictError("script_review_foreign_formal_script", episode=episode, filename=exc.script_filename or "")
    if exc.code == "conflict":
        raise ConflictError("script_review_conflict").with_diagnostic({"code": "revision_conflict"})
    if exc.code == "script_plan_confirmed":
        raise ConflictError("script_review_script_plan_confirmed").with_diagnostic({"code": exc.code})
    if exc.code == "conversion_conflict":
        raise ConflictError("script_conversion_conflict")
    status = _ERROR_STATUS.get(exc.code, 400)
    if exc.code == "speech_admission" and exc.admission is not None:
        detail = exc.admission.to_dict()
    elif exc.code == "invalid_content":
        detail = _t("script_review_invalid_content", details=exc.message)

    elif exc.code == "episode_not_found":
        detail = _t("episode_not_found", episode=episode)
    else:
        detail = _t(_ERROR_I18N.get(exc.code, "internal_server_error"))
    raise HTTPException(status_code=status, detail=detail)
