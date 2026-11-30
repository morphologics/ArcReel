"""Rewrite absolute project-directory paths in message text into project-relative paths.

Messages facing external hosts should not leak the server's file-system layout; project-relative paths locate
files equally well for the embedded Agent, the web client and remote Agents. Only the project-directory prefix
itself is rewritten; the rest of the message body is kept as-is.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path, PurePath


def project_path_spellings(project_dir: PurePath) -> tuple[str, ...]:
    """The absolute-path spellings of the project directory that may appear in messages, longest first.

    Includes the literal spelling, the symlink-resolved spelling (macOS /tmp -> /private/tmp), the forward-slash
    spelling (Windows), and their escaped spellings in exception text: ``OSError`` quotes the file name via
    ``repr``, in which Windows backslashes appear doubled.
    """
    roots = [project_dir, project_dir.resolve()] if isinstance(project_dir, Path) else [project_dir]
    plain = {spelling for root in roots for spelling in (str(root), root.as_posix())}
    escaped = {quoted for spelling in plain for quoted in _repr_spellings(spelling)}
    return tuple(sorted(plain | escaped, key=len, reverse=True))


def _repr_spellings(spelling: str) -> tuple[str, str]:
    """The two spellings of ``spelling`` as a file-name prefix inside ``repr``.

    ``repr`` picks quotes for the whole string: without double quotes, single quotes stay as-is; when the string
    contains both kinds of quotes, it is wrapped in single quotes and single quotes are escaped. Appending one double
    quote and taking ``repr`` gives exactly the prefix in the latter spelling.
    """
    return repr(spelling)[1:-1], repr(f'{spelling}"')[1:-2]


def relativize_project_paths(text: str, spellings: Iterable[str]) -> str:
    """Rewrite absolute project-directory paths in a message into project-relative paths; the project directory itself
    becomes ``.``.

    Only full paths starting at the project directory are rewritten: if the preceding character is an ASCII path
    character (e.g. ``/mnt`` followed by ``/data/projects/demo``), it's a different path and is kept as-is; when
    Chinese body text directly abuts the path, it is rewritten as usual. One separator right after the prefix
    (forward slash, backslash, or a doubled backslash in escaped text) is removed too; the remaining relative path
    keeps its original spelling.
    """
    for root in spellings:
        text = re.sub(
            r"(?<![A-Za-z0-9_.\-/\\])" + re.escape(root) + r"(?:(\\\\|[\\/])|(?![\w.\-]))",
            lambda m: "" if m.group(1) else ".",
            text,
        )
    return text


__all__ = ["project_path_spellings", "relativize_project_paths"]
