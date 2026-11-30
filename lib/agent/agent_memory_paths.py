"""Path derivation for the two-level Agent memory directories: single source of truth for project memory, and user id validation.

Zero-I/O pure functions -- paths are derived even if directories don't exist. Session assembly (redirecting native auto
memory), the user memory store service and the two-layer fence projection of ``AgentAccessPolicy`` all get paths from
here: if the directory the fence allows and the directory actually written were each built by string concatenation,
a typo in either would make the Agent write outside the fence and be silently rejected.

- Project memory: ``<project dir>/.arcreel/memory/``
- User memory: location given by the data root layout (``DataRootLayout.user_memory_dir``)

It lives in ``.arcreel/`` rather than ``.claude/``: the latter is the profile materialization tree, and both a manifest
mismatch and "restore built-in profile" delete the whole tree.
"""

from __future__ import annotations

from pathlib import Path

#: Name of ArcReel's internal state directory: the validator skips dot directories and archive export only copies visible items,
#: so memory naturally stays out of archives and is not reported as an unrecognized directory.
ARCREEL_DIRNAME = ".arcreel"

#: Memory directory name. Both levels use the same level name so "memory" is recognizable at a glance in both places.
MEMORY_DIRNAME = "memory"


def project_memory_dir(project_dir: Path) -> Path:
    """Project memory directory: ``<project dir>/.arcreel/memory/``."""
    return project_dir / ARCREEL_DIRNAME / MEMORY_DIRNAME


def is_valid_memory_user_id(user_id: str) -> bool:
    """Whether ``user_id`` can safely be used as a single path segment of the user memory directory.

    The criterion is the intersection of all platforms, not relaxed for the current platform: ``:`` is an ordinary
    character on POSIX, but on Windows joining ``<data root>/users`` with ``C:`` gives a drive-relative path (``Path``
    drops the whole left part), so the memory directory would land in that drive's current directory rather than under
    the data root. When OIDC identities (``issuer:subject`` form) are added in future they must be normalized into a
    single segment before being passed in.
    """
    if not user_id or user_id in {".", ".."}:
        return False
    return not any(char in user_id for char in ("/", "\\", ":", "\x00"))
