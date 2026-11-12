"""A fixed-size model's ``sizes`` override never shows up as an editable dimension (and doesn't break the view)."""

from __future__ import annotations

from lib.custom_provider.capability_view import _ordered, overridable_keys


def test_sizes_is_overridable_but_not_offered_for_editing():
    keys = set(overridable_keys("image"))
    assert "sizes" in keys
    assert "sizes" not in _ordered(keys)
    assert {"text_to_image", "image_to_image"} <= set(_ordered(keys))
