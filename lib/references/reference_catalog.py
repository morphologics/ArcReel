"""Reference catalog: the single construction entry point for a project's "registered reference names".

The body reference syntax ``@[name]`` (see :mod:`lib.script.reference_video.text_parser`) and the storyboard route's
``characters_in_*`` / ``scenes`` / ``props`` / ``products_in_shot`` fields all hold "registered reference names" -- an asset
name, or a character's ``base name/derivative name`` (see ``docs/adr/0072``). Data validation, draft validation, body reference
attribution and reference image projection all have to answer the same questions -- is this name registered, which asset type
does it belong to, which asset entry carries it.

Constraint: these consumers all use the :class:`ReferenceCatalog` this module builds from project data, and never assemble
name sets from project.json themselves. The makeup of the reference namespace is defined only in :func:`build_reference_catalog`,
and the equality coordinate system is implemented only there; scattered assembly would let the same data reach different
conclusions in different places.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from lib.project.asset_types import (
    ASSET_SPECS,
    DERIVATIVES_FIELD,
    AssetSpec,
    asset_name_comparison_key,
    normalize_asset_bucket,
)

#: Attribution priority: when the same name is registered in several asset tables, body references resolve to a single
#: attribution in this order.
#:
#: In new projects the four asset types share one namespace (see :func:`lib.project.asset_types.ensure_project_asset_namespace`),
#: so clashes can only come from existing projects predating that gate; a fixed order makes their attribution reproducible
#: instead of drifting with dict iteration order. Not the same dimension as ``AssetSpec.namespace_priority``: that one decides
#: which counts as the "existing entry" in a clash report, this one decides which type a reference lands in.
#:
REFERENCE_ATTRIBUTION_ORDER: tuple[str, ...] = ("product", "character", "scene", "prop")

#: Character separating base look and derivative in a reference name (see ``docs/adr/0072``). Both asset names and derivative
#: names forbid it (:data:`lib.project.asset_types.ILLEGAL_ASSET_NAME_CHARS`), so splitting ``base name/derivative name`` is unambiguous.
DERIVATIVE_SEPARATOR = "/"


def split_derivative_reference(name: str) -> tuple[str, str]:
    """Split a reference name into ``(base name, derivative name)``; the derivative name is an empty string when it is not a derivative form.

    :class:`ReferenceCatalog`. The separator is illegal in both names, so the first separator is the split point; an extra one
    """
    base, separator, derivative = name.partition(DERIVATIVE_SEPARATOR)
    return (base, derivative) if separator else (name, "")


def derivative_reference(base_name: str, derivative_name: str) -> str:
    """Join a base name and a derivative name into the reference name ``base name/derivative name``."""
    return f"{base_name}{DERIVATIVE_SEPARATOR}{derivative_name}"


def renamed_reference(name: str, old_name: str, new_name: str) -> str | None:
    """Rewrite a reference name according to one asset rename; return ``None`` when unrelated to that rename.

    The single name-level decision point for cascading renames: body mentions (``@[name]``) and reference arrays / speaker fields
    hold the same kind of reference name, so both rewrite paths share this function instead of each deciding "does this name hit
    the old name".

    When *old_name* is a base name, all derivative references under that character are rewritten too (``old character/derivative``
    -> ``new character/derivative``): derivatives share the base name, and after a base rename the old name must not linger in
    derivative form. When *old_name* itself has the ``character/derivative`` form (a derivative rename), only that exact form is
    matched, without touching other references of the same character.
    """
    key = asset_name_comparison_key(name)
    target = asset_name_comparison_key(old_name)
    if key == target:
        return new_name
    base, derivative = split_derivative_reference(key)
    if derivative and base == target and not split_derivative_reference(target)[1]:
        return derivative_reference(new_name, derivative)
    return None


@dataclass(frozen=True)
class ReferenceCatalogEntry:
    """One registered reference in the reference catalog."""

    asset_type: str
    #: The reference name usable in the body and reference fields, already in the comparison coordinate system (strip both ends + Unicode NFC).
    name: str
    #: Name of the asset table entry carrying this reference, already in the comparison coordinate system. For a derivative reference
    #: (``base name/derivative name``) it is the base name, diverging from :attr:`name` -- the speaker slot binds to the base asset,
    #: while the reference points at the derivative look.
    asset_name: str
    #: The on-disk entry for this reference name: for a base reference the asset table entry, for a derivative reference that
    #: derivative inside the base entry. Both use the same sheet field name (derivatives reuse the base spec's ``sheet_field``), so the
    #: read side gets that form's own sheet by reference. In a project.json broken by external edits it may not be a dict; the read side checks the type as needed.
    asset: object

    @property
    def spec(self) -> AssetSpec:
        """Asset spec of the attributed type (sheet field, original image field, subdirectory, etc.)."""
        return ASSET_SPECS[self.asset_type]


class ReferenceCatalog:
    """All names a project payload can currently reference, grouped by type and resolved by attribution priority.

    Constructed only via :func:`build_reference_catalog`. Queries always take un-normalized names; the coordinate system is applied
    internally -- call sites should not and need not know whether the asset tables are stored as NFC or NFD.
    """

    def __init__(self, assets_by_type: Mapping[str, Mapping[str, Any]]) -> None:
        self._by_type: dict[str, dict[str, ReferenceCatalogEntry]] = {
            asset_type: self._type_entries(asset_type, bucket) for asset_type, bucket in assets_by_type.items()
        }
        self._attributed: dict[str, ReferenceCatalogEntry] = {}
        for asset_type in REFERENCE_ATTRIBUTION_ORDER:
            for name, entry in self._by_type[asset_type].items():
                self._attributed.setdefault(name, entry)

    @staticmethod
    def _type_entries(asset_type: str, bucket: Mapping[str, Any]) -> dict[str, ReferenceCatalogEntry]:
        """All referenceable names of this type: asset table entry names, plus ``base name/derivative name`` when derivatives are enabled.

        "Reference namespace = asset names ∪ character name/derivative name" holds in exactly one place, here (see ``docs/adr/0072``):
        data validation, draft validation, body reference attribution and reference image projection all take names from the catalog,
        so no second place needs to know that derivatives can be referenced too.
        """
        entries: dict[str, ReferenceCatalogEntry] = {}
        supports_derivatives = ASSET_SPECS[asset_type].supports_derivatives
        for name, asset in bucket.items():
            entries[name] = ReferenceCatalogEntry(asset_type=asset_type, name=name, asset_name=name, asset=asset)
            if not supports_derivatives or not isinstance(asset, Mapping):
                continue
            for derivative_name, derivative in _reference_bucket(asset.get(DERIVATIVES_FIELD)).items():
                reference = derivative_reference(name, derivative_name)
                entries[reference] = ReferenceCatalogEntry(
                    asset_type=asset_type,
                    name=reference,
                    asset_name=name,
                    asset=derivative,
                )
        return entries

    def resolve(self, name: str) -> ReferenceCatalogEntry | None:
        """Attribute a reference name to a single asset type; return ``None`` if unregistered.

        Name clashes are resolved by :data:`REFERENCE_ATTRIBUTION_ORDER`.
        """
        return self._attributed.get(asset_name_comparison_key(name))

    def lookup(self, asset_type: str, name: str) -> ReferenceCatalogEntry | None:
        """Look up a reference name within the given type; return ``None`` if not registered in that type.

        Unlike :meth:`resolve`, no cross-type resolution: use this when the caller already knows the type (e.g. reference fields restrict
        the type by field name, or the projection carries the derived type), so a cross-type clash cannot switch the verdict to another type.
        """
        return self._by_type[asset_type].get(asset_name_comparison_key(name))

    def reference_names(self, asset_type: str) -> frozenset[str]:
        """All names of this type referenceable from the body and reference fields, already in the comparison coordinate system.

        Cross-type clashes are not folded: "is the name in this field registered" asks whether this type has registered it, regardless of
        whether the same name exists in another table.
        """
        return frozenset(self._by_type[asset_type])

    def asset_names(self, asset_type: str) -> frozenset[str]:
        """Entry names registered in this type's asset table, already in the comparison coordinate system.

        Unlike :meth:`reference_names`, the question is not "can it be referenced" but "is it an asset": the speaker slot binds
        reference audio and voice, so it must land on a real asset entry.
        """
        return frozenset(entry.asset_name for entry in self._by_type[asset_type].values())


def build_reference_catalog(project: object) -> ReferenceCatalog:
    """Build the reference catalog from a project.json payload -- the only construction entry point of the reference namespace.

    Asset table keys are normalized here into the comparison coordinate system of strip both ends + NFC:
    on disk both NFC and NFD are allowed and not migrated; equality is only reliable when both sides have the same form. Malformed
    payloads (the whole thing or a table not a dict) are treated as empty tables -- their structural errors are reported separately
    by :class:`lib.project.data_validator.DataValidator`; catalog construction neither repeats the error nor raises.
    """
    payload: dict[str, Any] = project if isinstance(project, dict) else {}
    return ReferenceCatalog(
        {spec.asset_type: _reference_bucket(payload.get(spec.bucket_key)) for spec in ASSET_SPECS.values()}
    )


def _reference_bucket(bucket: object) -> dict[str, Any]:
    return {asset_name_comparison_key(name): asset for name, asset in normalize_asset_bucket(bucket).items()}
