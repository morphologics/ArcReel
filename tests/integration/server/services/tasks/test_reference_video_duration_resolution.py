"""Default duration of a new reference-to-video unit: the tier is picked from the video request facts of the
bucket it lands in.
"""

from __future__ import annotations

import pytest

from lib.config.resolver import ConfigResolver
from lib.generation.video_request_facts import DEFAULT_PLANNED_DURATION_SECONDS, VideoRequestFactsFailure
from lib.script.reference_video.request_projection import configured_reference_request_facts
from server.services.tasks.reference_video_tasks import default_unit_duration
from tests.factories import make_video_request_facts

VEO = "gemini-vertex/veo-3.1-generate-001"


@pytest.mark.parametrize(("bucket", "expected"), [("i2v", 4), ("r2v", 8)])
async def test_new_unit_default_follows_the_bucket_it_lands_in(db_factory, bucket: str, expected: int):
    """Veo 3.1 without resolution set: units without reference images land in i2v and take the first tier of
    [4,6,8]; units with reference images have only 8 s left under the reference image constraint.
    """
    project = {"generation_mode": "reference_video", "video_provider_r2v": VEO, "video_provider_i2v": VEO}

    facts = await configured_reference_request_facts(project, ConfigResolver(db_factory))(bucket)

    assert default_unit_duration(facts, project) == expected


def test_default_unit_duration_takes_the_project_preference_only_when_it_is_a_narrowed_tier():
    facts = make_video_request_facts(supported_durations=(4, 6, 8), allowed_durations=(8,))

    assert default_unit_duration(facts, {"default_duration": 8}) == 8
    # A preference present only in the full set and narrowed out is not trusted: fall back to the shortest
    # narrowed tier.
    assert default_unit_duration(facts, {"default_duration": 4}) == 8


def test_default_unit_duration_takes_min_of_unordered_custom_tiers():
    """Tiers declared by a custom provider may not be in ascending order: take the minimum, not the first entry."""
    facts = make_video_request_facts(supported_durations=(8, 4), allowed_durations=(8, 4))

    assert default_unit_duration(facts, {}) == 4


@pytest.mark.parametrize(
    "facts",
    [
        pytest.param(VideoRequestFactsFailure("reference_capability_unavailable"), id="unresolvable"),
        pytest.param(
            make_video_request_facts(supported_durations=(), allowed_durations=(), duration_endpoint_fixed=True),
            id="endpoint-fixed",
        ),
    ],
)
def test_default_unit_duration_falls_back_when_no_tier_can_be_taken(facts):
    """When facts cannot be resolved or the duration is fixed by the endpoint, there is no way to check whether the
    preference can be requested, so fall back to the fallback value directly.
    """
    assert default_unit_duration(facts, {"default_duration": 12}) == DEFAULT_PLANNED_DURATION_SECONDS
