"""Tests OpenAIImageBackend's "ratio first, clarity second" size semantics:

- image_size=None -> still sends an exact-ratio size with the default 720P short edge (no longer omits size and lets upstream decide the ratio)
- image_size=tier -> short edge from the tier, ratio from aspect_ratio, plus quality
- image_size=custom WxH -> its own ratio is dropped (min taken as the short edge); the ratio is still set by aspect_ratio
- I2I (images.edit) sends size symmetrically with T2I
"""

from typing import ClassVar
from unittest.mock import MagicMock

import pytest

from lib.backends.image_backends.base import ImageCapability, ImageGenerationRequest, ReferenceImage
from lib.backends.image_backends.openai import OpenAIImageBackend
from tests.factories import image_bytes


def _make_backend():
    backend = OpenAIImageBackend.__new__(OpenAIImageBackend)
    backend._client = MagicMock()
    backend._model = "gpt-image-2"
    # Full capabilities (default mode="both"), so generate()'s capability gating lets T2I and I2I through.
    backend._capabilities = {ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE}
    return backend


def _stub_generate(backend) -> dict:
    captured: dict = {}

    async def fake_generate(**kwargs):
        captured.update(kwargs)

        class FakeResp:
            data: ClassVar[list[object]] = [type("D", (), {"b64_json": "aGk="})()]

        return FakeResp()

    backend._client.images.generate = fake_generate
    return captured


def _stub_edit(backend) -> dict:
    captured: dict = {}

    async def fake_edit(**kwargs):
        captured.update(kwargs)

        class FakeResp:
            data: ClassVar[list[object]] = [type("D", (), {"b64_json": "aGk="})()]

        return FakeResp()

    backend._client.images.edit = fake_edit
    return captured


@pytest.mark.asyncio
async def test_image_size_none_still_sends_ratio_correct_size(tmp_path):
    """With image_size=None, send an exact-ratio size with the 720P fallback (fix: the old behavior omitted size and lost the ratio)."""
    backend = _make_backend()
    captured = _stub_generate(backend)

    req = ImageGenerationRequest(
        prompt="hi",
        output_path=tmp_path / "o.png",
        aspect_ratio="9:16",
        image_size=None,
    )
    await backend.generate(req)

    assert captured["size"] == "720x1280"
    assert "quality" not in captured


@pytest.mark.asyncio
async def test_image_size_tier_maps_to_short_edge(tmp_path):
    backend = _make_backend()
    captured = _stub_generate(backend)

    req = ImageGenerationRequest(
        prompt="hi",
        output_path=tmp_path / "o.png",
        aspect_ratio="9:16",
        image_size="1K",
    )
    await backend.generate(req)

    assert captured["size"] == "1008x1792"
    assert captured["quality"] == "medium"


@pytest.mark.asyncio
async def test_custom_wh_strips_embedded_ratio(tmp_path):
    """A custom WxH only contributes min as the short edge; the ratio is still set by aspect_ratio (not skewed by 16:9's 1920x1080)."""
    backend = _make_backend()
    captured = _stub_generate(backend)

    req = ImageGenerationRequest(
        prompt="hi",
        output_path=tmp_path / "o.png",
        aspect_ratio="9:16",
        image_size="1920x1080",
    )
    await backend.generate(req)

    w, h = (int(x) for x in captured["size"].split("x"))
    assert w * 16 == h * 9
    assert w < h
    assert "quality" not in captured


@pytest.mark.asyncio
async def test_noncanonical_tier_casing_still_maps_quality(tmp_path):
    """With an irregular tier word (case/whitespace, e.g. '2k') both size and quality should parse; size must not succeed while quality is lost."""
    backend = _make_backend()
    captured = _stub_generate(backend)

    req = ImageGenerationRequest(
        prompt="hi",
        output_path=tmp_path / "o.png",
        aspect_ratio="9:16",
        image_size="2k ",
    )
    await backend.generate(req)

    assert captured["size"] == "1440x2560"
    assert captured["quality"] == "high"


@pytest.mark.asyncio
async def test_2k_tier(tmp_path):
    backend = _make_backend()
    captured = _stub_generate(backend)

    req = ImageGenerationRequest(
        prompt="hi",
        output_path=tmp_path / "o.png",
        aspect_ratio="9:16",
        image_size="2K",
    )
    await backend.generate(req)

    assert captured["size"] == "1440x2560"
    assert captured["quality"] == "high"


@pytest.mark.asyncio
async def test_i2i_edit_sends_size_symmetric_with_t2i(tmp_path):
    """The I2I path (images.edit) also sends size -- fixes the I2I ratio loss the user observed."""
    backend = _make_backend()
    captured = _stub_edit(backend)

    ref = tmp_path / "ref.png"
    ref.write_bytes(image_bytes())

    req = ImageGenerationRequest(
        prompt="edit",
        output_path=tmp_path / "o.png",
        aspect_ratio="9:16",
        image_size="1K",
        reference_images=[ReferenceImage(path=str(ref))],
    )
    await backend.generate(req)

    assert captured["size"] == "1008x1792"
    assert captured["quality"] == "medium"
