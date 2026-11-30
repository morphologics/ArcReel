"""Reference admission at generation entry points: unregistered reference names and characters/scenes/props without a sheet are
all blocked.

The reference video, storyboard image, grid image and image-to-video routes share this module's verdict for both single
generation and batch admission (see ``docs/adr/0073``). Video generation is the most expensive generation action, so there must
be exactly one admission verdict: if each entry point judged on its own, a target allowed by the batch preview would be rejected
on single submit, or vice versa -- the user would get opposite answers for the same data in two panels.

Two blocking axes:

- **Unregistered reference**: an ``@[name]`` in the body, or a storyboard entry's ``characters_in_*`` / ``scenes`` /
  ``props`` / ``products_in_shot``, names something not in the reference catalog. References left over after deleting an
  asset and names that were never registered take the same path here -- neither is silently dropped any more.
- **No sheet**: a character, scene or prop is registered but has no sheet. The original image is only an input for generating
  the sheet and does not go into shot or video requests; products are the exception, their original image is the acceptance
  anchor (see ``docs/adr/0034``).

Editing and save paths do not consume this module: authors need not create assets first while writing, and those paths still
only warn (see ``docs/adr/0064``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from lib.project.asset_types import ASSET_SPECS
from lib.references.reference_catalog import ReferenceCatalog

#: Referenced a name that is not in the catalog. ``reference_asset_missing`` means "this asset has no usable image", which is
#: a different fix from "this asset does not exist at all" (the former: generate the sheet; the latter: register the asset or
#: fix the body), hence a separate code.
UNREGISTERED_REFERENCE_CODE = "reference_asset_unregistered"

SHEET_MISSING_CODE = "reference_asset_missing"

#: Asset types that must have a sheet to be admitted. Products are not included: without a sheet their original image goes
#: straight into downstream references as the anchor for fidelity acceptance (``docs/adr/0034``).
SHEET_REQUIRED_ASSET_TYPES: frozenset[str] = frozenset({"character", "scene", "prop"})


def _missing_text(entries: Iterable[tuple[str, str]]) -> str:
    return ", ".join(f"{asset_type}: {name}" for asset_type, name in entries)


@dataclass(frozen=True)
class ReferenceAdmission:
    """Reference admission verdict for one generation request.

    The two axes are kept separate instead of folded into one boolean: failure codes and fix actions differ per axis, and the
    caller must be able to report "these names are not registered" and "these assets have no image yet" separately rather than
    give the user one merged, vague message.
    """

    unregistered: tuple[str, ...] = ()
    without_sheet: tuple[tuple[str, str], ...] = ()

    @property
    def admitted(self) -> bool:
        """Admit when neither axis has a gap."""
        return not self.unregistered and not self.without_sheet

    def unregistered_text(self) -> str:
        """Display string of unregistered names, listed one by one -- these are exactly the words the user has to change."""
        return ", ".join(self.unregistered)

    def without_sheet_text(self) -> str:
        """Display string of references without a sheet, with type prefix, same shape as ``reference_asset_missing``."""
        return _missing_text(self.without_sheet)


def _entry_has_sheet(asset: object, sheet_field: str) -> bool:
    """Whether this asset entry has a sheet path registered.

    Only asks "is it registered", without touching the filesystem: whether the file can be read is answered by each route's own
    availability check (reference-to-video via ``ReferenceAssetAvailability``, the storyboard route via the existence check at
    assembly time); repeating the IO here would only give two verdicts for the same data. Bad data where the entry is not a dict
    counts as having no sheet -- its structural error is reported separately by ``lib.project.data_validator.DataValidator``.
    """
    if not isinstance(asset, dict):
        return False
    sheet = asset.get(sheet_field)
    return isinstance(sheet, str) and bool(sheet)


def admit_references(
    catalog: ReferenceCatalog,
    *,
    references: Iterable[tuple[str, str]],
    unregistered: Iterable[str] = (),
) -> ReferenceAdmission:
    """Admit a set of attributed references against the reference catalog.

    ``references`` are ``(asset type, reference name)`` pairs derived by the caller from its own reference carrier -- the body via
    ``derive_references_from_text``, storyboard entries via :func:`admit_storyboard_item`.
    ``unregistered`` takes names that body derivation has already determined to be unregistered: attribution for the body is
    resolved during derivation and is not redone here.

    Both axes are de-duplicated preserving order: users fix names one by one following the message, and order jitter would make
    the errors of two submissions read as if the content had changed.
    """

    unregistered_names: list[str] = []
    seen_unregistered: set[str] = set()
    for name in unregistered:
        if name in seen_unregistered:
            continue
        seen_unregistered.add(name)
        unregistered_names.append(name)

    without_sheet: list[tuple[str, str]] = []
    seen_refs: set[tuple[str, str]] = set()
    for asset_type, name in references:
        entry = catalog.lookup(asset_type, name)
        if entry is None:
            if name not in seen_unregistered:
                seen_unregistered.add(name)
                unregistered_names.append(name)
            continue
        if asset_type not in SHEET_REQUIRED_ASSET_TYPES:
            continue
        key = (entry.asset_type, entry.name)
        if key in seen_refs:
            continue
        seen_refs.add(key)
        if not _entry_has_sheet(entry.asset, entry.spec.sheet_field):
            without_sheet.append(key)

    return ReferenceAdmission(unregistered=tuple(unregistered_names), without_sheet=tuple(without_sheet))


def _item_reference_names(item: Mapping[str, object]) -> list[tuple[str, str]]:
    """Reference fields of a storyboard entry -> ``(asset type, name)``, in the field declaration order of ``ASSET_SPECS``.

    Entries come from on-disk script JSON: bad data where a field value is not a list or an element is not a string is skipped here
    without raising -- structural validation is the job of ``lib.project.data_validator``, and admission should not turn a dirty
    script into a 500.
    """
    names: list[tuple[str, str]] = []
    for spec in ASSET_SPECS.values():
        for field in spec.reference_list_fields:
            raw = item.get(field)
            if not isinstance(raw, (list, tuple)):
                continue
            names.extend((spec.asset_type, name) for name in raw if isinstance(name, str) and name)
    return names


def admit_storyboard_item(catalog: ReferenceCatalog, item: object) -> ReferenceAdmission:
    """Reference admission for one storyboard entry -- shared by storyboard images, grid images and image-to-video.

    Reference fields restrict the type by field name (what ``scenes`` holds is scenes), so this goes through
    :meth:`ReferenceCatalog.lookup` rather than cross-type resolution: a cross-type name clash must not turn "scene not registered"
    into "there is a character with that name, so it counts as registered".
    """
    if not isinstance(item, Mapping):
        return ReferenceAdmission()
    return admit_references(catalog, references=_item_reference_names(item))


def admit_storyboard_items(catalog: ReferenceCatalog, items: Iterable[object]) -> ReferenceAdmission:
    """Merged admission verdict for a batch of storyboard entries; gaps are merged and de-duplicated in order of first appearance.

    Grid images are generated per segment, one request covering several shots: reporting per entry would make the user submit
    several times to see everything, while one merged list is a fix guide that can be done in one go.
    """
    unregistered: list[str] = []
    without_sheet: list[tuple[str, str]] = []
    for item in items:
        admission = admit_storyboard_item(catalog, item)
        unregistered.extend(name for name in admission.unregistered if name not in unregistered)
        without_sheet.extend(entry for entry in admission.without_sheet if entry not in without_sheet)
    return ReferenceAdmission(unregistered=tuple(unregistered), without_sheet=tuple(without_sheet))
