"""Traversal of name-reference sites in script / draft payloads: rewriting and scanning share the same "where references are written".

Reference names (asset names, or a character's ``base name/derivative name``) have five kinds of sites in a script payload:
the reference arrays of each skeleton (``characters_in_*`` / ``scenes`` / ``props`` / ``products_in_shot``), ``speaker``
fields, ``@[name]`` marks in unit bodies, ``@[name]`` marks in shot scene descriptions, and the ``target`` of merge and
derivative items in the script plan's "new assets" list. Cascading rename and merge must change them all in one go, and "is
this asset referenced by a script" must count them all in one go -- the two differ only in "what to do with the name read",
so the set of sites must be one and the same: with two separate traversals, a new kind of site would be known to only one
side, and renames would miss changes or reference status would miss reports.

Marks in shot scene descriptions only point at assets already declared in that shot's reference fields and don't derive
reference images (see :mod:`lib.script.storyboard_mentions`), so renames change them but "is it referenced" does not count them.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from typing import Any, Literal

from lib.project.asset_types import ASSET_SPECS, DERIVATIVES_FIELD, asset_name_comparison_key
from lib.references.reference_catalog import derivative_reference
from lib.script.reference_video.text_parser import mention_names
from lib.script.script_models import NEW_ASSETS_FIELD

#: List fields carrying unit bodies. Reference-to-video mentions live in ``video_units[].text`` (``units[].text`` in drafts), and
#: ad shot shots also carry reference arrays and ``video_prompt.dialogue``.
_TEXT_ITEM_FIELDS: frozenset[str] = frozenset({"shots", "units", "video_units"})

#: Reference array fields of all asset types. Scanning is not limited by type (what counts is "does this name appear"); rewriting
#: takes a subset by type (renaming a character should not touch the ``scenes`` array).
_ALL_REFERENCE_LIST_FIELDS: frozenset[str] = frozenset(
    field for spec in ASSET_SPECS.values() for field in spec.reference_list_fields
)

#: Five forms of reference site: ``name`` is one complete reference name in a reference array, ``speaker`` is the speaker field
#: holding a character's base name, ``text`` is a unit body containing ``@[name]`` marks, ``scene`` is a shot scene description
#: containing ``@[name]`` marks (``image_prompt.scene``, or ``image_prompt`` in string form), ``target`` is, in the new assets
#: list, the asset name a merge item folds into or the base character name of a derivative item -- like speaker, it only holds
#: asset table entry names, never ``base name/derivative name``.
SiteKind = Literal["name", "speaker", "text", "scene", "target"]


def _dict_writer(node: dict[str, Any], key: str) -> Callable[[str], None]:
    def write(value: str) -> None:
        node[key] = value

    return write


def _list_writer(items: list[Any], index: int) -> Callable[[str], None]:
    def write(value: str) -> None:
        items[index] = value

    return write


def _new_asset_target_sites(
    items: list[Any], list_fields: frozenset[str]
) -> Iterator[tuple[SiteKind, str, Callable[[str], None]]]:
    """``target`` sites in the new assets list; only yields those whose target asset type is covered by ``list_fields``.

    A merge item's ``target`` points at a same-type asset, a derivative item's at the base character; other decisions leave
    ``target`` empty and are not sites. ``list_fields`` is the set of asset types the caller cares about: when renaming a character
    only the character reference array fields are given, so an item merging into a scene must not be treated as a site.
    """
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("target"), str):
            continue
        decision = item.get("decision")
        target_type = item.get("type") if decision == "merge" else "character" if decision == "derivative" else None
        spec = ASSET_SPECS.get(target_type) if isinstance(target_type, str) else None
        if spec is not None and not list_fields.isdisjoint(spec.reference_list_fields):
            yield "target", item["target"], _dict_writer(item, "target")


def iter_reference_sites(
    payload: object,
    list_fields: frozenset[str],
    *,
    with_speaker: bool,
) -> Iterator[tuple[SiteKind, str, Callable[[str], None]]]:
    """Traverse positions in the payload that hold name references, yielding ``(category, current value, write-back)``.

    Only recognizes the skeleton structure, no semantic validation: structural validation is guaranteed by the "not worse" guard of
    the unified write entry. Write-back only replaces existing keys / indexes without adding or removing elements, so in-place
    rewriting during traversal is safe.

    ``with_speaker`` controls whether ``speaker`` fields count as sites: they only hold a character's base name (derivatives share
    the base's voice, see ``docs/adr/0072``), so they should not be scanned when renaming scenes / props / products.
    """
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key in list_fields and isinstance(value, list):
                for index, item in enumerate(value):
                    if isinstance(item, str):
                        yield "name", item, _list_writer(value, index)
                    else:
                        yield from iter_reference_sites(item, list_fields, with_speaker=with_speaker)
                continue
            if key == NEW_ASSETS_FIELD and isinstance(value, list):
                yield from _new_asset_target_sites(value, list_fields)
                continue
            if key == "speaker" and with_speaker and isinstance(value, str):
                yield "speaker", value, _dict_writer(payload, key)
                continue
            if key == "image_prompt":
                if isinstance(value, str):
                    yield "scene", value, _dict_writer(payload, key)
                elif isinstance(value, dict) and isinstance(value.get("scene"), str):
                    yield "scene", value["scene"], _dict_writer(value, "scene")
                continue
            if key in _TEXT_ITEM_FIELDS and isinstance(value, list):
                for item in value:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        yield "text", item["text"], _dict_writer(item, "text")
                    yield from iter_reference_sites(item, list_fields, with_speaker=with_speaker)
                continue
            yield from iter_reference_sites(value, list_fields, with_speaker=with_speaker)
    elif isinstance(payload, list):
        for item in payload:
            yield from iter_reference_sites(item, list_fields, with_speaker=with_speaker)


def payload_reference_names(payload: object) -> set[str]:
    """All reference names written in the payload, already in the comparison coordinate system; merged across types, regardless of attribution.

    The question is "is this name written in the script", so it neither restricts asset type nor checks registration -- attribution
    and registration are answered by :class:`lib.references.reference_catalog.ReferenceCatalog`.
    """
    names: set[str] = set()
    for kind, value, _write in iter_reference_sites(payload, _ALL_REFERENCE_LIST_FIELDS, with_speaker=True):
        if kind == "text":
            names.update(mention_names(value))
        elif kind != "scene":
            names.add(asset_name_comparison_key(value))
    return names


def iter_reference_lists(payload: object, list_fields: frozenset[str]) -> Iterator[list[Any]]:
    """Traverse the reference arrays themselves in the payload, for callers that need to add or remove elements (e.g. de-duplicating after a merge).

    Recognizes the same set of arrays as :func:`iter_reference_sites`: key in ``list_fields`` and value is a list.
    Yielded lists may have elements added or removed in place; the traversal won't re-enter lists already yielded.
    """
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key in list_fields and isinstance(value, list):
                yield value
                for item in value:
                    if not isinstance(item, str):
                        yield from iter_reference_lists(item, list_fields)
                continue
            yield from iter_reference_lists(value, list_fields)
    elif isinstance(payload, list):
        for item in payload:
            yield from iter_reference_lists(item, list_fields)


def annotate_derivative_references(project: object, payloads: Iterable[object]) -> dict[str, Any]:
    """Return a copy of the project payload with ``referenced`` added to every derivative entry: whether the script writes ``base name/derivative name``.

    Computed on read, not persisted: the derivative table's persisted fields are only ``description`` and the sheet path (see
    ``docs/adr/0072``); this field is only returned with the read API, for the popover to show "is this look in use". Hence the
    input is not modified in place -- when write and read paths share one payload, in-place modification would carry this derived
    field into project.json.

    The check uses the same set of sites as cascading rename (:func:`iter_reference_sites`): wherever the author writes counts as a
    reference and is where a rename changes, so the two never disagree.
    """
    payload: dict[str, Any] = dict(project) if isinstance(project, dict) else {}
    referenced: set[str] = set()
    for item in payloads:
        referenced |= payload_reference_names(item)
    for spec in ASSET_SPECS.values():
        if not spec.supports_derivatives:
            continue
        bucket = payload.get(spec.bucket_key)
        if not isinstance(bucket, dict):
            continue
        payload[spec.bucket_key] = {
            name: _annotated_entry(asset, asset_name_comparison_key(str(name)), referenced)
            for name, asset in bucket.items()
        }
    return payload


def _annotated_entry(asset: object, base_name: str, referenced: set[str]) -> object:
    """Copy of an asset entry with ``referenced`` on every entry of its derivative table; returned as is when there is no derivative table."""
    if not isinstance(asset, dict):
        return asset
    table = asset.get(DERIVATIVES_FIELD)
    if not isinstance(table, dict):
        return asset
    return {
        **asset,
        DERIVATIVES_FIELD: {
            derivative_name: (
                {
                    **derivative,
                    "referenced": derivative_reference(base_name, asset_name_comparison_key(str(derivative_name)))
                    in referenced,
                }
                if isinstance(derivative, dict)
                else derivative
            )
            for derivative_name, derivative in table.items()
        },
    }


__all__ = [
    "SiteKind",
    "annotate_derivative_references",
    "iter_reference_lists",
    "iter_reference_sites",
    "payload_reference_names",
]
