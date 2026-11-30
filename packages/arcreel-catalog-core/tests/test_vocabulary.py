"""Self-consistency of the closed sets: every selection dimension registers the media types it applies to."""

from arcreel_catalog_core import DIMENSION_MEDIA_TYPES, DIMENSIONS, MEDIA_TYPES


def test_every_dimension_has_applicable_media_types():
    assert set(DIMENSION_MEDIA_TYPES) == set(DIMENSIONS)
    assert all(media_types and media_types <= set(MEDIA_TYPES) for media_types in DIMENSION_MEDIA_TYPES.values())
