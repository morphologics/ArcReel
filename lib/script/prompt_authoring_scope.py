"""Target selection for prompt authoring: which visual-layer fields to write for which entries this time, and which existing
content an explicit rewrite replaces.

Gap-filling works on whole visual-layer fields: for shot-type entries ``image_prompt`` / ``video_prompt`` are judged separately,
existing ones are kept and only the missing one is filled, without looking at empty fields inside a structured prompt; for
reference-to-video units the body is the visual layer, expanded per the pending-authoring marker, rewritten even if non-empty;
once the marker is cleared, only an explicit rewrite changes it. Naming entries only sets the scope; it does not authorize overwriting.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from lib.infra.content_digest import prefixed
from lib.script.script_models import PENDING_AUTHORING_FIELD

VISUAL_LAYER_FIELDS: dict[str, tuple[str, ...]] = {
    "segments": ("image_prompt", "video_prompt"),
    "scenes": ("image_prompt", "video_prompt"),
    "shots": ("image_prompt", "video_prompt"),
    "video_units": ("text",),
}


def visual_field_filled(value: Any) -> bool:
    """A visual-layer field has content: a non-blank string, or a non-empty structured prompt."""
    return bool(value.strip() if isinstance(value, str) else value)


def visual_layer_complete(kind: str, item: Mapping[str, Any]) -> bool:
    """All visual-layer fields of the entry have content."""
    return all(visual_field_filled(item.get(field)) for field in VISUAL_LAYER_FIELDS[kind])


@dataclass(frozen=True, slots=True)
class AuthoringEntry:
    """One authoring entry: the visual-layer fields written back this time, and those among them that replace existing content."""

    entry_id: str
    fields: tuple[str, ...]
    overwritten: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PromptAuthoringSelection:
    """Targets of one prompt authoring run (in script order), plus entries in scope skipped because their visual layer is complete."""

    entries: tuple[AuthoringEntry, ...]
    skipped: tuple[str, ...]

    @property
    def overwritten(self) -> tuple[AuthoringEntry, ...]:
        return tuple(entry for entry in self.entries if entry.overwritten)


def _fill_fields(kind: str, item: Mapping[str, Any]) -> tuple[str, ...]:
    if kind == "video_units":
        return VISUAL_LAYER_FIELDS[kind] if item.get(PENDING_AUTHORING_FIELD) is True else ()
    return tuple(field for field in VISUAL_LAYER_FIELDS[kind] if not visual_field_filled(item.get(field)))


def select_prompt_authoring(
    items: Sequence[Mapping[str, Any]],
    *,
    kind: str,
    id_field: str,
    entry_ids: Iterable[str] = (),
    rewrite: bool = False,
) -> PromptAuthoringSelection:
    """Select authoring targets by scope and mode.

    When ``entry_ids`` is empty, the scope is all entries with the pending-authoring marker; otherwise it is those entries (the caller
    first confirms they are all in the script). Gap-filling only writes missing visual-layer fields; ``rewrite`` writes all
    visual-layer fields of entries in scope, and fields that gap-filling would not have written but that already have content are
    recorded as ``overwritten`` -- the losses an explicit rewrite needs confirmed.
    """
    requested = set(entry_ids)
    entries: list[AuthoringEntry] = []
    skipped: list[str] = []
    for item in items:
        entry_id = str(item[id_field])
        in_scope = entry_id in requested if requested else item.get(PENDING_AUTHORING_FIELD) is True
        if not in_scope:
            continue
        fill = _fill_fields(kind, item)
        if rewrite:
            overwritten = tuple(
                field
                for field in VISUAL_LAYER_FIELDS[kind]
                if field not in fill and visual_field_filled(item.get(field))
            )
            entries.append(AuthoringEntry(entry_id, VISUAL_LAYER_FIELDS[kind], overwritten))
        elif fill:
            entries.append(AuthoringEntry(entry_id, fill))
        else:
            skipped.append(entry_id)
    return PromptAuthoringSelection(entries=tuple(entries), skipped=tuple(skipped))


@dataclass(frozen=True, slots=True)
class PromptOverwrite:
    """Existing visual-layer content that an explicit rewrite will replace.

    ``fingerprint`` is the content fingerprint of the final script at read time, exposed as ``revision``: the caller passes it back
    when accepting the overwrite; if the final script changed since then, it counts as not accepted and is refused again with the new list.
    """

    fingerprint: str | None
    entries: tuple[AuthoringEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": prefixed(self.fingerprint) if self.fingerprint is not None else None,
            "entries": [{"id": entry.entry_id, "fields": list(entry.overwritten)} for entry in self.entries],
        }


class PromptOverwriteRequired(ValueError):
    """An explicit rewrite would replace existing visual-layer content, and the caller gave no overwrite token matching the current final script."""

    def __init__(self, overwrite: PromptOverwrite) -> None:
        ids = ", ".join(entry.entry_id for entry in overwrite.entries)
        super().__init__(f"An explicit rewrite would replace the existing visual-layer content of these entries;"
            f" confirm the overwrite first: {ids}")
        self.overwrite = overwrite


_FIELD_KEYS: dict[str, str] = {
    "image_prompt": "prompt_overwrite_field_image_prompt",
    "video_prompt": "prompt_overwrite_field_video_prompt",
    "text": "prompt_overwrite_field_text",
}


def render_prompt_overwrite_text(overwrite: Mapping[str, Any], translate: Callable[..., str]) -> str:
    """Render ``PromptOverwrite.to_dict()`` into loss-list text, shared by the Web confirm dialog and the Agent receipt."""
    entries: list[Mapping[str, Any]] = list(overwrite.get("entries") or ())
    separator = translate("script_overwrite_separator")
    rendered = [
        translate(
            "prompt_overwrite_entry",
            id=entry.get("id", ""),
            fields=separator.join(translate(_FIELD_KEYS[field]) for field in entry.get("fields") or ()),
        )
        for entry in entries
    ]
    return "\n".join(
        [
            translate("prompt_overwrite_summary", count=len(entries)),
            translate("prompt_overwrite_entries", entries=separator.join(rendered)),
        ]
    )


def prompt_overwrite_with_text(overwrite: Mapping[str, Any], translate: Callable[..., str]) -> dict[str, Any]:
    """Attach the rendered loss-list text (``text``) to the overwrite list."""
    return {**overwrite, "text": render_prompt_overwrite_text(overwrite, translate)}


__all__ = [
    "VISUAL_LAYER_FIELDS",
    "AuthoringEntry",
    "PromptAuthoringSelection",
    "PromptOverwrite",
    "PromptOverwriteRequired",
    "prompt_overwrite_with_text",
    "render_prompt_overwrite_text",
    "select_prompt_authoring",
    "visual_field_filled",
    "visual_layer_complete",
]
