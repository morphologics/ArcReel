"""How shots and video units are referred to in front of the creator: position in the episode's array (from 1) and a body excerpt.

Entry IDs are only allocated, never reused, and mean nothing to the creator; the UI refers to entries by position, plus the
first dozen or so characters of the body to tell them apart. The body is taken the same way as ``itemExcerpt`` in the frontend
``frontend/src/utils/episode-item.ts``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_ITEM_ARRAYS: tuple[tuple[str, str], ...] = (
    ("segments", "segment_id"),
    ("scenes", "scene_id"),
    ("shots", "shot_id"),
    ("video_units", "unit_id"),
)

_EXCERPT_LENGTH = 16
_MENTION = re.compile(r"@\[([^\]]*)\]")


def find_item(script: Mapping[str, Any], item_id: str) -> tuple[int, Mapping[str, Any]] | None:
    """The entry's position in the episode's script (from 1) and the entry itself; None when not in the script."""
    for array_key, id_field in _ITEM_ARRAYS:
        items = script.get(array_key)
        if not isinstance(items, list):
            continue
        for index, item in enumerate(items, start=1):
            if isinstance(item, Mapping) and item.get(id_field) == item_id:
                return index, item
    return None


def item_excerpt(item: Mapping[str, Any]) -> str:
    """The first dozen or so characters of the body, whitespace collapsed to one space, truncated by code point, ending with "…" when truncated."""
    body = " ".join(_body(item).split())
    return body if len(body) <= _EXCERPT_LENGTH else f"{body[:_EXCERPT_LENGTH]}…"


def position_snapshot(script: Mapping[str, Any], item_id: str) -> dict[str, Any]:
    """The naming snapshot stored in a deletion record, ``{"item_position", "item_excerpt"}``; empty when the entry is not in the script."""
    found = find_item(script, item_id)
    if found is None:
        return {}
    position, item = found
    return {"item_position": position, "item_excerpt": item_excerpt(item)}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _image_prompt_scene(item: Mapping[str, Any]) -> str:
    prompt = item.get("image_prompt")
    if isinstance(prompt, Mapping):
        return _text(prompt.get("scene"))
    return _text(prompt)


def _body(item: Mapping[str, Any]) -> str:
    """Entry body: source text for narration, scene description for drama, voice-over for ad/short, body text for video units."""
    if "segment_id" in item:
        return _text(item.get("novel_text"))
    if "unit_id" in item:
        return _MENTION.sub(r"@\1", _text(item.get("text")))
    if "shot_id" in item:
        return _text(item.get("voiceover_text")) or _image_prompt_scene(item)
    return _text(item.get("scene_description")) or _image_prompt_scene(item) or _text(item.get("source_text"))


__all__ = ["find_item", "item_excerpt", "position_snapshot"]
