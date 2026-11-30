"""image_utils unit tests."""

from __future__ import annotations

from io import BytesIO

import pytest
from PIL import Image

from lib.infra import image_utils
from lib.infra.image_utils import compress_image_bytes, normalize_storyboard_upload, normalize_uploaded_image


class TestCompressImageBytes:
    """compress_image_bytes tests."""

    def _make_png(self, width: int, height: int) -> bytes:
        """Generate PNG bytes of the given size."""
        img = Image.new("RGB", (width, height), color="red")
        buf = BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    def test_small_image_unchanged_dimensions(self):
        """Small images (long side < 2048) are not resized but still converted to JPEG."""
        raw = self._make_png(800, 600)
        result = compress_image_bytes(raw)
        img = Image.open(BytesIO(result))
        assert img.format == "JPEG"
        assert img.size == (800, 600)

    def test_large_image_resized(self):
        """Large images (long side > 2048) are resized to a long side of 2048."""
        raw = self._make_png(4096, 3072)
        result = compress_image_bytes(raw)
        img = Image.open(BytesIO(result))
        assert img.format == "JPEG"
        assert max(img.size) == 2048
        assert img.size == (2048, 1536)

    def test_portrait_large_image(self):
        """Large portrait images are also resized correctly."""
        raw = self._make_png(2000, 4000)
        result = compress_image_bytes(raw)
        img = Image.open(BytesIO(result))
        assert max(img.size) == 2048
        assert img.size == (1024, 2048)

    def test_rgba_converted_to_rgb(self):
        """RGBA images are converted to RGB (JPEG does not support alpha)."""
        img = Image.new("RGBA", (100, 100), color=(255, 0, 0, 128))
        buf = BytesIO()
        img.save(buf, format="PNG")
        result = compress_image_bytes(buf.getvalue())
        out = Image.open(BytesIO(result))
        assert out.mode == "RGB"

    def test_jpeg_input(self):
        """JPEG input is also handled normally."""
        img = Image.new("RGB", (500, 500), color="blue")
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=95)
        result = compress_image_bytes(buf.getvalue())
        out = Image.open(BytesIO(result))
        assert out.format == "JPEG"

    def test_webp_input(self):
        """WebP input is also handled normally."""
        img = Image.new("RGB", (500, 500), color="green")
        buf = BytesIO()
        img.save(buf, format="WEBP")
        result = compress_image_bytes(buf.getvalue())
        out = Image.open(BytesIO(result))
        assert out.format == "JPEG"

    def test_invalid_input_raises(self):
        """Non-image bytes raise ValueError."""
        with pytest.raises(ValueError, match="Invalid image"):
            compress_image_bytes(b"not an image")

    def test_output_smaller_than_input(self):
        """Size should drop significantly after compression."""
        raw = self._make_png(3000, 2000)
        result = compress_image_bytes(raw)
        assert len(result) < len(raw)

    def _make_noise_png(self, width: int, height: int) -> bytes:
        img = Image.effect_noise((width, height), 80).convert("RGB")
        buf = BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    def test_default_subsampling_unchanged(self):
        """The default (sentinel -1) passes no subsampling to PIL, matching historical behaviour."""
        raw = self._make_png(800, 600)
        assert compress_image_bytes(raw) == compress_image_bytes(raw, subsampling=-1)

    def test_subsampling_0_valid_and_takes_effect(self):
        """subsampling=0 (4:4:4) is valid and decodable; on a noise image the size is not smaller than the default 4:2:0 (proves the parameter takes effect)."""
        raw = self._make_noise_png(1024, 1024)
        out_444 = compress_image_bytes(raw, subsampling=0)
        img = Image.open(BytesIO(out_444))
        assert img.format == "JPEG"
        out_default = compress_image_bytes(raw)
        assert len(out_444) >= len(out_default)

    def test_normalize_uploaded_image_still_default(self):
        """normalize_uploaded_image passes no subsampling and keeps the default (regression)."""
        # Noise PNG, size > 2MB threshold, triggers the compression branch
        big = self._make_noise_png(3000, 2000)
        assert len(big) > 2 * 1024 * 1024
        processed, suffix = normalize_uploaded_image(big, ".png")
        assert suffix == ".jpg"
        # Byte-identical to the default compress_image_bytes (no subsampling drift introduced)
        assert processed == compress_image_bytes(big)

    def test_normalize_uploaded_image_small_passthrough(self):
        """Small images under the threshold pass through unchanged, keeping the original suffix."""
        small = self._make_png(100, 100)
        processed, suffix = normalize_uploaded_image(small, ".png")
        assert processed == small
        assert suffix == ".png"


class TestUploadPixelBudget:
    """Upper limit on the total decoded pixel count: the range that neither the byte limit nor PIL's own bomb check covers."""

    def _png(self, width: int, height: int) -> bytes:
        buf = BytesIO()
        Image.new("RGB", (width, height), color="red").save(buf, format="PNG")
        return buf.getvalue()

    def test_rejects_image_over_pixel_budget(self, monkeypatch):
        """Images over the limit are rejected, and not conflated with "cannot be parsed".

        The limit is lowered with monkeypatch: an image that really hits the limit needs hundreds of millions of pixels, which is too costly to build,
        and the check reads the size declared in the file header, independent of the actual threshold.
        """
        monkeypatch.setattr(image_utils, "MAX_UPLOAD_PIXELS", 100 * 100 - 1)
        with pytest.raises(image_utils.ImagePixelLimitError):
            normalize_storyboard_upload(self._png(100, 100), max_long_edge=None)

    def test_accepts_image_at_budget(self, monkeypatch):
        """An image exactly at the limit is let through (the boundary does not block one step early)."""
        monkeypatch.setattr(image_utils, "MAX_UPLOAD_PIXELS", 100 * 100)
        assert normalize_storyboard_upload(self._png(100, 100), max_long_edge=None)

    def test_pixel_limit_is_a_value_error(self):
        """Inherits ValueError: callers that do not handle this type separately still treat it as an invalid image."""
        assert issubclass(image_utils.ImagePixelLimitError, ValueError)

    def test_grid_sized_composite_passes_default_budget(self):
        """A 4K square grid composite is within the default limit and is not blocked by mistake."""
        assert image_utils.MAX_UPLOAD_PIXELS > 4096 * 4096
