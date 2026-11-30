"""Script editing core (pure functions).

Converges "how to safely edit a script dict by id" into one place: feed a script dict + one edit operation, it modifies the
dict in place and returns it, or raises `ScriptEditError` for illegal operations (id not found, array out of range, too few
split parts, field path does not exist). **No disk reads, no dependency on project state, no structural well-formedness
check** -- structural validity is guaranteed by the unified write entry `_write_script_unlocked` ("not worse" + Pydantic
models); this module only does array surgery, id allocation and asset invalidation. MCP tools and tests both reuse it.

Telling apart the entry array and id field of the four script skeletons (segments/scenes/shots/video_units) is delegated to
`script_skeleton.resolve_kind_items` (the single entry point for skeleton entry access); `resolve_items` adds the editing core's
own fail-loud validation policy on top; it shares the same evidence-based resolution with `script_structure_validator._select_model`
and the metadata recomputation of the unified write entry, avoiding drift across places.
"""

from __future__ import annotations

import logging
from copy import deepcopy
from typing import Any

from lib.script.item_ids import ITEM_ID_RE, ItemIdIssuer, max_item_number
from lib.script.script_models import PENDING_AUTHORING_FIELD
from lib.script.script_skeleton import resolve_kind_items

logger = logging.getLogger(__name__)


class ScriptEditError(ValueError):
    """Illegal script edit operation (id not found, array out of range, too few split parts, field path does not exist, etc.).

    ``key``/``params`` are translation coordinates for user-visible paths: raise points whose error goes back to the end user via
    an HTTP route must pass a concrete ``key`` explicitly, and the server renders it per the request ``Accept-Language``, instead
    of embedding the fixed-Chinese ``str(self)`` in a translated response template. Raise points consumed only by MCP tools and
    logs are Agent-facing and exempt from i18n per CLAUDE.md; they can keep the default key (rendered as generic fallback copy).
    """

    def __init__(self, message: str, *, key: str = "script_edit_error", **params: Any) -> None:
        super().__init__(message)
        self.key = key
        self.params = params


def resolve_items(script: dict[str, Any], *, kind: str | None = None) -> tuple[list[Any], str, str]:
    """Select the current script's entry array, its id field name and kind by script skeleton.

    Returns ``(items, id_field, kind)``: ``kind`` ∈ {"segments", "scenes", "shots", "video_units"}.
    Looking up the key and id field is delegated to `script_skeleton.resolve_kind_items` (the single entry point for skeleton
    entry access, same evidence-based resolution); when ``kind`` is given explicitly by the caller (e.g. the generation mode fixed
    when a task starts), evidence resolution is skipped and values are taken for that kind directly. This function adds the
    editing core's own validation policy on top of the raw return value: a **missing key** counts as an empty array; when the
    **key exists but the type is not list (including null)** it fails loud with `ScriptEditError` (no silent downgrade to [],
    to avoid hiding data corruption as "id not found" -- corruption like `"segments": null` is exposed instead of being treated
    as an empty draft).
    When the key exists, the returned list is the actual reference inside script (in-place edits take effect).
    """
    raw_items, id_field, kind = resolve_kind_items(script, kind=kind)
    if kind not in script:
        return [], id_field, kind
    if not isinstance(raw_items, list):
        type_name = type(raw_items).__name__
        raise ScriptEditError(
            f"{kind} must be a list, got {type_name}",
            key="script_edit_items_not_list",
            kind=kind,
            type_name=type_name,
        )
    return raw_items, id_field, kind


def _find_index(items: list[Any], id_field: str, item_id: str) -> int:
    for idx, item in enumerate(items):
        if isinstance(item, dict) and str(item.get(id_field)) == str(item_id):
            return idx
    raise ScriptEditError(f"No shot found with id={item_id!r} ({id_field})")


def _set_nested(obj: dict[str, Any], field_path: str, value: Any) -> None:
    parts = field_path.split(".")
    if not parts or any(not p for p in parts):
        raise ScriptEditError(f"Invalid field path: {field_path!r}")
    if parts[0] == "generated_assets":
        raise ScriptEditError("patch_episode_script cannot change generated_assets; generating/regenerating assets is a separate explicit action")
    if parts[0] == "needs_replan":
        raise ScriptEditError("patch_episode_script cannot change the replan markers directly; the system recomputes them after the unit plan changes")
    if parts[0] == PENDING_AUTHORING_FIELD:
        # The pending-authoring marker follows whether the visual layer is complete; allowing patch would disguise an entry missing its visual layer as authored.
        raise ScriptEditError(
            f"patch_episode_script cannot change {PENDING_AUTHORING_FIELD}; it is set by adding an entry and cleared "
            "once the visual layer is complete or prompt authoring writes back"
        )
    if parts[0] == "end_frame_image":
        raise ScriptEditError("patch_episode_script cannot change end_frame_image; setting/clearing the end frame is a separate explicit action")
    if value is None and parts in (["image_prompt"], ["video_prompt"]):
        # None in a prompt is the "to be generated" state, written only by the mechanical script plan conversion; since the script
        # model accepts None, this is the only gate stopping patch from clearing an existing prompt. To rewrite a prompt give a new
        # value; to have the model fill it in, go through generate_episode_script(entry_ids=…).
        raise ScriptEditError(
            f"patch_episode_script cannot set {parts[0]} to null; the to-be-generated state is written only by the "
            "mechanical script plan conversion. To rewrite it, give a new prompt"
        )
    if parts[0] in {"segment_id", "scene_id", "unit_id", "shot_id"}:
        # patch may not change a shot id: ids are allocated by insert/split, structure validation does not check id uniqueness,
        # and if the Agent changes an id, other helpers that locate by id (update_scene_asset etc.) would write back to the wrong shot
        # or produce duplicate-id ambiguity. Adding/removing shots goes through the insert / split / remove operations of patch_episode_script.
        raise ScriptEditError(
            f"patch_episode_script cannot change the shot id field ({parts[0]}); ids are allocated by insert/split "
            "and cannot be changed directly"
        )
    cur: Any = obj
    # The three exception kinds are reported separately so the Agent's error message is more precise (typo vs type error vs missing intermediate node).
    for p in parts[:-1]:
        if not isinstance(cur, dict):
            raise ScriptEditError(f"Parent node is not an object (type {type(cur).__name__}): {field_path!r}")
        if p not in cur:
            raise ScriptEditError(f"Field path does not exist: {field_path!r}")
        if not isinstance(cur[p], dict):
            raise ScriptEditError(f"Parent node is not an object (key {p!r} has type {type(cur[p]).__name__}): {field_path!r}")
        cur = cur[p]
    if not isinstance(cur, dict):
        raise ScriptEditError(f"Parent node is not an object: {field_path!r}")
    # The leaf (last segment) may be missing: optional fields the LLM left out (video_prompt.dialogue / note etc. have default or
    # default_factory in the Pydantic model and may be omitted in JSON serialization) should be fillable by the Agent,
    # instead of forcing remove+insert to regenerate the whole shot. A missing parent node (intermediate path segment) still fails loud -- that is
    # a real typo (e.g. image_prompt.scen should be image_prompt.scene), and intermediate nodes should not be created out of thin
    # air on the dict. Structural errors are ultimately caught by the "not worse" structure check of the unified write entry.
    cur[parts[-1]] = value


def patch_field(script: dict[str, Any], item_id: str, field_path: str, value: Any) -> dict[str, Any]:
    """Locate a shot by id and set its (possibly nested) field. Pure setter; does not touch generated_assets."""
    items, id_field, _ = resolve_items(script)
    idx = _find_index(items, id_field, item_id)
    _set_nested(items[idx], field_path, value)
    return script


def _script_episode(script: dict[str, Any], ids: list[str]) -> int:
    episode = script.get("episode")
    if isinstance(episode, int) and not isinstance(episode, bool) and episode >= 1:
        return episode
    for item_id in ids:
        if (match := ITEM_ID_RE.match(item_id)) is not None:
            return int(match.group(1))
    return 1


def new_item_ids(script: dict[str, Any], count: int, *, floor: int = 0) -> list[str]:
    """IDs of new entries: take ``count`` numbers in sequence after the largest main number used in this episode; both Web and Agent additions take numbers here.

    ``floor`` is the largest main number used in this episode (``ProjectManager.item_id_floor``: the max of the ledger's recorded
    number and the numbers currently in the script); numbers are only allocated, never reused, and numbers of deleted entries are
    never issued to new entries again. Numbers don't backfill gaps and aren't derived from the anchor; entry order is determined
    only by array position. ``E{episode}S{number:02d}`` for the shot family, ``E{episode}U{number}`` for reference-to-video units.
    """
    items, id_field, kind = resolve_items(script)
    ids = [str(item.get(id_field)) for item in items if isinstance(item, dict)]
    episode = _script_episode(script, ids)
    issuer = ItemIdIssuer(episode, kind, max(floor, max_item_number(ids, episode)))
    taken = set(ids)
    issued: list[str] = []
    while len(issued) < count:
        if (item_id := issuer.issue()) not in taken:
            issued.append(item_id)
    return issued


def new_item_id(script: dict[str, Any], *, floor: int = 0) -> str:
    """The id of one new entry; see :func:`new_item_ids`."""
    return new_item_ids(script, 1, floor=floor)[0]


def insert_segment(
    script: dict[str, Any], after_id: str | None, new_item: dict[str, Any], *, floor: int = 0
) -> dict[str, Any]:
    """Insert a new entry after ``after_id``; when ``after_id`` is ``None`` insert at the front.

    The new entry's id field is always allocated by ``new_item_id``; ``generated_assets`` and ``end_frame_image`` are cleared.
    Other fields are provided by the caller; structural validity is checked by the unified write entry.
    """
    items, id_field, _ = resolve_items(script)
    idx = -1 if after_id is None else _find_index(items, id_field, after_id)
    item = deepcopy(new_item)
    item[id_field] = new_item_id(script, floor=floor)
    item["generated_assets"] = {}
    # End frame snapshots are named by shot id and there is no snapshot under the new id yet; a value the Agent brings along could only point at someone else's snapshot or an empty path.
    item.pop("end_frame_image", None)
    items.insert(idx + 1, item)
    return script


def remove_segment(script: dict[str, Any], item_id: str) -> dict[str, Any]:
    """Delete a shot by id. The deleted shot's assets go with it; ids of other shots are not changed."""
    items, id_field, _ = resolve_items(script)
    idx = _find_index(items, id_field, item_id)
    items.pop(idx)
    return script


def move_segment(script: dict[str, Any], item_id: str, after_id: str | None) -> dict[str, Any]:
    """Move ``item_id`` after ``after_id``; when ``after_id`` is ``None`` move to the front. Entry content and artifacts are unchanged."""
    if after_id == item_id:
        raise ScriptEditError(f"id={item_id!r} cannot be moved after itself")
    items, id_field, _ = resolve_items(script)
    item = items.pop(_find_index(items, id_field, item_id))
    idx = -1 if after_id is None else _find_index(items, id_field, after_id)
    items.insert(idx + 1, item)
    return script


def split_segment(
    script: dict[str, Any], item_id: str, parts: list[dict[str, Any]], *, floor: int = 0
) -> dict[str, Any]:
    """Split shot ``item_id`` into several using the part contents provided by the Agent.

    The first part keeps the original id and **keeps** ``generated_assets`` and ``end_frame_image`` uncleared -- treated as
    "anchor continuation", matching the anchor-assets-untouched semantics of ``insert_segment`` (same family of structural
    operations, uniform asset invalidation granularity). The remaining parts each take a new main number per the numbering rule
    for new entries (:func:`new_item_ids`, same meaning of ``floor``) and clear ``generated_assets`` and ``end_frame_image``
    (identity changed, old assets have no owner, back to pending for regeneration). If the Agent wants to tweak the original shot's
    content it should change fields with ``patch_episode_script``; anchor assets are kept on split so that one misuse of split
    doesn't invalidate all generated images/videos.

    For reference-to-video, the split is of top-level ``video_units`` (``item_id`` is the unit_id); each part is a complete new
    unit (each with its own ``shots``), not a finer split of the ``shots`` inside the original unit. ``duration_seconds`` is an
    independent unit field not derived from ``shots``, so each new part must give it itself; this function does not compute it.
    """
    if len(parts) < 2:
        raise ScriptEditError("split needs at least 2 parts")
    items, id_field, _ = resolve_items(script)
    idx = _find_index(items, id_field, item_id)
    anchor_assets = items[idx].get("generated_assets")
    anchor_end_frame = items[idx].get("end_frame_image")

    fresh_ids = iter(new_item_ids(script, len(parts) - 1, floor=floor))
    new_parts: list[dict[str, Any]] = []
    for offset, raw in enumerate(parts):
        part = deepcopy(raw)
        if offset == 0:
            part[id_field] = str(item_id)
            # Anchor continuation: keep the original shot's generated_assets (if the Agent brought its own
            # generated_assets in parts[0], the original shot's actual value wins; the Agent may not make up asset paths).
            if isinstance(anchor_assets, dict):
                part["generated_assets"] = deepcopy(anchor_assets)
            else:
                # Anchor generated_assets malformed (not a dict, e.g. list/str dirty data) -> degrade to an empty dict.
                # generated_assets the Agent brought in parts[0] (already copied into part by deepcopy(raw)) are also
                # overwritten and dropped here. The warning lets ops know, per the ADR-0003 addendum principle "no zero-signal success".
                # anchor_assets is None is treated as the normal "there was none" state; no warning.
                if anchor_assets is not None:
                    logger.warning(
                        "split_segment: anchor %r generated_assets has an unexpected shape (%s), falling back to an empty dict",
                        item_id,
                        type(anchor_assets).__name__,
                    )
                part["generated_assets"] = {}
            # End frame follows anchor continuation too: the original shot's actual value wins; the Agent may not rewrite the snapshot path in parts[0].
            if anchor_end_frame is None:
                part.pop("end_frame_image", None)
            else:
                part["end_frame_image"] = anchor_end_frame
        else:
            part[id_field] = next(fresh_ids)
            part["generated_assets"] = {}
            # There is no snapshot under a new id; a value the Agent brings along could only point at the anchor's snapshot.
            part.pop("end_frame_image", None)
        new_parts.append(part)

    items[idx : idx + 1] = new_parts
    return script
