"""Generation input gaps, and their absence records in artifact bases.

Gaps only block the act of generation, not basis projection (``docs/adr/0098``): the expected basis is built from
the input values present as usual, with missing items recorded in the basis's ``absent``. Without gaps this key is
not written, the basis is byte for byte the same as with complete inputs, and digests of registered entries are
unaffected. Filling a gap changes the basis, and registered artifacts are judged stale as usual.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass

from lib.project.project_schema import parse_project_schema_version

ABSENT_INPUTS_FIELD = "absent"

GAP_TOLERANT_BASIS_SCHEMA_VERSION = 18


def project_basis_records_gaps(project: Mapping[str, object]) -> bool:
    """Whether the project's expected basis records generation gaps as absences.

    Projects with schema below 18 only appear in the migration chain: whole activation and provenance backfill in the
    steps before v17→v18 keep the rule "any gap means no projection and no registration"; artifacts previously left
    unregistered because of gaps are backfilled by v17→v18 planning once before and once after the change.
    """

    return parse_project_schema_version(project) >= GAP_TOLERANT_BASIS_SCHEMA_VERSION


@dataclass(frozen=True, slots=True)
class InputGap:
    """One gap that makes a generation input invalid.

    ``name`` is the object the gap points to: for reference gaps the reference name written in the script, for
    semantic gaps the target's own resource id.
    """

    code: str
    asset_type: str | None = None
    name: str | None = None

    def evidence(self) -> dict[str, object]:
        """Absence record: the gap code and the object it points to."""

        evidence: dict[str, object] = {"code": self.code}
        if self.asset_type is not None:
            evidence["type"] = self.asset_type
        if self.name is not None:
            evidence["id"] = self.name
        return evidence


def add_absent_inputs(inputs: MutableMapping[str, object], gaps: Sequence[InputGap]) -> None:
    """Write absence records into the basis inputs only when there are gaps, in gap order, deduplicated per item."""

    if gaps:
        inputs[ABSENT_INPUTS_FIELD] = [gap.evidence() for gap in dict.fromkeys(gaps)]


__all__ = [
    "ABSENT_INPUTS_FIELD",
    "GAP_TOLERANT_BASIS_SCHEMA_VERSION",
    "InputGap",
    "add_absent_inputs",
    "project_basis_records_gaps",
]
