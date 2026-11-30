"""Asset file fingerprinting -- mtime-based support for content-addressed caching"""

from pathlib import Path
from stat import S_ISREG

# Media subdirectories to scan: aligned with the public media endpoint (``server.routers.files.PUBLIC_MEDIA_DIRS``),
# except ``renders/`` -- final cuts are addressed by version key and don't take part in cache-bust.
_MEDIA_SUBDIRS = (
    "storyboards",
    "end_frames",
    "videos",
    "thumbnails",
    "characters",
    "scenes",
    "props",
    "products",
    "grids",
    "auditions",   # YouReel G27
    "reference_videos",
    "audio",
    "bgm",
)

_ROOT_MEDIA_SUFFIXES = frozenset((".png", ".jpg", ".jpeg", ".webp", ".mp4"))

#: Directory name of version snapshot buckets. Snapshots live in ``versions/{subdir}/`` under the project root (see
#: ``lib.project.resource_paths.version_snapshot_dir``), so they are not in ``_MEDIA_SUBDIRS`` anyway; this skip
#: handles same-named directories inside media subdirectories. Snapshots are addressed by version number and don't
#: take part in cache-bust; scanning them is wasted work.
_VERSIONS_DIR = "versions"


def _scan_media_tree(prefix: str, dir_path: Path, fingerprints: dict[str, int]) -> None:
    """Recursively scan all files under a media subdirectory, skipping ``versions/`` at any depth and directory symlinks.

    No depth limit: derivative character sheets live three levels down, e.g.
    project's own media, and when pointing to an ancestor it would recurse until the OS symlink resolution limit;
    same basis as ``os.walk(followlinks=False)`` in ``lib.agent.profile_manifest``.
    """
    for entry in dir_path.iterdir():
        if entry.is_file():
            fingerprints[f"{prefix}/{entry.name}"] = entry.stat().st_mtime_ns
        elif entry.is_dir() and not entry.is_symlink() and entry.name != _VERSIONS_DIR:
            _scan_media_tree(f"{prefix}/{entry.name}", entry, fingerprints)


def compute_asset_fingerprints(project_path: Path, paths: set[str] | None = None) -> dict[str, int]:
    """
    Scan all media files under the project directory and return a {relative path: mtime_ns_int} mapping.

    mtime_ns is a nanosecond integer, used as the URL cache-bust parameter, more precise than seconds.
    For about 50 files this takes <1ms (reads file-system metadata only).
    """
    fingerprints: dict[str, int] = {}

    if paths is not None:
        root = project_path.resolve()
        for name in paths:
            relative = Path(name)
            if (
                not relative.parts
                or relative.parts[0] not in _MEDIA_SUBDIRS
                or ".." in relative.parts
                or _VERSIONS_DIR in relative.parts
            ):
                continue
            file = root / relative
            try:
                if file.parent.resolve(strict=True) != file.parent or not file.resolve(strict=True).is_relative_to(
                    root
                ):
                    continue
                metadata = file.stat()
            except (OSError, RuntimeError, ValueError):
                continue
            if S_ISREG(metadata.st_mode):
                fingerprints[name] = metadata.st_mtime_ns
        return fingerprints

    for subdir in _MEDIA_SUBDIRS:
        dir_path = project_path / subdir
        # Symlinks are skipped at this level the same way as at every level inside the tree: `is_dir()` follows symlinks,
        # so if a media subdirectory itself were a symlink, the link target's files would become this project's
        # fingerprint keys and the whole external tree would be walked.
        if dir_path.is_dir() and not dir_path.is_symlink():
            _scan_media_tree(subdir, dir_path, fingerprints)

    for f in project_path.iterdir():
        if f.is_file() and f.suffix.lower() in _ROOT_MEDIA_SUFFIXES:
            fingerprints[f.name] = f.stat().st_mtime_ns

    return fingerprints
