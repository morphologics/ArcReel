"""Browser payload shared by batch generation entry points: whole-batch admission verdicts and enqueue failures, with
explanation text added in the request language.
"""

from __future__ import annotations

import logging
from typing import Any

from lib.generation.batch_admission import BatchAdmission
from lib.generation.generation_queue_client import BatchTaskResult
from lib.generation.generation_result import enqueue_problem
from lib.i18n import render_message
from lib.i18n.display_names import DisplayNames
from server.i18n import Translator

logger = logging.getLogger(__name__)


def localized_admission_payload(admission: BatchAdmission, _t: Translator, names: DisplayNames) -> dict[str, Any]:
    """Localize the shared admission envelope for the browser.

    Only the message strings are added: codes, actions, tiers and costs stay
    exactly as the shared seam produced them, so Web and Agent never disagree
    about what happened — only about what language it is read in.
    """

    payload = admission.to_payload()
    units = payload.get("units")
    if isinstance(units, list):
        for unit in units:
            problems = unit.get("problems") if isinstance(unit, dict) else None
            if not isinstance(problems, list):
                continue
            for problem in problems:
                if isinstance(problem, dict):
                    params = problem.get("params")
                    problem["message"] = render_message(
                        str(problem.get("code")), params if isinstance(params, dict) else {}, _t, names
                    )
    return payload


def enqueue_failure_payload(failure: BatchTaskResult, _t: Translator) -> dict[str, Any]:
    """A target that failed to enqueue, rephrased for the browser in the shared contract's problem shape.

    The problem code and next action share their source with the Agent side, with just one localized explanation
    added. The raw exception text (`detail`) comes from the database and queue layers and may expose connection
    strings or internal topology, so it only goes to the server log, never into the browser response body --
    consistent with `localized_admission_payload` only relaying controlled problem codes.
    """

    problem = failure.enqueue_problem or enqueue_problem(failure.error, interrupted=failure.enqueue_interrupted)
    logger.warning("batch enqueue failed for unit %s: %s", failure.resource_id, problem.detail)
    return {
        "unit_id": failure.resource_id,
        "problem": {**problem.model_dump(mode="json", exclude={"detail"}), "message": _t(problem.code)},
    }


__all__ = ["enqueue_failure_payload", "localized_admission_payload"]
