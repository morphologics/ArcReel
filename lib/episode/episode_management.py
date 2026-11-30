"""Episode management: create, reorder and delete an episode (ADR 0096).

- **Create** (:func:`create_episode`): allocate a new episode ID and insert after the given episode, by default at
  the end of the episode order. When the title is left empty, the UI shows "Episode N" by episode position; with
  source text it is an episode with its own source, otherwise an episode without source.
- **Reorder** (:func:`move_episode`): episodes with their own source and episodes without source can be put in any
  position, including between two cut episodes; cut episodes placed in the whole source always stay in source
  position order among themselves, and moves that violate this order are rejected.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from lib.episode.episode_ids import allocate_episode_ids
from lib.episode.episode_ledger import normalize_source_text, parse_positive_episode_num
from lib.episode.episode_paths import episode_script_relpath
from lib.episode.episode_source_commands import write_episode_source_file
from lib.episode.episode_sources import SOURCE_ORIGIN_FIELD, SourceOrigin, cut_episode_placements, discover_sources
from lib.episode.source_kinds import SourceKind, record_episode_kind

if TYPE_CHECKING:
    from lib.project.project_manager import ProjectManager


class EpisodeManagementError(ValueError):
    """Episode management rejected; ``code`` is a stable reason code that entry points map to status codes and copy. The ledger is not changed."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _ledger(project: dict[str, Any]) -> list[dict[str, Any]]:
    raw = project.get("episodes")
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(entry, dict) for entry in raw):
        raise EpisodeManagementError("ledger_invalid", "Episode ledger has an unexpected shape")
    return raw


def _index_of(entries: list[dict[str, Any]], episode: int) -> int:
    index = next(
        (i for i, entry in enumerate(entries) if parse_positive_episode_num(entry.get("episode")) == episode), None
    )
    if index is None:
        raise EpisodeManagementError("episode_not_found", f"Episode (id={episode}) is not in the ledger")
    return index


def create_episode(
    pm: ProjectManager,
    project_name: str,
    *,
    after: int | None = None,
    title: str = "",
    hook: str = "",
    source_text: str | None = None,
    source_kind: SourceKind | None = None,
) -> int:
    """Create an episode and return the new episode ID. ``after`` is the episode to insert after; None puts it at the end of the episode order.

    When ``source_text`` is non-empty after stripping surrounding whitespace, it is written as the episode source and
    this is an episode with its own source; drama projects record ``source_kind`` (default novel). Otherwise it is an
    episode without source and has no kind.
    """
    text = normalize_source_text(source_text) if source_text is not None else ""
    project_dir = pm.get_project_path(project_name)
    with pm.locked_source_registration(project_name) as (_source_dir, project, undo):
        if project.get("content_mode") == "ad":
            raise EpisodeManagementError("ad_episode_locked", "Ad/short projects have a single episode; episodes cannot be added or deleted")
        entries = _ledger(project)
        insert_at = len(entries) if after is None else _index_of(entries, after) + 1
        (episode,) = allocate_episode_ids(project, 1)
        origin = SourceOrigin.NONE
        if text.strip():
            write_episode_source_file(project_dir, episode, text, archive_existing=True, undo=undo)
            origin = SourceOrigin.OWN
        entry: dict[str, Any] = {
            "episode": episode,
            "title": title.strip(),
            "script_file": episode_script_relpath(episode),
            SOURCE_ORIGIN_FIELD: origin.value,
        }
        if hook.strip():
            entry["hook"] = hook.strip()
        if origin is SourceOrigin.OWN:
            record_episode_kind(project, entry, source_kind)
        project["episodes"] = [*entries[:insert_at], entry, *entries[insert_at:]]
    return episode


def move_episode(pm: ProjectManager, project_name: str, episode: int, *, after: int | None) -> None:
    """Move this episode after ``after``; when ``after`` is None, move it to the front. Placed cut episodes must keep source order among themselves."""
    project_dir = pm.get_project_path(project_name)

    def _mutate(project: dict[str, Any]) -> None:
        entries = list(_ledger(project))
        if after == episode:
            _index_of(entries, episode)
            return
        moving = entries.pop(_index_of(entries, episode))
        insert_at = 0 if after is None else _index_of(entries, after) + 1
        entries.insert(insert_at, moving)
        placements = cut_episode_placements(project, discover_sources(project_dir, project))
        positions = [
            placements[num].position
            for entry in entries
            if (num := parse_positive_episode_num(entry.get("episode"))) is not None and num in placements
        ]
        if positions != sorted(positions):
            raise EpisodeManagementError("cut_order_locked", "Cut episodes follow their source position; their order cannot be swapped")
        project["episodes"] = entries

    pm.update_project(project_name, _mutate)


__all__ = ["EpisodeManagementError", "create_episode", "move_episode"]
