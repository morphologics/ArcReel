"""Resource path resolver -- the single source of truth for "resource type -> project-relative path".

Pure functions: no disk reads, no project state. Exclusively owns each resource type's subdirectory, file-name
template, extension, and the file-name prefixes of storyboards/end_frames/videos (``scene_``) and audio
(``segment_``).

The write side (MediaGenerator), version lookup (versions router), import repair (project_archive) and version
management (VersionManager) all take shapes from here, so copies don't drift apart. Out-of-bounds checks are not
done here; callers are responsible when building absolute paths.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ResourcePattern:
    """Path shape of a single resource type.

    ``id_segments`` is the number of path segments the resource id occupies: default 1 (the id is the file-name
    name as a first-level directory).
    """

    subdir: str
    extension: str
    # file-name prefix: "scene_" for storyboards/videos, "segment_" for audio, empty otherwise
    prefix: str = ""
    id_segments: int = 1


# Resource type name of end-frame snapshots. Exported separately into this pure-function module with no reverse
# dependencies, shared by server/services/project/end_frame.py (write side) and generation_tasks.py (read side), so
# neither imports the other's server.services package and creates a circular dependency; also serves as the single
# source of the corresponding `_PATTERNS` key, preventing two separately maintained literals from making the read
# and write sides' paths diverge.
END_FRAME_RESOURCE_TYPE = "end_frames"

#: Resource type name of derivative character sheets. A derivative shares the base look's identity and its resource
#: named ``derivatives``) and gets its own subdirectory level. Exported to this module with no reverse dependencies
#: for the same reason as END_FRAME_RESOURCE_TYPE, so the write side, version management and artifact planning
#: share one literal.
CHARACTER_DERIVATIVE_RESOURCE_TYPE = "character_derivatives"

#: Resource type name of audition pictures (YouReel G27): a caller's tries before one becomes an asset's sheet, each
#: its own file and version history, never a sheet. Exported here for the same reason as END_FRAME_RESOURCE_TYPE.
AUDITION_RESOURCE_TYPE = "auditions"

#: Resource type name of audition videos (YouReel Director, Part 3): one video try per call, ``auditions/{id}.mp4``,
#: next to the audition pictures (same directory, own extension and version history). Never a shot's video: the
#: caller uploads the chosen one through the shot upload route.
AUDITION_VIDEO_RESOURCE_TYPE = "audition_videos"

_PATTERNS: dict[str, ResourcePattern] = {
    "storyboards": ResourcePattern("storyboards", ".png", prefix="scene_"),
    # End-frame snapshots are named by shot id like storyboard images and shot videos, so they share the scene_ prefix.
    END_FRAME_RESOURCE_TYPE: ResourcePattern(END_FRAME_RESOURCE_TYPE, ".png", prefix="scene_"),
    "videos": ResourcePattern("videos", ".mp4", prefix="scene_"),
    "characters": ResourcePattern("characters", ".png"),
    "scenes": ResourcePattern("scenes", ".png"),
    "props": ResourcePattern("props", ".png"),
    "products": ResourcePattern("products", ".png"),
    "grids": ResourcePattern("grids", ".png"),
    AUDITION_RESOURCE_TYPE: ResourcePattern(AUDITION_RESOURCE_TYPE, ".png"),
    AUDITION_VIDEO_RESOURCE_TYPE: ResourcePattern(AUDITION_RESOURCE_TYPE, ".mp4"),   # files in auditions/
    "reference_videos": ResourcePattern("reference_videos", ".mp4"),
    "audio": ResourcePattern("audio", ".wav", prefix="segment_"),
    CHARACTER_DERIVATIVE_RESOURCE_TYPE: ResourcePattern("characters/derivatives", ".png", id_segments=2),
}

RESOURCE_TYPES: tuple[str, ...] = tuple(_PATTERNS)


def _pattern(resource_type: str) -> ResourcePattern:
    pattern = _PATTERNS.get(resource_type)
    if pattern is None:
        raise ValueError(f"Unsupported resource type: {resource_type}")
    return pattern


def resource_relative_path(resource_type: str, resource_id: str) -> str:
    """Return the resource's project-relative path (posix, forward slashes).

    storyboards/end_frames/videos look like ``storyboards/scene_{id}.png``, audio like ``audio/segment_{id}.wav``;
    others ``{subdir}/{id}{ext}``. Unknown types raise ``ValueError``.
    """
    pattern = _pattern(resource_type)
    filename = f"{pattern.prefix}{resource_id}"
    return f"{pattern.subdir}/{filename}{pattern.extension}"


def resource_extension(resource_type: str) -> str:
    """Return the resource type's file extension (with dot, e.g. ``.png``). Unknown types raise ``ValueError``."""
    return _pattern(resource_type).extension


def resource_id_segments(resource_type: str) -> int:
    """Return the number of path segments the resource type's resource id occupies. Unknown types raise ``ValueError``."""
    return _pattern(resource_type).id_segments


def version_snapshot_dir(resource_type: str) -> str:
    """Return the project-relative directory (posix) of the resource type's version snapshot bucket. Unknown types raise
    ``ValueError``.
    """
    return f"versions/{_pattern(resource_type).subdir}"


def version_snapshot_relative_path(resource_type: str, resource_id: str, *, version: int, timestamp: str) -> str:
    """Return the project-relative path (posix) of one version snapshot.

    Shaped like ``versions/{subdir}/{leading id segments}/{last id segment}_v{n}_{timestamp}{ext}``: the leading
    segments of a multi-segment id become directory levels as-is, matching the levels of the current image
    ``{subdir}/{id}{ext}`` one to one. Unknown types raise ``ValueError``.
    """
    pattern = _pattern(resource_type)
    parent, _, stem = resource_id.rpartition("/")
    parent_prefix = f"{parent}/" if parent else ""
    return f"versions/{pattern.subdir}/{parent_prefix}{stem}_v{version}_{timestamp}{pattern.extension}"


def resource_of_path(rel: str) -> tuple[str, str] | None:
    """Inverse of :func:`resource_relative_path`: the ``(resource type, resource ID)`` for a project-relative path;
    returns ``None`` if it is not a resource's current file.

    Types with deeper subdirectories match first: ``characters/derivatives/a/b.png`` is derivative ``a/b``, not
    character ``derivatives/a/b``.
    """
    for resource_type, pattern in sorted(_PATTERNS.items(), key=lambda item: -item[1].subdir.count("/")):
        head = f"{pattern.subdir}/{pattern.prefix}"
        if not (rel.startswith(head) and rel.endswith(pattern.extension)):
            continue
        resource_id = rel[len(head) : len(rel) - len(pattern.extension)]
        if (
            resource_id
            and resource_id.count("/") == pattern.id_segments - 1
            and resource_relative_path(resource_type, resource_id) == rel
        ):
            return resource_type, resource_id
    return None
