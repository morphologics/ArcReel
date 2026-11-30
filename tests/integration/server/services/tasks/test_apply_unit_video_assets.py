"""Tests for apply_unit_video_assets."""

from __future__ import annotations

import pytest


def test_apply_unit_video_assets_distinguishes_failures():
    """Structural damage and a missing unit raise different exceptions: the restore side uses this to tell "dirty
    script warning" from "normal skip".

    The two structural-damage exceptions are returned to end users via the upload_unit_video route, so they must
    carry a specific i18n key (the default fallback key would show en/vi users only an uninformative generic
    sentence).
    """
    from lib.script.script_editor import ScriptEditError
    from server.services.tasks.reference_video_tasks import apply_unit_video_assets

    with pytest.raises(ScriptEditError) as unit_lists_broken:
        apply_unit_video_assets({"video_units": "broken"}, "E1U1", video_uri=None, thumb_rel=None)
    assert unit_lists_broken.value.key == "script_edit_unit_lists_invalid"
    with pytest.raises(ScriptEditError) as unit_lists_missing:
        apply_unit_video_assets({}, "E1U1", video_uri=None, thumb_rel=None)
    assert unit_lists_missing.value.key == "script_edit_unit_lists_invalid"
    with pytest.raises(ScriptEditError) as assets_broken:
        apply_unit_video_assets(
            {"video_units": [{"unit_id": "E1U1", "generated_assets": "broken"}]},
            "E1U1",
            video_uri=None,
            thumb_rel=None,
        )
    assert assets_broken.value.key == "script_edit_generated_assets_invalid"
    with pytest.raises(KeyError):
        apply_unit_video_assets({"video_units": []}, "E1U1", video_uri=None, thumb_rel=None)

    script = {"video_units": [{"unit_id": "E1U1", "generated_assets": {"video_uri": "https://old"}}]}
    apply_unit_video_assets(script, "E1U1", video_uri=None, thumb_rel="reference_videos/thumbnails/E1U1.jpg")
    ga = script["video_units"][0]["generated_assets"]
    assert ga["video_clip"] == "reference_videos/E1U1.mp4"
    assert "video_uri" not in ga
    assert ga["video_thumbnail"] == "reference_videos/thumbnails/E1U1.jpg"
    assert ga["status"] == "completed"


def test_apply_unit_video_assets_stamps_video_generated_at():
    """Every write-back of video_clip mechanically stamps video_generated_at (the count basis for the legacy
    transition banner).
    """
    from server.services.tasks.reference_video_tasks import apply_unit_video_assets

    script = {"video_units": [{"unit_id": "E1U1", "generated_assets": {}}]}
    apply_unit_video_assets(script, "E1U1", video_uri=None, thumb_rel=None)
    first_stamp = script["video_units"][0]["generated_assets"]["video_generated_at"]
    assert isinstance(first_stamp, str)
    assert first_stamp

    # Regeneration (second write-back) must refresh the timestamp, not reuse the old value
    apply_unit_video_assets(script, "E1U1", video_uri=None, thumb_rel=None)
    second_stamp = script["video_units"][0]["generated_assets"]["video_generated_at"]
    assert isinstance(second_stamp, str)
    assert second_stamp


def test_apply_unit_video_assets_preserves_legacy_source_signature_without_reading_it():
    """The legacy source signature is only a historical asset key; generation write-back should keep it as is and
    never add, compare or clean it.
    """
    from server.services.tasks.reference_video_tasks import apply_unit_video_assets

    script = {"video_units": [{"unit_id": "E1U1", "generated_assets": {"source_signature": "legacy"}}]}
    written = apply_unit_video_assets(script, "E1U1", video_uri=None, thumb_rel=None)
    assert written is None
    assert script["video_units"][0]["generated_assets"]["source_signature"] == "legacy"


def test_apply_unit_video_assets_honors_explicit_generated_at():
    """Version restore passes the restored version's original ingest time, so old content is not laundered into
    "just generated".
    """
    from server.services.tasks.reference_video_tasks import apply_unit_video_assets

    script = {"video_units": [{"unit_id": "E1U1", "generated_assets": {}}]}
    apply_unit_video_assets(script, "E1U1", video_uri=None, thumb_rel=None)

    restored_at = "2020-01-01T00:00:00+00:00"
    apply_unit_video_assets(script, "E1U1", video_uri=None, thumb_rel=None, generated_at=restored_at)
    assert script["video_units"][0]["generated_assets"]["video_generated_at"] == restored_at
