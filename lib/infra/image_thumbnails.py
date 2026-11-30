"""On-demand image thumbnails for the public media endpoint (``?w=``).

Contract:
- only applies to raster images (.png / .jpg / .jpeg / .webp); width options see :data:`THUMBNAIL_WIDTHS`, other
  positive integers snap up to the nearest option (capped at 1280), invalid values count as not given.
- when the original image (after EXIF orientation correction) is no wider than the target width, nothing is
  generated and the caller returns the original bytes directly.
- the output is WebP, scaled proportionally to the target width.

source path digest / width / source mtime_ns / source size). Any change in a source file attribute lands on a new file
name; when a new version is written for the same source path, old versions under that path are removed along the way,
so each source path keeps at most the current version per width option. Concurrent requests may hold the source's stat
from before it was replaced: the source version is rechecked before publishing and cleanup keeps the source's current
version, so old requests neither publish new content under an old version key nor delete the new version. After a
source file or project is deleted, its cache dir stays (deleting the whole cache root reclaims it, correctness is
unaffected).
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import stat
import tempfile
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from lib.infra.image_utils import MAX_UPLOAD_PIXELS

logger = logging.getLogger(__name__)

THUMBNAIL_WIDTHS: tuple[int, ...] = (160, 320, 640, 1280)
THUMBNAIL_SOURCE_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp"})

_WEBP_QUALITY = 80
_THUMBNAIL_SUFFIX = ".webp"
# EXIF Orientation 取 5–8 时图像需要转置，矫正后宽高互换
_EXIF_ORIENTATION = 0x0112
_TRANSPOSED_ORIENTATIONS = frozenset({5, 6, 7, 8})


def snap_thumbnail_width(raw: str | None) -> int | None:
    """Snap the raw ``?w=`` value to an option; missing, non-numeric or non-positive returns None (treated as not given)."""
    if not raw or not raw.isascii() or not raw.isdigit():
        return None
    try:
        requested = int(raw)
    except ValueError:
        return THUMBNAIL_WIDTHS[-1]
    if requested <= 0:
        return None
    return next((width for width in THUMBNAIL_WIDTHS if width >= requested), THUMBNAIL_WIDTHS[-1])


def is_thumbnail_source(path: Path) -> bool:
    """Whether this file can get a ``?w=`` thumbnail (by extension only)."""
    return path.suffix.lower() in THUMBNAIL_SOURCE_EXTENSIONS


def _source_dir(cache_dir: Path, source_key: str) -> Path:
    digest = hashlib.sha256(source_key.encode("utf-8")).hexdigest()[:32]
    return cache_dir / digest


def _version_prefix(source_stat: os.stat_result) -> str:
    return f"{source_stat.st_mtime_ns}-{source_stat.st_size}"


def thumbnail_cache_path(cache_dir: Path, source_key: str, source_stat: os.stat_result, width: int) -> Path:
    """Cache file location; ``source_key`` uniquely identifies the source within the cache namespace (e.g. project-relative path)."""
    return _source_dir(cache_dir, source_key) / f"w{width}-{_version_prefix(source_stat)}{_THUMBNAIL_SUFFIX}"


def ensure_image_thumbnail(
    source: Path,
    source_stat: os.stat_result,
    *,
    cache_dir: Path,
    source_key: str,
    width: int,
) -> tuple[Path, os.stat_result] | None:
    """Return the cache path and stat of the ``width``-wide thumbnail; return None when the original image should be returned directly.

    Synchronous and blocking (decode and encode); callers run it in a worker thread. Returns None when: the original is
    no wider than the target width, the pixel count exceeds ``MAX_UPLOAD_PIXELS``, the source can't be decoded, or the
    cache can't be written.

    Cache writes use a same-dir temp file + ``os.replace``: concurrent requests for the same cache key each write their
    own temp file, and the final file is always one complete encode. The cache file's mtime is aligned to the source
    mtime so the same regenerated cache key gets the same ETag. If the source is replaced during encoding, return None
    and the caller serves the original image.
    """
    target = thumbnail_cache_path(cache_dir, source_key, source_stat, width)
    cached_stat = _regular_file_stat(target)
    if cached_stat is not None:
        return target, cached_stat

    encoded = _encode_thumbnail(source, width)
    if encoded is None:
        return None
    version = _version_prefix(source_stat)
    if _current_version(source) != version:
        return None

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(target, encoded, mtime_ns=source_stat.st_mtime_ns)
    except OSError:
        # cache dir not writable etc.: thumbnails are only an optimization, fall back to the original instead of failing the request
        logger.warning("Failed to write the thumbnail cache; using the original image: %s", target, exc_info=True)
        return None
    _remove_stale_versions(target.parent, keep={version, _current_version(source)})

    cached_stat = _regular_file_stat(target)
    # deleted after writing by a concurrent old-version cleanup (the source changed in the meantime)
    if cached_stat is None:
        return None
    return target, cached_stat


def _current_version(source: Path) -> str | None:
    source_stat = _regular_file_stat(source)
    return None if source_stat is None else _version_prefix(source_stat)


def _regular_file_stat(path: Path) -> os.stat_result | None:
    try:
        result = path.stat()
    except OSError:
        return None
    return result if stat.S_ISREG(result.st_mode) else None


def _oriented_width(image: Image.Image) -> int:
    orientation = image.getexif().get(_EXIF_ORIENTATION)
    return image.height if orientation in _TRANSPOSED_ORIENTATIONS else image.width


def _encode_thumbnail(source: Path, width: int) -> bytes | None:
    """Decode the source image and encode it as ``width``-wide WebP; return None when scaling is not needed or not possible."""
    try:
        with Image.open(source) as image:
            if image.width * image.height > MAX_UPLOAD_PIXELS:
                return None
            oriented_width = _oriented_width(image)
            if oriented_width <= width:
                return None
            # JPEG can downsample by 1/2, 1/4, 1/8 during decode; draft guarantees the result is not smaller than the requested size
            scale = width / oriented_width
            image.draft("RGB", (max(1, round(image.width * scale)), max(1, round(image.height * scale))))
            oriented = ImageOps.exif_transpose(image)
            has_alpha = oriented.mode in ("RGBA", "LA", "PA") or "transparency" in oriented.info
            converted = oriented.convert("RGBA" if has_alpha else "RGB")
            height = max(1, round(converted.height * width / converted.width))
            thumbnail = converted.resize((width, height), Image.Resampling.LANCZOS, reducing_gap=3.0)
            buffer = BytesIO()
            thumbnail.save(buffer, format="WEBP", quality=_WEBP_QUALITY)
            return buffer.getvalue()
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError, ValueError):
        logger.warning("Failed to generate the thumbnail; using the original image: %s", source, exc_info=True)
        return None


def _atomic_write(target: Path, data: bytes, *, mtime_ns: int) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp-", suffix=_THUMBNAIL_SUFFIX)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.utime(tmp_path, ns=(mtime_ns, mtime_ns))
        try:
            os.replace(tmp_path, target)
        except PermissionError:
            # Windows: the target can't be replaced while another request reads it; the existing same-key file has identical content, keep it
            if not target.exists():
                raise
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink()  # hard-delete: temp -- 缩略图原子写的临时文件


def _remove_stale_versions(source_dir: Path, *, keep: set[str | None]) -> None:
    """Delete cache of versions other than ``keep`` (different mtime / size) under the same source path; a cleanup failure does not affect this request."""
    for entry in source_dir.glob(f"w*{_THUMBNAIL_SUFFIX}"):
        version = entry.stem.split("-", 1)[1] if "-" in entry.stem else ""
        if version not in keep:
            with contextlib.suppress(OSError):
                entry.unlink()  # hard-delete: derived -- 旧版本缩略图缓存
