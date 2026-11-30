"""Identity, on-disk shape and generation admission of derivative character sheets (see ``docs/adr/0072``).

Derivatives hang under the ``DERIVATIVES_FIELD`` table inside the base look's asset entry, sharing the base
look's name and identity; each holds only a description of its appearance change relative to the base look and
one sheet. That sheet is an image edit of the **base look's sheet** (``docs/adr/0050`` semantics): the change
description is the edit instruction, and a fixed guard requires keeping the three-view layout and the rest of the
appearance unchanged; it can't be generated when the base look has no sheet.

This module is the single source of truth for "what a derivative sheet is called, where it lives, and which
inputs generate it", so the derivative routes, the execution layer, artifact planning (currency checks) and version
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from lib.artifacts.artifact_manifest import ArtifactBasis, ArtifactKey
from lib.artifacts.input_gap import InputGap
from lib.artifacts.visual_artifact_provenance import VisualReference, build_asset_sheet_visual_basis
from lib.infra.api_errors import BadRequestError, NotFoundError
from lib.project.asset_types import (
    ASSET_SPECS,
    DERIVATIVES_FIELD,
    AssetSpec,
    asset_name_comparison_key,
    asset_name_namespace_key,
    resolve_asset_key,
    validate_asset_name,
)
from lib.project.resource_paths import (
    CHARACTER_DERIVATIVE_RESOURCE_TYPE,
    resource_relative_path,
    version_snapshot_dir,
)

#: Character separating base look and derivative in references and artifact ids. ``/`` is already forbidden in asset
#: names, so joining is unambiguous.
DERIVATIVE_ID_SEPARATOR = "/"

#: Type name of derivative sheets in the queue and the image edit API: both the queue task_type and the
#: ``resource_type`` in the ``image_edit`` request body. The two are necessarily the same (``TaskSpec`` determines id
#: segment count from the same table), so there is only this one; the resource type used for disk and version
#: management is a different concept, see ``resource_paths.CHARACTER_DERIVATIVE_RESOURCE_TYPE``.
DERIVATIVE_TASK_TYPE = "character_derivative"

#: Which asset kind's spec derivative sheets reuse. The mechanism is modeled generically via
#: ``AssetSpec.supports_derivatives``; currently only character enables it, so disk layout and artifact keys are
#: fixed to this kind.
DERIVATIVE_ASSET_TYPE = "character"

#: Role and form of the base look's sheet in the artifact basis when used as edit input. Planning and execution share
#: the same pair of values; a mismatch between them would make every derivative image always judge stale.
DERIVATIVE_SOURCE_ROLE = "derivative_source"
DERIVATIVE_SOURCE_KIND = "sheet"


def derivative_artifact_id(owner_name: str, derivative_name: str) -> str:
    """Join the base name and derivative name into the derivative sheet's artifact / version / path id."""
    return f"{owner_name}{DERIVATIVE_ID_SEPARATOR}{derivative_name}"


def is_derivative_artifact_id(artifact_id: str) -> bool:
    """Whether the id addresses a derivative (rather than a base look)."""
    return DERIVATIVE_ID_SEPARATOR in artifact_id


def split_derivative_artifact_id(artifact_id: str) -> tuple[str, str]:
    """Split a derivative sheet id back into (base name, derivative name); valid only when both segments are non-empty."""
    owner, separator, derivative = artifact_id.partition(DERIVATIVE_ID_SEPARATOR)
    if not separator or not owner or not derivative or DERIVATIVE_ID_SEPARATOR in derivative:
        raise ValueError(f"Not a valid derivative asset sheet id: {artifact_id!r}")
    return owner, derivative


def derivative_sheet_relative_path(owner_name: str, derivative_name: str) -> str:
    """衍生资产图在项目内的相对路径：``characters/derivatives/{本体}/{衍生}.png``。"""
    return resource_relative_path(
        CHARACTER_DERIVATIVE_RESOURCE_TYPE,
        derivative_artifact_id(owner_name, derivative_name),
    )


def derivative_sheet_dir(owner_name: str) -> str:
    """Project-relative directory holding all derivative sheets of a base look."""
    return f"{PurePosixPath(derivative_sheet_relative_path(owner_name, '_')).parent}"


def derivative_version_dir(owner_name: str) -> str:
    """Project-relative directory holding the version snapshots of all derivative sheets of a base look."""
    return f"{version_snapshot_dir(CHARACTER_DERIVATIVE_RESOURCE_TYPE)}/{owner_name}"


def derivative_artifact_key(owner_name: str, derivative_name: str) -> ArtifactKey:
    """衍生资产图的产物清单键：``asset_sheet("character", "本体/衍生")``。"""
    return ArtifactKey.asset_sheet(
        DERIVATIVE_ASSET_TYPE,
        derivative_artifact_id(owner_name, derivative_name),
    )


def derivative_table(entry: Mapping[str, Any] | None) -> dict[str, Any]:
    """Read the derivative table in a base-look entry; missing or malformed is treated as an empty table (structural
    errors are reported separately by the validation layer).
    """
    if not isinstance(entry, Mapping):
        return {}
    table = entry.get(DERIVATIVES_FIELD)
    return dict(table) if isinstance(table, Mapping) else {}


def ensure_derivative_table(entry: dict[str, Any]) -> dict[str, Any]:
    """Get the writable derivative table in a base-look entry; when missing or malformed, fill in an empty table in place
    so writes land on a predictable shape.

    Division of labor with the read-only :func:`derivative_table`: that returns a copy for reading, this returns the
    table inside the entry for writing.
    """

    table = entry.get(DERIVATIVES_FIELD)
    if not isinstance(table, dict):
        table = {}
        entry[DERIVATIVES_FIELD] = table
    return table


def find_derivative_name(table: object, name: str, *, exclude: str | None = None) -> str | None:
    """Find a derivative in a base look's derivative table whose name collides with *name*; return its on-disk name, or
    ``None`` if not found.

    Same basis as :func:`lib.project.asset_types.find_project_asset_name`: duplicates are judged by
    :func:`asset_name_namespace_key`, and names differing only in case also collide (derivative images live at
    differing only in case, so legacy-registered derivatives differing only in case can each still be updated in
    place. Whether the hit is *name* itself is distinguished by the equality key. *exclude* excludes entries with the
    same equality key as it, so a rename can ignore itself when checking the target name. A malformed table is treated
    as empty.
    """
    if not isinstance(table, Mapping):
        return None
    excluded = asset_name_comparison_key(exclude) if exclude is not None else None
    key = resolve_asset_key(table, name)
    if key is not None and asset_name_comparison_key(key) != excluded:
        return key
    target = asset_name_namespace_key(name)
    for key in table:
        if (
            isinstance(key, str)
            and asset_name_namespace_key(key) == target
            and asset_name_comparison_key(key) != excluded
        ):
            return key
    return None


def normalize_agent_derivatives(raw: object, *, spec: AssetSpec, field_path: str) -> dict[str, dict[str, Any]]:
    """Normalize the derivative table received on the Agent write path into the on-disk shape; invalid input fails loudly.

    The Agent can only write change descriptions: sheets are written back by the generation pipeline, so every entry
    is constructed with an empty sheet field, and when merging into existing derivatives :func:`merge_agent_derivatives`
    keeps the original path. Names reuse asset-name validation; two keys equivalent after normalization (strip + NFC)
    would silently overwrite each other, so the whole table is rejected instead of picking one.

    *field_path* is the field-path prefix pointing at this table in error messages, built by the caller from its own
    input shape.
    """

    if not isinstance(raw, Mapping):
        raise ValueError(f"{field_path}.{DERIVATIVES_FIELD} must be an object (derivative name → {{description}})")
    normalized: dict[str, dict[str, Any]] = {}
    raw_keys: dict[str, object] = {}
    for raw_name, attrs in raw.items():
        try:
            name = validate_asset_name(raw_name)
        except ValueError as exc:
            raise ValueError(f"{field_path}.{DERIVATIVES_FIELD}: {exc}") from None
        if name in normalized:
            raise ValueError(
                f"{field_path}.{DERIVATIVES_FIELD} has derivative names that collide after normalization {name!r}:"
                f" raw keys {raw_keys[name]!r} and {raw_name!r} are equal after normalization (strip + NFC)"
            )
        if not isinstance(attrs, Mapping):
            raise ValueError(f"{field_path}.{DERIVATIVES_FIELD}[{name!r}] must be an object")
        extra = sorted(str(key) for key in attrs if key != "description")
        if extra:
            raise ValueError(f"{field_path}.{DERIVATIVES_FIELD}[{name!r}] has non-writable fields: {extra}")
        description = attrs.get("description")
        if not isinstance(description, str):
            raise ValueError(f"{field_path}.{DERIVATIVES_FIELD}[{name!r}].description must be a string")
        normalized[name] = {"description": description, spec.sheet_field: ""}
        raw_keys[name] = raw_name
    return normalized


def merge_agent_derivatives(entry: dict[str, Any], normalized: Mapping[str, dict[str, Any]]) -> None:
    """Merge the normalized derivative table into the base-look entry: same name updates the description, new names are
    added as whole entries, unmentioned ones stay as-is.

    Whole-table replacement would also wipe the sheets of unmentioned derivatives, so merge by name; existing entries'
    stored keys may be NFD, so update in place via :func:`find_derivative_name` rather than creating a second entry
    under the NFC name. A new name differing from an existing derivative only in case is rejected as a duplicate
    (``ValueError``).
    """

    table = ensure_derivative_table(entry)
    for name, derivative in normalized.items():
        key = find_derivative_name(table, name)
        if key is not None and asset_name_comparison_key(key) != asset_name_comparison_key(name):
            raise ValueError(f"Derivative name {name!r} conflicts with existing derivative {key!r}"
                f" (compared after strip + Unicode NFC, case-insensitive)")
        current = table.get(key) if key is not None else None
        if key is not None and isinstance(current, dict):
            current["description"] = derivative["description"]
        else:
            table[key if key is not None else name] = dict(derivative)


@dataclass(frozen=True, slots=True)
class DerivativeSheetTarget:
    """Write coordinates of one derivative sheet; both name segments are on-disk names (NFC/NFD resolved)."""

    owner_key: str
    derivative_key: str

    @property
    def artifact_id(self) -> str:
        return derivative_artifact_id(self.owner_key, self.derivative_key)

    @property
    def sheet_path(self) -> str:
        return derivative_sheet_relative_path(self.owner_key, self.derivative_key)


@dataclass(frozen=True, slots=True)
class DerivativeSheetSource:
    """All inputs of one derivative sheet generation, resolved by on-disk names."""

    target: DerivativeSheetTarget
    description: str
    owner_sheet_path: str

    @property
    def owner_key(self) -> str:
        return self.target.owner_key

    @property
    def derivative_key(self) -> str:
        return self.target.derivative_key


def resolve_derivative_target(
    project: Mapping[str, Any],
    owner_name: str,
    derivative_name: str,
) -> DerivativeSheetTarget:
    """Resolve a pair of names in any encoding form into on-disk name coordinates.

    A missing base look raises ``KeyError`` (consistent with base-look asset addressing), a missing derivative raises
    404.
    """
    spec = ASSET_SPECS[DERIVATIVE_ASSET_TYPE]
    bucket = project.get(spec.bucket_key)
    owner_key = resolve_asset_key(bucket, owner_name)
    entry = bucket.get(owner_key) if isinstance(bucket, Mapping) and owner_key is not None else None
    if owner_key is None or not isinstance(entry, Mapping):
        raise KeyError(f"{spec.label_zh} '{owner_name}' does not exist")
    table = derivative_table(entry)
    derivative_key = resolve_asset_key(table, derivative_name)
    if derivative_key is None or not isinstance(table.get(derivative_key), Mapping):
        raise NotFoundError("asset_derivative_not_found", name=derivative_name)
    return DerivativeSheetTarget(owner_key=owner_key, derivative_key=derivative_key)


def resolve_derivative_sheet_source(
    project: Mapping[str, Any],
    owner_name: str,
    derivative_name: str,
) -> DerivativeSheetSource:
    """Resolve the inputs for derivative sheet generation, rejecting every non-generatable form here.

    A missing base look raises ``KeyError`` (consistent with base-look asset addressing), a missing derivative raises
    404; a base look without a sheet, or a derivative without a change description yet, raises 400 -- both are
    preconditions the user can fix, and the messages are given separately because they point to different actions.
    """
    spec = ASSET_SPECS[DERIVATIVE_ASSET_TYPE]
    target = resolve_derivative_target(project, owner_name, derivative_name)
    bucket = project[spec.bucket_key]
    entry = bucket[target.owner_key]
    derivative = derivative_table(entry)[target.derivative_key]

    description = derivative.get("description")
    if not isinstance(description, str) or not description.strip():
        raise BadRequestError("derivative_description_required", name=target.derivative_key)

    owner_sheet = entry.get(spec.sheet_field)
    if not isinstance(owner_sheet, str) or not owner_sheet:
        raise BadRequestError("derivative_owner_sheet_missing", name=target.owner_key)

    return DerivativeSheetSource(
        target=target,
        description=description.strip(),
        owner_sheet_path=owner_sheet,
    )


def build_derivative_sheet_basis(
    *,
    owner_name: str,
    derivative_name: str,
    description: str,
    aspect_ratio: str,
    source: VisualReference | None,
    absent: Sequence[InputGap] = (),
) -> ArtifactBasis:
    """Canonical basis of a derivative sheet: change description + base look sheet content, excluding the project style.

    The style is carried by the base look's sheet itself -- the derivative is just one edit of it, and the project
    style is not injected into the edit instruction (same basis as image edit). Planning and execution both build it
    through here, so once the base look's sheet is regenerated or the change description is rewritten, the
    derivative's registered basis no longer matches the canonical state and is judged stale.

    ``absent`` records gaps in generation inputs (``docs/adr/0098``): without a usable base-look sheet there's no
    ``source``, and the change description may be empty; both are accepted only when the gap is recorded.
    """
    if source is None and not absent:
        raise ValueError("a derivative sheet basis without its owner sheet must record the gap")
    return build_asset_sheet_visual_basis(
        asset_type=DERIVATIVE_ASSET_TYPE,
        asset_id=derivative_artifact_id(owner_name, derivative_name),
        description=description,
        style="",
        style_description="",
        aspect_ratio=aspect_ratio,
        references=(source,) if source is not None else (),
        absent=absent,
    )
