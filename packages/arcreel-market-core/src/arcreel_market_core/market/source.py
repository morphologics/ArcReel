"""Validates a market source by directory (all six rules).

Validation expands entry by entry based on the index; the directory convention shows up only in the single rule
"slug equals the name of the directory containing the definition". When the structure does not hold (rule 1 fails),
the per-file rules are not run.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from typing import Any, cast

from .entry import check_entry_definition
from .icon import inspect_icon
from .index import ENDPOINT_ENTRY_TYPE, InvalidIndexError, UnsupportedIndexSchemaError, parse_index
from .issues import INDEX_FILENAME, ROOT_PATH, MarketIssue, MarketIssueCode, join_path


def read_json_file(path: Path) -> Any:
    """Reads a UTF-8 JSON file; raises ``ValueError`` when it cannot be read or parsed (including nesting that is too deep), and the message is the reason."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(str(exc)) from exc
    except RecursionError as exc:
        raise ValueError("JSON nesting is too deep") from exc


def read_index_document(root: Path) -> Any:
    """Reads the index under ``root``. The index is a generated artifact and should be a regular file: symlinks are not followed, otherwise any file the link points to would be read."""
    path = root / INDEX_FILENAME
    if path.is_symlink():
        raise ValueError(f"{INDEX_FILENAME} is a symbolic link")
    return read_json_file(path)


def check_source(root: Path) -> list[MarketIssue]:
    """Validates the market source under ``root`` and returns all diagnostics; an empty list means compliant."""
    try:
        document = read_index_document(root)
    except ValueError as exc:
        return [MarketIssue(INDEX_FILENAME, ROOT_PATH, MarketIssueCode.INDEX_UNREADABLE, {"detail": str(exc)})]
    return check_source_document(root, document)


def check_source_document(root: Path, document: object) -> list[MarketIssue]:
    """Validates an already-read index and the files it references, so that ``check`` and the generator share the round-trip gate."""
    try:
        index = parse_index(document)
    except UnsupportedIndexSchemaError as exc:
        return [
            MarketIssue(
                INDEX_FILENAME,
                "schema_version",
                MarketIssueCode.UNSUPPORTED_SCHEMA_VERSION,
                {"version": exc.version, "supported": exc.supported},
            )
        ]
    except InvalidIndexError as exc:
        return list(exc.issues)

    document = cast(dict[str, Any], document)
    root_resolved = root.resolve()
    positions = [i for i, raw in enumerate(document["entries"]) if raw["type"] == ENDPOINT_ENTRY_TYPE]
    issues: list[MarketIssue] = []
    seen_slugs: set[str] = set()
    for position, entry in zip(positions, index.entries, strict=True):
        entry_path = f"entries[{position}]"
        slug_path = join_path(entry_path, "slug")
        if entry.slug in seen_slugs:
            issues.append(_index_issue(slug_path, MarketIssueCode.SLUG_DUPLICATE, slug=entry.slug))
        seen_slugs.add(entry.slug)
        directory = PurePosixPath(entry.path).parent.name
        if directory != entry.slug:
            issues.append(
                _index_issue(slug_path, MarketIssueCode.SLUG_DIRECTORY_MISMATCH, slug=entry.slug, directory=directory)
            )

        if entry.icon is not None:
            icon_file = _referenced_file(root, root_resolved, entry.icon, join_path(entry_path, "icon"), issues)
            if icon_file is not None:
                issues.extend(inspect_icon(entry.icon, icon_file.read_bytes()))

        definition_file = _referenced_file(root, root_resolved, entry.path, join_path(entry_path, "path"), issues)
        if definition_file is None:
            continue
        try:
            definition = read_json_file(definition_file)
        except ValueError as exc:
            issues.append(
                MarketIssue(entry.path, ROOT_PATH, MarketIssueCode.DEFINITION_UNREADABLE, {"detail": str(exc)})
            )
            continue
        issues.extend(check_entry_definition(entry, definition, definition_file=entry.path, entry_path=entry_path))
    return issues


def _find_symlink(root: Path, relative: str) -> str | None:
    """The first path segment along ``relative`` (including itself) that is a symlink, returned as a POSIX path relative to ``root``; None if there is none.

    The client fetches files through GitHub raw, and raw returns the link target path text for a symlink instead of the
    target content, so every file referenced in a market source and the directories containing them must be real
    entities.
    """
    current = root
    for part in PurePosixPath(relative).parts:
        current = current / part
        if current.is_symlink():
            return current.relative_to(root).as_posix()
    return None


def _referenced_file(
    root: Path, root_resolved: Path, relative: str, location: str, issues: list[MarketIssue]
) -> Path | None:
    """Resolves a file in the repo referenced by the index; if a symlink is on the way, it escapes the market source, does not exist, or cannot be parsed, records a diagnostic and returns None."""
    if (link := _find_symlink(root, relative)) is not None:
        issues.append(_index_issue(location, MarketIssueCode.SYMLINK_NOT_ALLOWED, value=link))
        return None
    try:
        resolved = (root / relative).resolve()
    except (OSError, RuntimeError):
        issues.append(_index_issue(location, MarketIssueCode.FILE_MISSING, value=relative))
        return None
    if not resolved.is_relative_to(root_resolved):
        issues.append(_index_issue(location, MarketIssueCode.PATH_NOT_RELATIVE, value=relative))
        return None
    if not resolved.is_file():
        issues.append(_index_issue(location, MarketIssueCode.FILE_MISSING, value=relative))
        return None
    return resolved


def _index_issue(path: str, code: MarketIssueCode, **params: str) -> MarketIssue:
    return MarketIssue(INDEX_FILENAME, path, code, params)
