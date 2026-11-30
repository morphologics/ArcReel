"""Path safety utilities: the single validation entry in the project for "a path must lie within some base dir".

The implementation deliberately uses ``os.path.realpath`` + ``startswith`` prefix comparison rather than
``Path.resolve()`` with ``relative_to()`` / ``is_relative_to()``: both defend equally (``realpath`` also expands
symlinks), but prefix comparison is the sanitizer pattern CodeQL ``py/path-injection`` recognizes, while the latter is
not recognized and keeps producing standing alerts.

Return values are always built from ``realpath`` output, not the raw path the caller passed, so tainted values don't
keep flowing out.
"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = [
    "PathTraversalError",
    "safe_exists",
    "safe_join",
    "safe_resolve",
    "try_safe_join",
]


class PathTraversalError(ValueError):
    """The resolved path escaped the base dir.

    Subclasses ``ValueError``, so existing ``except ValueError`` call sites catch it, while call sites that need to tell
    "out of bounds" from "other invalid input" can catch it precisely.
    """


def _realpath(value: str | os.PathLike[str]) -> str:
    return os.path.realpath(os.fspath(value))


def safe_join(
    base: str | os.PathLike[str],
    *parts: str | os.PathLike[str],
    allow_base: bool = False,
    must_exist: bool = False,
    require_file: bool = False,
) -> Path:
    """Join untrusted ``parts`` under ``base``, check it stays within bounds and return the normalized absolute path.

    An absolute path in ``parts`` drops the prefix per ``os.path.join`` semantics and must still pass the containment
    check, so "passing an absolute path" equals "checking whether that absolute path is inside base".

    Args:
        base: base dir; the result must lie within it.
        parts: path fragments to join, usually from user input or untrusted data on disk.
        allow_base: whether a result exactly equal to ``base`` itself passes. Default False.
        must_exist: when True the result must already exist (file or dir), otherwise raises ``FileNotFoundError``.
        require_file: when True the result must be an existing **file**, otherwise raises ``FileNotFoundError``.

    Raises:
        PathTraversalError: the resolved result is not within ``base``, or ``parts`` contains file-system-illegal
            characters that make ``os.path.realpath`` fail (e.g. an embedded NUL byte).
        FileNotFoundError: the ``must_exist`` / ``require_file`` check failed.
        TypeError: ``parts`` contains non-path types (e.g. dirty data in project.json).



    Args:

    Raises:
    """
    base_real = _realpath(base)
    # Pre-append the trailing separator: when base is exactly the file system root / a Windows drive root, base_real
    # already ends with a separator (e.g. "/", "C:\\"); appending again gives "//"/"C:\\\\", so no valid subpath would
    # match the prefix and all would be misjudged as out of bounds.
    base_prefix = base_real if base_real.endswith(os.sep) else base_real + os.sep
    # os.path.join accepts PathLike args itself (it calls os.fspath internally), no pre-conversion needed; an extra
    # generator expression would only insert unnecessary intermediate nodes into CodeQL's dataflow.
    #
    # parts come from untrusted input and may contain file-system-illegal characters (e.g. an embedded NUL byte): JSON can
    # express such values but they make os.path.realpath raise a native ValueError/OSError. Callers generally only catch
    # PathTraversalError, so convert here in one place, instead of patching each call site, where misses would degrade to 500.
    #
    try:
        candidate_real = os.path.realpath(os.path.join(base_real, *parts))
    except (OSError, ValueError) as exc:
        raise PathTraversalError(f"Path resolution failed: {parts!r}") from exc

    # Branch on candidate_real == base_real separately: when base is the file system root / a drive root,
    # base_prefix == base_real, and an equal candidate path would also pass the startswith branch below;
    # merging the allow_base check into that branch would let allow_base=False be bypassed for the root dir.
    if candidate_real == base_real:
        if not allow_base:
            raise PathTraversalError(f"Path out of bounds: {candidate_real!r} is not inside {base_real!r}")
    elif not candidate_real.startswith(base_prefix):
        raise PathTraversalError(f"Path out of bounds: {candidate_real!r} is not inside {base_real!r}")

    # is_file/exists check candidate_real directly (the string carrying the barrier) rather than wrapping it in
    # Path first: a Path() wrapper would also break the recognition above.
    #
    # CodeQL still flags the two sinks below as unvalidated; they were dismissed via the GitHub code scanning UI (false
    # positive, reasons in the dismiss comment of each alert, with PR link): the bounds check logic is isomorphic to code
    # CodeQL already judged safe before this repo's migration (the bounds check in server/app.py spa_deep_link), the
    # protection strength is unchanged, and tests/unit/lib/infra/test_path_safety.py locks it with dedicated path traversal
    # cases (including symlink escape); this function, as the repo's only bounds check implementation, necessarily operates
    # on the unsanitized candidate path internally, and the flag is attributed to a recognition gap in CodeQL's sink
    # attribution after the sanitizer's own branches merge.
    #
    if require_file and not os.path.isfile(candidate_real):
        raise FileNotFoundError(candidate_real)
    if must_exist and not os.path.exists(candidate_real):
        raise FileNotFoundError(candidate_real)
    return Path(candidate_real)


def try_safe_join(
    base: str | os.PathLike[str],
    *parts: str | os.PathLike[str],
    allow_base: bool = False,
    must_exist: bool = False,
    require_file: bool = False,
) -> Path | None:
    """Silent version of ``safe_join``: out of bounds / missing / dirty data all return None.

    For call sites that "skip if unavailable" rather than "reject the request" (validation summaries, candidate path
    traversal, etc.).
    """
    try:
        return safe_join(
            base,
            *parts,
            allow_base=allow_base,
            must_exist=must_exist,
            require_file=require_file,
        )
    except (OSError, ValueError, TypeError):
        # TypeError: fragments come from raw project.json fields; dirty data (dict/int) is treated as "missing"
        return None


def safe_resolve(base: Path, rel_path: str | None) -> Path | None:
    """Resolve a relative path within base and return the absolute path; return None when out of bounds / dirty data / not an existing file."""
    if not rel_path:
        return None
    return try_safe_join(base, rel_path, require_file=True)


def safe_exists(base: Path, rel_path: str) -> bool:
    """Whether rel_path is a valid relative path within base and the file exists (guards against path traversal)."""
    return safe_resolve(base, rel_path) is not None
