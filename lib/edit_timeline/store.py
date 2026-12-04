"""File storage for edit timelines: ``edit_timelines/episode_{N}/{timeline_id}.json``, one file each.

Edit timelines are formal content, exported with the project archive, and not in the artifact manifest. Creating,
renaming, deleting, restoring from trash and writing revisions within one episode are serialised under that
episode's directory lock, guaranteeing unique display names within the episode and consecutive revision numbers.
Delete and restore: see :mod:`lib.edit_timeline.trash`.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from pathlib import Path

from pydantic import ValidationError

from lib.edit_timeline.errors import EditTimelineError
from lib.edit_timeline.model import EditTimelineDocument, is_timeline_id
from lib.infra.json_io import atomic_write_json
from lib.project.project_activity import record_project_activity
from lib.project.project_change_hints import build_change_label, emit_project_change_batch
from lib.project.project_manager import ProjectManager

logger = logging.getLogger(__name__)

EDIT_TIMELINES_DIRNAME = "edit_timelines"


def document_relpath(episode: int, timeline_id: str) -> str:
    """Project-relative path of an edit timeline document."""
    return f"{EDIT_TIMELINES_DIRNAME}/episode_{episode}/{timeline_id}.json"


def episode_timeline_dirs(project_dir: Path, episode: int | None = None) -> list[tuple[int, Path]]:
    root = project_dir / EDIT_TIMELINES_DIRNAME
    if not root.is_dir():
        return []
    found: list[tuple[int, Path]] = []
    with os.scandir(root) as entries:
        for entry in entries:
            prefix, _, number = entry.name.partition("_")
            if prefix != "episode" or not number.isdecimal():
                continue
            value = int(number)
            if value >= 1 and (episode is None or value == episode) and entry.is_dir():
                found.append((value, Path(entry.path)))
    return sorted(found)


def episode_timeline_dir_index(project_dir: Path) -> dict[int, list[Path]]:
    by_episode: dict[int, list[Path]] = {}
    for number, directory in episode_timeline_dirs(project_dir):
        by_episode.setdefault(number, []).append(directory)
    return by_episode


def _parse_document(path: Path, read_bytes: Callable[[Path], bytes] = Path.read_bytes) -> EditTimelineDocument:
    try:
        document = EditTimelineDocument.model_validate(json.loads(read_bytes(path).decode("utf-8")))
    except (OSError, ValueError, ValidationError) as exc:
        raise EditTimelineError("timeline_invalid", f"Edit timeline file cannot be parsed: {path.name}", file=path.name) from exc
    if document.id != path.stem:
        raise EditTimelineError("timeline_invalid", f"Edit timeline file does not match its ID: {path.name}", file=path.name)
    return document


class EditTimelineStore:
    def __init__(self, projects: ProjectManager, project_name: str) -> None:
        self._projects = projects
        self._project_name = project_name
        self._project_dir = projects.get_project_path(project_name)
        self._root = self._project_dir / EDIT_TIMELINES_DIRNAME

    def _episode_dir(self, episode: int) -> Path:
        return self._root / f"episode_{episode}"

    def _episode_dirs(self, episode: int | None = None) -> list[tuple[int, Path]]:
        return episode_timeline_dirs(self._project_dir, episode)

    @staticmethod
    def _parse(path: Path) -> EditTimelineDocument:
        return _parse_document(path)

    def list_documents(
        self,
        episode: int | None = None,
        *,
        strict: bool = False,
        episode_dirs: Sequence[Path] | None = None,
    ) -> list[EditTimelineDocument]:
        """List edit timelines (by episode, then by creation time).

        Unparsable files are skipped and logged by default; with ``strict`` raise ``timeline_invalid``.
        """
        documents: list[EditTimelineDocument] = []
        targets = (
            [(episode, directory) for directory in episode_dirs]
            if episode is not None and episode_dirs is not None
            else self._episode_dirs(episode)
        )
        for number, directory in targets:
            for path in sorted(directory.glob("*.json")):
                if not is_timeline_id(path.stem):
                    continue
                try:
                    document = self._parse(path)
                except EditTimelineError:
                    if strict:
                        raise
                    logger.warning("skipping unparseable edit timeline file: %s", path, exc_info=True)
                    continue
                if document.episode == number:
                    documents.append(document)
        documents.sort(key=lambda document: (document.episode, document.created_at, document.id))
        return documents

    def has_documents(self, episode: int) -> bool:
        """Whether the episode directory has any edit timeline files; only file names are checked, content is not parsed; for overview views that only need counts."""
        directory = self._episode_dir(episode)
        if not directory.is_dir():
            return False
        return any(is_timeline_id(path.stem) for path in directory.glob("*.json"))

    def find(self, timeline_id: str) -> EditTimelineDocument:
        if is_timeline_id(timeline_id):
            for number, directory in self._episode_dirs():
                path = directory / f"{timeline_id}.json"
                if path.is_file():
                    document = self._parse(path)
                    if document.episode != number:
                        raise EditTimelineError(
                            "timeline_invalid", f"Edit timeline file does not match its episode: {path.name}", file=path.name
                        )
                    return document
        raise EditTimelineError("timeline_not_found", f"Edit timeline '{timeline_id}' does not exist", timeline_id=timeline_id)

    @contextmanager
    def locked_episode(self, episode: int) -> Generator[None]:
        """Serialise writes to one episode's edit timelines."""
        with self._projects.file_lock(self._episode_dir(episode)):
            yield

    def write(self, document: EditTimelineDocument) -> None:
        """Atomically write the whole document; the caller must hold the episode lock."""
        path = self._episode_dir(document.episode) / f"{document.id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, document.model_dump(mode="json"))
        self.changed(document.episode)

    def changed(self, episode: int) -> None:
        """An episode's edit timelines were added, deleted or changed: record project activity and send a refresh signal."""
        # Edit timelines are JSON and their mtime does not count as project activity; after deletion even the file is gone, so record it here.
        record_project_activity(self._project_dir)
        emit_project_change_batch(
            self._project_name,
            [
                {
                    "entity_type": "episode",
                    "action": "updated",
                    "entity_id": str(episode),
                    "episode": episode,
                    **build_change_label("episode", episode=episode),
                    "focus": None,
                    "important": False,
                }
            ],
        )


def read_timeline_document(
    project_dir: Path, episode: int, timeline_id: str, *, read_bytes: Callable[[Path], bytes] = Path.read_bytes
) -> EditTimelineDocument | None:
    """Read one edit timeline directly by episode and ID; None when the file is missing, unparsable or does not match its episode.

    For readers that only hold the project directory (artifact freshness checks); does not take the episode lock.
    """
    if not is_timeline_id(timeline_id):
        return None
    path = project_dir / EDIT_TIMELINES_DIRNAME / f"episode_{episode}" / f"{timeline_id}.json"
    if not path.is_file():
        return None
    try:
        document = _parse_document(path, read_bytes)
    except EditTimelineError:
        return None
    return document if document.episode == episode else None


__all__ = [
    "EDIT_TIMELINES_DIRNAME",
    "EditTimelineStore",
    "document_relpath",
    "episode_timeline_dir_index",
    "episode_timeline_dirs",
    "read_timeline_document",
]
