"""
Project cover picker (computed at read time).

When listing projects in the project lobby, pick a relative resource path usable as the cover, in order of
preference:

    1. First frame of a generated video, `video_thumbnail`
       -- written in the script entry's `generated_assets.video_thumbnail`: storyboard mode stores it in
          `segments` (narration) / `scenes` (drama) / `shots` (ad) by content mode, reference-to-video in
          `video_units`; the entry array key comes from the skeleton registry `SKELETONS`. All are extracted
          and saved by `lib/infra/thumbnail.extract_video_thumbnail` after generation completes.
       The asset that best represents "the project's current output progress", highest priority.

    2. Generated storyboard image `storyboard_image`
       -- second-best choice when storyboard mode has no finished video yet but has storyboard images;
          for reference-to-video this field is always None and is skipped naturally.

    3. Scene reference image `scene_sheet`
       -- the core fallback for reference-to-video: even if no video has been generated, a scene sheet
          can show the project's art style. scene > character because a sense of environment/space looks more like a
          "cover".

    4. Character reference image `character_sheet`
       -- the last fallback; only story-driven projects might lack a scene and keep a character.

    5. None -- the frontend renders the placeholder FolderOpen icon.

Follows the same "compute at read time, store no redundancy" convention as the project summary projection: no
`cover_thumbnail` field is written into project.json; each list_projects re-resolves from the current on-disk truth.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from lib.infra.path_safety import try_safe_join
from lib.script.script_models import get_generated_assets
from lib.script.script_skeleton import SKELETONS

if TYPE_CHECKING:
    from lib.project.project_manager import ProjectManager

logger = logging.getLogger(__name__)


def resolve_project_cover(
    manager: ProjectManager,
    project_name: str,
    project: dict,
    *,
    preloaded_scripts: dict[str, dict] | None = None,
) -> str | None:
    """Pick the first usable cover path in order of preference and return a `/api/v1/files/...` URL (with ``?v=`` when
    the file exists); None if there is none.

    ``preloaded_scripts`` lets the caller (e.g. list_projects) load scripts once and feed them to the project
    summary projection as well, avoiding duplicate JSON I/O on two paths. The key is the raw
    ``episode['script_file']`` value, the value is the script JSON dict; missing episodes (key not in the map) fall
    back to ``manager.load_script``.
    """

    def _url(rel: str) -> str:
        # Always go through the files static route rather than building disk paths directly; the relative path is
        # passed through to FileResponse as-is.
        # When the file exists, append ?v=<mtime_ns> as the version key (same rule as the asset fingerprint), so the
        # URL changes when the cover is regenerated and the lobby can cache long-term; when the file is missing or the
        # path is invalid no version key is appended, and the files route returns 404 as is.
        url = f"/api/v1/files/{project_name}/{rel.lstrip('/')}"
        try:
            project_dir = manager.get_project_path(project_name)
        except (OSError, ValueError):
            return url
        resolved = try_safe_join(project_dir, rel, require_file=True)
        if resolved is None:
            return url
        try:
            mtime_ns = resolved.stat().st_mtime_ns
        except OSError:
            return url
        return f"{url}?v={mtime_ns}"

    # First pass: iterate over all episodes' scripts, scanning video_thumbnail across all of them first, then
    # storyboard_image across all of them. The two are separate passes rather than checked side by side on the same
    # item, so that "any episode has a video first frame" always beats "only storyboard images" instead of being
    # locked by episode order.
    scripts: list[dict] = []
    for ep in project.get("episodes") or []:
        script_file = ep.get("script_file")
        if not script_file:
            continue
        if preloaded_scripts is not None and script_file in preloaded_scripts:
            scripts.append(preloaded_scripts[script_file])
            continue
        try:
            scripts.append(manager.load_script(project_name, script_file))
        except (OSError, ValueError) as e:
            # A missing / corrupted / out-of-bounds script file does not block the project list; only log at debug and
            # try other episodes.
            # OSError covers I/O failures such as FileNotFoundError; ValueError covers JSONDecodeError and the invalid
            # path check of ProjectManager._safe_subpath. Kept consistent with the outer preload except in
            # list_projects.
            logger.debug("Failed to load script project=%s script=%s err=%s", project_name, script_file, e)
            continue

    def _iter_items(script: dict) -> list[dict]:
        # Merge entries from all skeletons registered in SKELETONS (segments / scenes / shots / video_units) rather
        # than picking just one via evidence parsing: when several keys coexist or one is an empty shell, no structure
        # may hide the real assets of another.
        # Non-list arrays and non-dict entries are skipped as missing; asset paths only accept non-empty strings, and
        # empty-shell items and dirty values are ignored together.
        items: list[dict] = []
        for kind in SKELETONS:
            raw = script.get(kind)
            if isinstance(raw, list):
                items.extend(item for item in raw if isinstance(item, dict))
        return items

    for script in scripts:
        for item in _iter_items(script):
            thumb = get_generated_assets(item).get("video_thumbnail")
            if isinstance(thumb, str) and thumb:
                return _url(thumb)

    for script in scripts:
        for item in _iter_items(script):
            sb = get_generated_assets(item).get("storyboard_image")
            if isinstance(sb, str) and sb:
                return _url(sb)

    for data in (project.get("scenes") or {}).values():
        sheet = (data or {}).get("scene_sheet")
        if sheet:
            return _url(sheet)

    for data in (project.get("characters") or {}).values():
        sheet = (data or {}).get("character_sheet")
        if sheet:
            return _url(sheet)

    return None
