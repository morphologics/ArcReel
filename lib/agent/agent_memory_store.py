"""Storage service for Agent memory directories: single implementation of list / read / upsert / delete / clear.

Parameterized by directory, so project memory and user memory share one class -- both levels have exactly the same
file name rules, size limits, index over-limit rules and frontmatter parsing; separate copies would make the two REST
routes' behaviour diverge over time. The index's line / byte counts and over-limit check come from
``lib.agent.agent_memory_index``, the same source as the truncation rules used when session assembly injects the user
memory index.

A missing directory is always treated as empty: memory is created by the Agent on demand, and a creator opening the
memory page before the Agent writes its first memory should not see an error.

No locks, no conflict detection: single-file writes go through a temp file in the same directory + rename for atomic
persistence; of two concurrent PUTs the later write wins, and reads always see one complete write, never half a file.
Deleting and clearing project memory moves it into the project trash under the project lock (``docs/adr/0107``); user
memory is deleted directly.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from lib.agent.agent_memory_index import INDEX_FILENAME, memory_index_stats
from lib.agent.agent_memory_paths import project_memory_dir
from lib.artifacts.formal_write import project_metadata_lock
from lib.infra.api_errors import BadRequestError, NotFoundError
from lib.infra.json_io import atomic_write_bytes
from lib.infra.path_safety import PathTraversalError, safe_join, try_safe_join
from lib.project import project_trash
from lib.project.project_activity import record_project_activity

#: Body size limit for a single memory file. Over the limit the write is rejected, so the creator splits it rather than the Agent reading a big file every turn.
MAX_FILE_BYTES = 256 * 1024

MEMORY_TYPES = frozenset({"user", "feedback", "project", "reference"})

#: File name limit: together with ``_FILENAME_PATTERN`` it forms one yardstick for visibility and readability/writability.
FILENAME_MAX_LENGTH = 100

# Spaces and parentheses are allowed: when the trash restores to an occupied original name it becomes ``name (n).md``.
_FILENAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._() -]*\.md$"


def is_valid_memory_filename(filename: str) -> bool:
    """Whether ``filename`` is a valid top-level memory file name.

    The first character is restricted to alphanumerics, so hidden files starting with ``.`` and temp files of atomic
    writes are both invalid: temp files neither appear in the list nor get read/written as memory.
    """
    return len(filename) <= FILENAME_MAX_LENGTH and re.fullmatch(_FILENAME_PATTERN, filename) is not None


def parse_memory_frontmatter(raw: bytes) -> dict[str, Any] | None:
    """Parse a memory file's YAML frontmatter, returning ``{name, description, type}``.

    This is the only YAML parsing point of the memory domain: parsing happens server-side, the frontend only consumes
    results already judged valid. Missing frontmatter, YAML syntax errors, non-objects, or ``type`` not in
    :data:`MEMORY_TYPES` all return ``None`` -- memory files are written freely by the Agent, incomplete metadata is normal
    rather than an error; the file is simply untagged and should not fail the whole list request.
    """
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None

    lines = content.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    try:
        end = lines.index("---", 1)
    except ValueError:
        return None
    try:
        loaded: Any = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError:
        return None
    if not isinstance(loaded, dict):
        return None

    memory_type = loaded.get("type")
    if not isinstance(memory_type, str) or memory_type not in MEMORY_TYPES:
        return None
    return {
        "name": _optional_text(loaded.get("name")),
        "description": _optional_text(loaded.get("description")),
        "type": memory_type,
    }


def _optional_text(value: object) -> str | None:
    """Optional text field in frontmatter: non-strings or blanks are treated as not set."""
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


@dataclass(frozen=True)
class AgentMemoryStore:
    """Read/write facade for one memory directory. ``directory`` is derived by ``lib.agent.agent_memory_paths``.

    ``project_dir`` is given only for project memory: after a successful write, delete or clear, the project's last activity time is advanced.
    """

    directory: Path
    project_dir: Path | None = None

    @classmethod
    def for_project(cls, project_dir: Path) -> AgentMemoryStore:
        """Read/write facade for project memory."""
        return cls(project_memory_dir(project_dir), project_dir=project_dir)

    def overview(self) -> dict[str, Any]:
        """List response: directory path, index stats and all visible memory entries.

        ``path`` is the absolute server-side path, so the creator can open the memory directory directly in a file
        manager; it is a path, not UI copy, so it does not go through i18n.

        An entry may be deleted between enumeration and per-item reading (a delete or clear in another tab); that entry
        is skipped and the rest are listed as usual -- one file disappearing should not make the whole memory page error.
        """
        index = {"exists": False, "line_count": 0, "byte_size": 0, "over_limit": False}
        files: list[dict[str, Any]] = []
        for path in self._visible_paths():
            if path.name == INDEX_FILENAME:
                index = _index_stats(path)
                continue
            stat = _stat_or_none(path)
            if stat is None:
                continue
            files.append(
                {
                    "name": path.name,
                    "size": stat.st_size,
                    "modified_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
                    "frontmatter": parse_memory_frontmatter(_read_bytes_or_empty(path)),
                }
            )
        return {"path": str(self.directory), "index": index, "files": files}

    def read(self, filename: str) -> bytes:
        """Read the raw bytes of a single memory file.

        Bytes are returned as is without decoding first: memory files are written freely by the Agent, so when non-UTF-8
        bytes sneak in, the body can still be returned for the creator to fix, rather than the whole read path degrading to 500.
        """
        path = self._resolve(filename)
        if not path.is_file():
            raise NotFoundError("memory_file_not_found", filename=filename)
        try:
            return path.read_bytes()
        except OSError as exc:
            raise NotFoundError("memory_file_not_found", filename=filename) from exc

    def write(self, filename: str, content: bytes) -> None:
        """Idempotent upsert: create the directory if missing; reject when the body exceeds :data:`MAX_FILE_BYTES`.

        If the target name is occupied by a directory, reject as an invalid file name, consistent with how read, delete
        and list treat a same-named directory: the memory directory is writable by the Agent, and after it drops a
        ``notes.md/`` subdirectory ``os.replace`` would raise ``IsADirectoryError``; the creator could neither save nor
        delete it in the file cabinet, leaving only clearing the whole directory.
        """
        path = self._resolve(filename, ensure_directory=True)
        if path.is_dir():
            raise BadRequestError("memory_invalid_filename", filename=filename)
        if len(content) > MAX_FILE_BYTES:
            raise BadRequestError("memory_file_too_large", filename=filename, limit_kib=MAX_FILE_BYTES // 1024)
        atomic_write_bytes(path, content)
        self._record_activity()

    def delete(self, filename: str) -> None:
        """Delete a single memory file; the index ``MEMORY.md`` can be deleted too."""
        path = self._resolve(filename)
        if not path.is_file():
            raise NotFoundError("memory_file_not_found", filename=filename)
        try:
            if self.project_dir is None:
                path.unlink()  # hard-delete: out-of-scope -- 用户记忆不属于任何项目
            else:
                rel = self._project_rel(self.project_dir, filename)
                with project_metadata_lock(self.project_dir):
                    project_trash.record_deletion(self.project_dir, {"kind": "memory", "path": rel}, [rel])
        except FileNotFoundError as exc:
            raise NotFoundError("memory_file_not_found", filename=filename) from exc
        self._record_activity()

    def clear(self) -> None:
        """Clear the whole memory directory, then recreate it empty without generating an empty index.

        The index is rebuilt by the Agent when it writes its first memory; pre-creating an empty ``MEMORY.md`` would only
        make the list show a 0-line index, indistinguishable from "nothing there".
        """
        if self.project_dir is not None and self.directory.is_dir() and not self.directory.is_symlink():
            with project_metadata_lock(self.project_dir):
                files = [
                    self._project_rel(self.project_dir, path.relative_to(self.directory).as_posix())
                    for path in sorted(self.directory.rglob("*"))
                    if path.is_file() and not path.is_symlink()
                ]
                if files:
                    obj = {"kind": "memory", "path": self.directory.relative_to(self.project_dir).as_posix()}
                    project_trash.record_deletion(self.project_dir, obj, files)
        if self.project_dir is None:
            # hard-delete: out-of-scope -- 用户记忆不属于任何项目
            shutil.rmtree(self.directory, ignore_errors=True)
        # Project memory can be written concurrently by the Agent; the directory is kept after moving to the trash, to avoid hard-deleting content written after enumeration.
        self.directory.mkdir(parents=True, exist_ok=True)
        self._record_activity()

    def _project_rel(self, project_dir: Path, name: str) -> str:
        return f"{self.directory.relative_to(project_dir).as_posix()}/{name}"

    def _record_activity(self) -> None:
        if self.project_dir is not None:
            record_project_activity(self.project_dir)

    def _visible_paths(self) -> list[Path]:
        """Visible memory files in the directory sorted by name: top-level, valid file name, real files that don't escape the directory.

        Each item goes through ``try_safe_join`` (realpath semantics) rather than just ``is_file()``: a symlink pointing
        outside the directory is true under ``is_file()`` but unreadable, and listing it would give the creator an entry that
        always 404s when opened. Subdirectories and non-``.md`` entries are kept out by the file name rules.
        """
        try:
            names = sorted(entry.name for entry in self.directory.iterdir())
        except OSError:
            return []
        resolved: list[Path] = []
        for name in names:
            if not is_valid_memory_filename(name):
                continue
            path = try_safe_join(self.directory, name, require_file=True)
            if path is not None:
                resolved.append(path)
        return resolved

    def _resolve(self, filename: str, *, ensure_directory: bool = False) -> Path:
        """Resolve an untrusted ``filename`` into an absolute path within the directory.

        File name rules are checked first, then ``safe_join``: the former is a product rule (top-level ``*.md``), the
        latter an out-of-bounds fallback; both map to the same ``memory_invalid_filename`` -- for the creator "this file
        name can't be used" is the same thing.
        """
        if not is_valid_memory_filename(filename):
            raise BadRequestError("memory_invalid_filename", filename=filename)
        if ensure_directory:
            self.directory.mkdir(parents=True, exist_ok=True)
        try:
            return safe_join(self.directory, filename)
        except PathTraversalError as exc:
            raise BadRequestError("memory_invalid_filename", filename=filename) from exc


def _index_stats(path: Path) -> dict[str, Any]:
    """Index line / byte counts and over-limit check, using the same rules as session assembly truncation.

    If it can't be read or isn't UTF-8 it counts as zero: assembly can't read such an index either, and reporting its
    on-disk size would make the file cabinet show an index the Agent can't actually get. Over-limit is only a hint; writes
    and reads are unaffected.
    """
    stats = memory_index_stats(_read_text_or_empty(path))
    return {
        "exists": True,
        "line_count": stats.line_count,
        "byte_size": stats.byte_size,
        "over_limit": stats.over_limit,
    }


def _stat_or_none(path: Path) -> os.stat_result | None:
    """Get the entry's stat; returns ``None`` if it vanished after enumeration or can't be read."""
    try:
        return path.stat()
    except OSError:
        return None


def _read_bytes_or_empty(path: Path) -> bytes:
    """Unreadable files are treated as empty: the list endpoint does not fail as a whole because of one file's I/O fault."""
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _read_text_or_empty(path: Path) -> str:
    """Read text as UTF-8; unreadable or undecodable files are treated as empty."""
    try:
        return _read_bytes_or_empty(path).decode("utf-8")
    except UnicodeDecodeError:
        return ""
