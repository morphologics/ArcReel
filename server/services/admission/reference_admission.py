"""Reference admission conclusions and generation input refusals -> server contract: domain exceptions of routes and
per-target generation problems of whole batches.

Entry admission is decided in :mod:`lib.references.reference_admission`, and execution-time generation input
refusals come from :mod:`lib.artifacts.generation_input`; this module only translates conclusions into receipt
shapes, so single submissions, whole-batch admission and execution-time refusals do not each implement the check
again because of differing receipt shapes.
"""

from __future__ import annotations

from collections.abc import Iterable

from lib.artifacts.generation_input import (
    ASSET_DESCRIPTION_REQUIRED_CODE,
    DERIVATIVE_DESCRIPTION_REQUIRED_CODE,
    DERIVATIVE_OWNER_SHEET_MISSING_CODE,
    PROMPT_PENDING_CODE,
    InputGap,
    InputRefused,
)
from lib.generation.generation_result import GenerationAction, GenerationProblem
from lib.infra.api_errors import BadRequestError
from lib.references.reference_admission import (
    SHEET_MISSING_CODE,
    UNREGISTERED_REFERENCE_CODE,
    ReferenceAdmission,
    admit_storyboard_items,
)
from lib.references.reference_catalog import build_reference_catalog

_SUBJECT_PARAMS: dict[str, str] = {
    PROMPT_PENDING_CODE: "segment_id",
    ASSET_DESCRIPTION_REQUIRED_CODE: "name",
    DERIVATIVE_DESCRIPTION_REQUIRED_CODE: "name",
    DERIVATIVE_OWNER_SHEET_MISSING_CODE: "name",
}


def _gap_text(gap: InputGap) -> str:
    if gap.code == UNREGISTERED_REFERENCE_CODE or gap.asset_type is None:
        return gap.name or ""
    return f"{gap.asset_type}: {gap.name}"


def input_refusal_error(refused: InputRefused) -> BadRequestError:
    """The single translation of generation input refusals: the first gap code becomes the error code, and all gaps go
    into the error details.

    ``missing_text`` lists all reference gaps in assembly order, so the user can fill them in one go; ``gaps`` is
    the machine form of the same gaps (code, asset type, name), saved with the task failure reason for the Agent to
    handle one by one.
    """

    first = refused.reasons[0]
    params: dict[str, object] = {
        "missing_text": ", ".join(_gap_text(gap) for gap in refused.reasons if gap.code not in _SUBJECT_PARAMS),
        "gaps": [{"code": gap.code, "asset_type": gap.asset_type, "name": gap.name} for gap in refused.reasons],
    }
    if (subject := _SUBJECT_PARAMS.get(first.code)) is not None:
        params[subject] = first.name or ""
    return BadRequestError(first.code, **params)


def require_admitted_storyboard_references(project: dict, items: Iterable[object]) -> None:
    """Pre-check at the generation entry of the shot route: refuse when references are unregistered, or a character /
    scene / prop has no sheet.

    Single submissions of storyboard images, grid images and image-to-video share this function; the same check for
    reference-to-video is in :class:`lib.script.reference_video.request_projection.ReferenceUnitRequestProjector`.
    Previously these references were silently dropped: the user paid for a storyboard image missing a character, or
    a video that could not reference the person, without seeing which name caused the problem.

    The two axes are reported separately: unregistered means registering the asset or changing the name, no sheet
    means generating the sheet; the actions differ, and a merged message could not say which to do. When several are
    passed, all gaps are reported at once, so the user does not have to submit repeatedly to see them all.
    """

    admission = admit_storyboard_items(build_reference_catalog(project), items)
    if admission.unregistered:
        raise BadRequestError(UNREGISTERED_REFERENCE_CODE, missing_text=admission.unregistered_text())
    if admission.without_sheet:
        raise BadRequestError(SHEET_MISSING_CODE, missing_text=admission.without_sheet_text())


def reference_admission_problems(admission: ReferenceAdmission, *, unit_id: str) -> tuple[GenerationProblem, ...]:
    """Lift reference admission gaps into the per-target generation problem contract.

    Same source as the check of single-submission ``require_admitted_storyboard_references``, except a whole batch
    cannot short-circuit: with per-target records the user sees at once which ones to change, instead of fixing one,
    submitting, and hitting the next.
    """

    problems: list[GenerationProblem] = []
    if admission.unregistered:
        problems.append(
            GenerationProblem(
                code=UNREGISTERED_REFERENCE_CODE,
                detail=f"References unregistered asset names: {admission.unregistered_text()}",
                action=GenerationAction.GENERATE_DEPENDENCY,
                params={"unit_id": unit_id, "missing_text": admission.unregistered_text()},
            )
        )
    if admission.without_sheet:
        problems.append(
            GenerationProblem(
                code=SHEET_MISSING_CODE,
                detail=f"Referenced assets have no asset image: {admission.without_sheet_text()}",
                action=GenerationAction.GENERATE_DEPENDENCY,
                params={"unit_id": unit_id, "missing_text": admission.without_sheet_text()},
            )
        )
    return tuple(problems)
