"""Final touches before an episode script is written to disk, and the episode script projected from a script plan.

Scripts written by prompt authoring, content-review conversion and legacy project migration all get their final touches here:
episode number and entry id prefixes, pending-authoring and replan markers, project-level fields, novel info and metadata.
Reference-to-video's override by confirmed duration and validation against effective duration options depend on runtime video
capability values, so they stay in ``ScriptGenerator._add_metadata``, sandwiched between the two finishing stages.

This module does not touch text generation or provider config, so migration steps can import it directly.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from lib.episode.episode_ids import episode_title
from lib.script.script_models import PENDING_AUTHORING_FIELD
from lib.script.script_plan_entries import ScriptPlanKind, plan_entry_content, plan_variant
from lib.script.script_skeleton import resolve_declared_kind, resolve_kind_items, rewrite_episode_prefix
from lib.speech.speech_composition import admit_script_unit

#: Marker written to ``metadata.generator`` in scripts produced by content review: entries are projected from the script plan, not via a text model.
SCRIPT_PLAN_CONVERSION_GENERATOR = "script_plan_conversion"

#: Marker written to ``metadata.generator`` in scripts created by "start from blank": entries are hand-written by the creator, not via a text model.
BLANK_SCRIPT_GENERATOR = "blank"


def episode_ledger_entry(project: Mapping[str, Any], episode: int) -> dict[str, Any]:
    """Get the project.json episodes entry by episode number; return an empty dict if missing."""

    episodes = project.get("episodes")
    return next(
        (entry for entry in episodes or [] if isinstance(entry, dict) and entry.get("episode") == episode),
        {},
    )


def ledger_outline(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize the ledger entry's outline field to a dict (missing / malformed returns an empty dict)."""

    raw_outline = entry.get("outline")
    return raw_outline if isinstance(raw_outline, dict) else {}


def prepare_script_entries(script_data: dict[str, Any], *, project: Mapping[str, Any], episode: int) -> list[str]:
    """Write the episode number, rewrite entry id prefixes, reset pending-authoring and replan markers; return the rewritten entry ids (in entry order)."""

    # The CLI argument --episode is the single source of truth for the episode number. The AI output schema has no episode field;
    # it is filled in here before writing to disk.
    script_data["episode"] = int(episode)
    # Fallback rewrite of the E\d+ prefix in segment/scene/unit IDs, so an LLM writing the wrong episode number does not cause
    # cross-episode file name collisions (e.g. storyboards/scene_E1S01.png being overwritten by E2).
    ep = int(episode)
    # segment/scene/shot/unit ID prefixes all go through canonical resolution to fix the skeleton + resolve_kind_items to find the
    # entry array and id field to rewrite (all three reference-to-video content_modes map to video_units, so no branching by generation mode).
    kind = resolve_declared_kind(project.get("content_mode", "narration"), project.get("generation_mode"))
    raw_items, id_field, _kind = resolve_kind_items(script_data, kind=kind)
    # In the raw dict saved as a degraded fallback after validation failure, this array may be a non-list dirty value (LLM wrote a scalar);
    # `... or []` only guards falsy values, not truthy scalars, so the isinstance guard avoids a crash when iterating with `for`.
    items = raw_items if isinstance(raw_items, list) else []
    rewritten_ids: list[str] = []
    for item in items:
        if isinstance(item, dict) and id_field in item:
            item[id_field] = rewrite_episode_prefix(item.get(id_field), ep)
            rewritten_ids.append(str(item[id_field]))

    for item in items:
        if not isinstance(item, dict):
            continue
        # The visual layer of entries produced this round has already been written back by prompt authoring; content-review conversion re-sets the markers for all entries after this.
        item.pop(PENDING_AUTHORING_FIELD, None)
        admission = admit_script_unit(kind, item, ignore_marker=True)
        if admission.allowed:
            item.pop("needs_replan", None)
        else:
            item["needs_replan"] = True
    return rewritten_ids


def finish_script_document(
    script_data: dict[str, Any], *, project: Mapping[str, Any], episode: int, generator: str
) -> dict[str, Any]:
    """Fill in project-level fields, ledger hooks, novel info and metadata; strip obsolete fields."""

    content_mode = project.get("content_mode", "narration")
    # content_mode is strictly the "content type" (narration/drama/ad); the "video source" dimension is a project-level fact,
    # and the script stores no generation mode marker -- generation dispatch always reads the project's generation mode.
    # Reference-to-video scripts must be force-overridden: ReferenceVideoScript.content_mode has a Pydantic default of
    # "narration", so setdefault cannot get the project-level true value; for non-reference episodes the LLM already produces
    # narration/drama in the schema, and setdefault is only a fallback.
    if content_mode != "ad" and project.get("generation_mode") == "reference_video":
        script_data["content_mode"] = content_mode
    else:
        script_data.setdefault("content_mode", content_mode)

    # Episode-level hook / next-episode teaser: the episode ledger is the single source of truth for hook design; always override
    # with the ledger value (the LLM does not fill these; model_dump would only leave None defaults). None when the ledger has no planning data.
    # ad is always a single episode with no episode ledger concept, and its script model doesn't hold these two fields, so injection is skipped.
    if content_mode != "ad":
        entry = episode_ledger_entry(project, int(episode))
        script_data["hook"] = entry.get("hook")
        script_data["next_episode_teaser"] = ledger_outline(entry).get("next_episode_teaser")

    # Add novel info
    # Note the guard semantics: the novel field is hidden via SkipJsonSchema, but default_factory=NovelInfo
    # makes model_dump always output a {"title":"","chapter":""} placeholder. So checking "does the key exist"
    # cannot catch the real "not injected" state; it must be judged by content: re-inject if either title or chapter is empty.
    novel = script_data.get("novel")
    if not isinstance(novel, dict) or not novel.get("title") or not novel.get("chapter"):
        script_data["novel"] = {
            "title": project.get("title", ""),
            "chapter": episode_title(project, int(episode)),
        }
    novel = script_data.get("novel")
    if isinstance(novel, dict):
        novel.pop("source_file", None)

    # Strip script-level generation_mode: the source of truth for generation mode is project.json; the script keeps no marker.
    # On validation failure script_data is the dict returned by the backend as is (not filtered by the model), and regenerating an
    # existing script also brings the old value in -- if not deleted here it would go back to disk with the write.
    script_data.pop("generation_mode", None)

    now = datetime.now(UTC).isoformat()
    script_data.setdefault("metadata", {})
    script_data["metadata"]["created_at"] = now
    script_data["metadata"]["updated_at"] = now
    script_data["metadata"]["generator"] = generator

    # Strip obsolete episode-level aggregate fields: entry count, total duration and character/scene/prop aggregates are derived
    # values obtainable by reading the script body; the project summary computes them on read, and storing a copy would only drift from the body.
    script_data["metadata"].pop("total_scenes", None)
    script_data["metadata"].pop("estimated_duration_seconds", None)
    script_data.pop("duration_seconds", None)
    script_data.pop("characters_in_episode", None)
    script_data.pop("clues_in_episode", None)

    return script_data


def build_materialized_script(
    project: Mapping[str, Any],
    episode: int,
    *,
    plan_kind: ScriptPlanKind,
    plan_entries: Sequence[Mapping[str, Any]],
    title: str | None,
) -> dict[str, Any]:
    """Project script plan entries into an episode's final script, without writing to disk or reading the script plan file.

    All entries are pending authoring with an empty visual layer; reference-to-video unit body, duration and source text come from
    the script plan. The title is ``title`` (only legacy project migration keeps the drama plan title), otherwise the episode
    ledger title; if the ledger title is empty it stays empty and the display layer derives the episode name from its airing
    position. Content review always uses the ledger title. Content review and legacy project migration share this one projection.
    """

    items: list[dict[str, Any]] = []
    for entry in plan_entries:
        content = plan_entry_content(plan_kind, entry)
        if plan_kind != "reference_video":
            content = {**content, "image_prompt": None, "video_prompt": None}
        items.append(content)
    items_key = plan_variant(plan_kind).skeleton_kind
    script_data: dict[str, Any] = {"title": title or episode_title(project, episode), items_key: items}
    prepare_script_entries(script_data, project=project, episode=episode)
    finish_script_document(script_data, project=project, episode=episode, generator=SCRIPT_PLAN_CONVERSION_GENERATOR)
    for item in script_data[items_key]:
        item[PENDING_AUTHORING_FIELD] = True
    return script_data


def build_blank_script(project: Mapping[str, Any], episode: int) -> dict[str, Any]:
    """The episode's final script for "start from blank": skeleton chosen by the project's two axes, entry array empty, not written to disk.

    The title is the episode ledger title; empty if the ledger title is empty.
    """
    items_key = resolve_declared_kind(project.get("content_mode"), project.get("generation_mode"))
    script_data: dict[str, Any] = {"title": episode_title(project, episode), items_key: []}
    prepare_script_entries(script_data, project=project, episode=episode)
    return finish_script_document(script_data, project=project, episode=episode, generator=BLANK_SCRIPT_GENERATOR)


__all__ = [
    "BLANK_SCRIPT_GENERATOR",
    "SCRIPT_PLAN_CONVERSION_GENERATOR",
    "build_blank_script",
    "build_materialized_script",
    "episode_ledger_entry",
    "finish_script_document",
    "ledger_outline",
    "prepare_script_entries",
]
