"""
Image utility helpers.

Used by WebUI upload endpoints to validate, compress, and normalize uploaded images.
"""

from __future__ import annotations

from io import BytesIO

from PIL import Image, ImageOps

_COMPRESS_THRESHOLD = 2 * 1024 * 1024  # 2 MB
_MAX_LONG_EDGE = 2048
# Limit on the decoded pixel count (8192×8192). The byte limit can't stop this layer: a low-entropy PNG can pack
# hundreds of millions of pixels into under 30MB; PIL's own MAX_IMAGE_PIXELS only raises DecompressionBombError above
# twice its value, and between one and two times (about 89 to 178 million pixels) it only warns and lets it through,
# while a single RGBA buffer is hundreds of MB. The top grid composite option is 4K square (about 17 million pixels);
# with several times headroom above that, larger images are explicitly rejected here.
MAX_UPLOAD_PIXELS = 8192 * 8192
_JPEG_QUALITY = 85
# sentinel: means "don't pass subsampling to PIL". PIL's subsampling=-1 means "keep source chroma" only for
# JPEG->JPEG, and is invalid when re-encoding decoded PNG/other sources, so this sentinel blocks it by default, keeping
# the default behavior unchanged.
_SUBSAMPLING_KEEP = -1

_EXIF_ORIENTATION = 0x0112


IMAGE_FORMAT_SUFFIXES: dict[str, tuple[str, ...]] = {
    "PNG": (".png",),
    "JPEG": (".jpg", ".jpeg"),
    "WEBP": (".webp",),
}
IMAGE_FILE_EXTENSIONS: tuple[str, ...] = tuple(suffix for group in IMAGE_FORMAT_SUFFIXES.values() for suffix in group)


class ImagePixelLimitError(ValueError):
    """The decoded pixel count of the image exceeds ``MAX_UPLOAD_PIXELS``.

    Subclasses ValueError: when callers don't handle it separately, it ends as a 400 like other invalid images.
    """


def _ensure_pixel_budget(size: tuple[int, int]) -> None:
    """Stop oversized images before decoding allocates the pixel buffer."""
    if size[0] * size[1] > MAX_UPLOAD_PIXELS:
        raise ImagePixelLimitError(f"image has {size[0]}x{size[1]} pixels, over the {MAX_UPLOAD_PIXELS} limit")


def _open_oriented(content: bytes, *, target_modes: tuple[str, ...], fallback_mode: str) -> Image.Image:
    """Decode + EXIF orientation correction + convert to the target color mode. Returns an image object decoupled from the source decoder."""
    with Image.open(BytesIO(content)) as src:
        img = ImageOps.exif_transpose(src)
        if img.mode not in target_modes:
            img = img.convert(fallback_mode)
        return img.copy() if img is src else img


def _fit_long_edge(img: Image.Image, max_long_edge: int) -> Image.Image:
    """Scale proportionally when the long edge exceeds the limit; at extreme aspect ratios the short edge is clamped to at least 1 pixel to avoid a resize(…, 0) error."""
    w, h = img.size
    long_edge = max(w, h)
    if long_edge <= max_long_edge:
        return img
    scale = max_long_edge / long_edge
    return img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)


def convert_image_bytes_to_png(content: bytes) -> bytes:
    """
    Convert arbitrary image bytes (jpg/png/webp/...) into PNG bytes.

    Raises:
        ValueError: if the input bytes are not a valid image.
    """
    try:
        with _open_oriented(content, target_modes=("RGB", "RGBA"), fallback_mode="RGBA") as img:
            out = BytesIO()
            img.save(out, format="PNG")
            return out.getvalue()
    except Exception as e:
        raise ValueError("Invalid image") from e


def normalize_storyboard_upload(content: bytes, *, max_long_edge: int | None = _MAX_LONG_EDGE) -> bytes:
    """
    Normalize an uploaded storyboard image to PNG bytes: fix orientation via exif, scale proportionally when the long edge
    exceeds the limit.

    The canonical storyboard image path is always .png (resource_paths / VersionManager / restore all work with this
    extension), so any input format is converted to PNG. A PNG that already complies (mode/orientation/size all OK) is
    returned as is, with no pointless decode and re-encode.

    ``max_long_edge=None`` means no scaling, only format/orientation normalization -- uploads where resolution is
    information, such as grid composites, use this, so a 4K grid composite isn't silently downsampled and distorted at
    grid split.

    Raises:
        ImagePixelLimitError: if the decoded pixel count exceeds MAX_UPLOAD_PIXELS.
        ValueError: if the input bytes are not a valid image.




    Raises:
        ImagePixelLimitError: if the decoded pixel count exceeds MAX_UPLOAD_PIXELS.
        ValueError: if the input bytes are not a valid image.
    """
    try:
        with Image.open(BytesIO(content)) as probe:
            _ensure_pixel_budget(probe.size)
            if (
                probe.format == "PNG"
                and probe.mode in ("RGB", "RGBA")
                and (max_long_edge is None or max(probe.size) <= max_long_edge)
                and probe.getexif().get(_EXIF_ORIENTATION, 1) == 1
            ):
                return content

        with _open_oriented(content, target_modes=("RGB", "RGBA"), fallback_mode="RGBA") as img:
            if max_long_edge is not None:
                img = _fit_long_edge(img, max_long_edge)
            out = BytesIO()
            img.save(out, format="PNG")
            return out.getvalue()
    except ImagePixelLimitError:
        # the image itself parses, it is just too large -- keep this type so the caller can give an actionable hint
        raise
    except Exception as e:
        raise ValueError("Invalid image") from e


def validate_image_bytes(content: bytes) -> None:
    """Validate that *content* is a decodable image.

    Raises:
        ValueError: if the input bytes are not a valid image.
    """
    try:
        with Image.open(BytesIO(content)) as img:
            img.verify()
    except Exception as e:
        raise ValueError("Invalid image") from e


def compress_image_bytes(
    content: bytes,
    *,
    max_long_edge: int = _MAX_LONG_EDGE,
    quality: int = _JPEG_QUALITY,
    subsampling: int = _SUBSAMPLING_KEEP,
) -> bytes:
    """
    Compress any image bytes to JPEG: scale proportionally so the long edge is at most max_long_edge; quality controls
    JPEG compression quality.

    subsampling controls JPEG chroma subsampling (0=4:4:4 visually lossless, 2=4:2:0 default); it defaults to
    _SUBSAMPLING_KEEP, in which case the parameter is not passed to PIL at all, keeping PIL's default (same as historical
    behavior).

    Raises:
        ValueError: if the input bytes are not a valid image.



    Raises:
        ValueError: if the input bytes are not a valid image.
    """
    try:
        with _open_oriented(content, target_modes=("RGB",), fallback_mode="RGB") as img:
            img = _fit_long_edge(img, max_long_edge)
            extra: dict[str, int] = {"subsampling": subsampling} if subsampling >= 0 else {}
            out = BytesIO()
            img.save(out, format="JPEG", quality=quality, optimize=True, **extra)
            return out.getvalue()
    except Exception as e:
        raise ValueError("Invalid image") from e


def normalize_uploaded_image(
    content: bytes,
    original_suffix: str,
    *,
    compress_threshold: int = _COMPRESS_THRESHOLD,
) -> tuple[bytes, str]:
    """Validate (and optionally compress) an uploaded image.

    If *content* exceeds *compress_threshold* bytes the image is compressed to
    JPEG and ``".jpg"`` is returned as the suffix.  Otherwise the original
    bytes are returned after validation, together with *original_suffix* (or
    ``".png"`` when empty).

    Returns:
        ``(processed_content, final_suffix)``

    Raises:
        ValueError: if the input bytes are not a valid image.
    """
    if len(content) > compress_threshold:
        return compress_image_bytes(content), ".jpg"
    validate_image_bytes(content)
    return content, original_suffix or ".png"
