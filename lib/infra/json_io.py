"""Unified JSON read/write utilities, providing strict loading and atomic writes."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from lib.infra.project_write_journal import track_write


def load_json(path: Path) -> Any:
    """Load JSON strictly. Exceptions propagate; callers try/except as the business logic needs."""
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


@contextmanager
def domain_error_on_value_error(
    factory: Callable[[ValueError], BaseException],
    *,
    extra_passthrough: tuple[type[BaseException], ...] = (),
) -> Generator[None]:
    """Convert a ``ValueError`` raised by a business parsing call into the domain error the caller specifies.

    ``json.JSONDecodeError`` is a ``ValueError`` subclass and must be let through before the generic ``ValueError``
    branch -- it means the JSON file itself is corrupt (syntax error), semantically different from business-level invalid
    values (e.g. path traversal, invalid project name), and must not be mistaken for the latter and return a misleading
    4xx. Once let through, the caller's outer layer handles it. `extra_passthrough` adds other ``ValueError`` subclasses
    the caller needs exempted for the same reason (e.g. ``UnicodeDecodeError`` when reading a non-UTF-8 script file, or
    domain exceptions the caller handles in a dedicated branch).
    """
    try:
        yield
    except (json.JSONDecodeError, *extra_passthrough):
        raise
    except ValueError as exc:
        raise factory(exc) from exc


def load_json_or_none(path: Path) -> Any | None:
    """Lenient JSON load: return None when reading or parsing fails."""
    try:
        return load_json(path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def atomic_write_json(path: Path, data: Any) -> None:
    """Atomically write JSON via a same-dir tempfile + os.replace.

    The temp file is fsynced before replacing: otherwise on power loss the target may be swapped for an empty or partial
    file not yet on disk, and unreadable project files, scripts and version records would reject the whole project
    (``docs/adr/0098``).
    """
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=".project.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            json.dump(data, tmp, ensure_ascii=False, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
        track_write(path)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink()  # hard-delete: temp -- 原子写的临时文件


def atomic_write_bytes(path: Path, data: bytes, *, journal: bool = True) -> None:
    """Atomically restore file bytes via a same-dir tempfile + ``os.replace``.

    Multi-file compensating transactions need to restore already-replaced old files byte for byte when a later write
    fails; re-serializing JSON would change whitespace and key order and can't prove what's restored is the durable
    state before commit, so rollback uses byte snapshots.
    """
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=".rollback.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        if journal:
            track_write(path)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink()  # hard-delete: temp -- 原子写的临时文件
