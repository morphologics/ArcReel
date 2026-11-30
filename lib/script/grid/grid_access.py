"""Project-level admission check for grid write operations.

The four write entry points (regenerate / split / upload / version restore) share this single check: if any
entry point skips it, leftover grid records of a blocked project can be rewritten through that path. Loading
the project is left to each caller; this module only owns the policy "is this project allowed to rewrite grids
right now".
"""

from __future__ import annotations

from typing import Any

from lib.infra.api_errors import BadRequestError
from lib.project.project_manager import grid_storyboard_enabled


def ensure_grid_writable(project: dict[str, Any]) -> None:
    """Raise BadRequestError when the project is not allowed to rewrite grids.

    - Ad/short projects do not offer multi-grid storyboards; existing grid records stay read-only;
    - Projects without grid enabled (including the reference_video generation mode) likewise keep existing grid
      records read-only; regenerate, split, upload and restore are not allowed.
    """
    if project.get("content_mode") == "ad":
        raise BadRequestError("ad_grid_not_supported")
    if not grid_storyboard_enabled(project):
        raise BadRequestError("grid_storyboard_not_enabled")
