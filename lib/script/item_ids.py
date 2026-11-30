"""Numbering of shots and video units: only allocated, never reused (modelled on the episode ID in ``docs/adr/0096``).

Entry IDs look like ``E3S05`` / ``E3U5``: episode ID prefix + letter (``S`` for the shot family, ``U`` for reference-to-video
units) + main sequence number; legacy split entries may also carry a ``_k`` suffix. The largest main number used in each episode
is recorded in :data:`ITEM_ID_HIGH_WATER_FIELD` on that episode's ledger entry in ``project.json`` and only ever rises; new
entries always take numbers after it, and both letters share one number line.

Every time a script is written, ``ProjectManager`` raises it to the largest main number in the script; write points outside the
script that claim numbers first (script plan drafts) take numbers via ``ProjectManager.reserve_item_ids``. Pre-upgrade data is
written by a migration from five sources: scripts, version history, the artifact manifest, the project trash and edit timelines.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

ITEM_ID_HIGH_WATER_FIELD = "item_id_high_water"

ITEM_ID_LETTERS: dict[str, str] = {"segments": "S", "scenes": "S", "shots": "S", "video_units": "U"}

ITEM_ID_RE = re.compile(r"^E(\d+)([SU])(\d+)(?:_\d+)?$")


def item_id_number(item_id: object, episode: int | None = None) -> int | None:
    """Main number of an entry ID; None if it is not an entry ID or the episode ID prefix is not ``episode``."""

    if not isinstance(item_id, str) or (match := ITEM_ID_RE.match(item_id)) is None:
        return None
    if episode is not None and int(match.group(1)) != episode:
        return None
    return int(match.group(3))


def max_item_number(item_ids: Iterable[object], episode: int) -> int:
    """Largest main number in ``item_ids`` belonging to ``episode``; 0 when there is none."""

    return max((number for item_id in item_ids if (number := item_id_number(item_id, episode)) is not None), default=0)


def format_item_id(episode: int, kind: str, number: int) -> str:
    """``E{episode}S{number:02d}`` for the shot family, ``E{episode}U{number}`` for reference-to-video units."""

    letter = ITEM_ID_LETTERS[kind]
    return f"E{episode}S{number:02d}" if letter == "S" else f"E{episode}U{number}"


def stored_item_id_high_water(entry: Mapping[str, Any] | None) -> int:
    value = entry.get(ITEM_ID_HIGH_WATER_FIELD) if entry is not None else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def raise_item_id_high_water(entry: dict[str, Any], *numbers: int) -> None:
    """Raise the high-water number on the episode entry to the max of ``numbers``; only rises, and the field is not written when there is no larger number."""

    high_water = max(stored_item_id_high_water(entry), *numbers, 0)
    if high_water > stored_item_id_high_water(entry):
        entry[ITEM_ID_HIGH_WATER_FIELD] = high_water


def episode_item_id_high_water(project: Mapping[str, Any], episode: int) -> int:
    """The largest number recorded for the episode in the ledger; 0 when the episode is not in the ledger."""

    episodes = project.get("episodes")
    for entry in episodes if isinstance(episodes, list) else []:
        if isinstance(entry, Mapping) and entry.get("episode") == episode:
            return stored_item_id_high_water(entry)
    return 0


class ItemIdIssuer:
    """Issue numbers sequentially after ``floor`` (the largest main number already used)."""

    def __init__(self, episode: int, kind: str, floor: int) -> None:
        self.episode = episode
        self.kind = kind
        self.last = max(floor, 0)

    def issue(self) -> str:
        self.last += 1
        return format_item_id(self.episode, self.kind, self.last)


def reissue_item_ids(items: list[Any], id_field: str, issuer: ItemIdIssuer) -> dict[str, str]:
    """Issue new IDs to every entry in array order, rewriting in place; return ``{old ID: new ID}`` (missing or duplicate old IDs are left out of the mapping)."""

    renamed: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        previous = item.get(id_field)
        item[id_field] = issuer.issue()
        if isinstance(previous, str) and previous and previous not in renamed:
            renamed[previous] = item[id_field]
    return renamed


__all__ = [
    "ITEM_ID_HIGH_WATER_FIELD",
    "ITEM_ID_LETTERS",
    "ITEM_ID_RE",
    "ItemIdIssuer",
    "episode_item_id_high_water",
    "format_item_id",
    "item_id_number",
    "max_item_number",
    "raise_item_id_high_water",
    "reissue_item_ids",
    "stored_item_id_high_water",
]
