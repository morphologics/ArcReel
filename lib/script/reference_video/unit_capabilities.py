"""Read-side capabilities of reference-to-video units: pick the bucket per unit from usable reference images, and give
the video request facts of that bucket.

The unit list, the content review panel and the Agent capability payload all read this module's results; the
bucket criterion has the same source as the execution side ``ReferenceUnitRequestProjector``
(:func:`hydrate_unit_references` + artifact-manifest-aware asset availability), so the UI never selects a tier as
r2v while execution falls into i2v. Quoting goes through the same hydration via ``ReferenceUnitRequestProjector``;
the visual basis digest for free same-tier reuse, the planning-time duration gate and the default duration of new
units only need the bucket verdict and read :func:`hydrate_reference_units`, so the same criterion isn't rewritten
by each consumer. Bucket-level video request facts come from the per-bucket lookup the caller provides; each bucket
is evaluated at most once per request, so the number of units doesn't multiply config resolutions.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from lib.config.resolver import VideoGenerationType, duration_endpoint_fixed_reason
from lib.generation.video_request_facts import VideoRequestFacts, VideoRequestFactsFailure
from lib.script.reference_video.artifact_selection import CurrentReferenceAssets
from lib.script.reference_video.request_projection import (
    MemoizedReferenceAssets,
    ReferenceAssetAvailability,
    ReferenceExpansionCache,
    ReferenceRequestFactsLookup,
    ReferenceUnitHydration,
    hydrate_unit_references,
    resolve_reference_assets,
)


@dataclass(frozen=True)
class ReferenceUnitCapability:
    """A unit's current bucket verdict and the video request facts of that bucket."""

    unit_id: str
    hydration: ReferenceUnitHydration
    request_facts: VideoRequestFacts | VideoRequestFactsFailure

    @property
    def generation_type(self) -> VideoGenerationType:
        return self.hydration.hydrated_generation_type

    def to_payload(self) -> dict[str, object]:
        """Per-unit envelope shared by Web and Agent.

        ``problem`` is the video request facts failure of the bucket; ``problems`` are structured blocking problems where
        declared references and usable reference images split (unregistered / missing image / bucket changed); the two are
        not folded into each other.
        """

        facts = self.request_facts
        resolved, failure = (facts, None) if isinstance(facts, VideoRequestFacts) else (None, facts)
        fixed = resolved is not None and resolved.duration_endpoint_fixed
        hydration = self.hydration
        return {
            "unit_id": self.unit_id,
            "declared_capability": hydration.declared_generation_type,
            "hydrated_capability": hydration.hydrated_generation_type,
            "declared_references": [
                {"type": reference.type, "name": reference.name} for reference in hydration.declared_references
            ],
            "unavailable_references": [
                {"type": reference.type, "name": reference.name} for reference in hydration.unavailable_references
            ],
            "unregistered_references": list(hydration.unregistered_references),
            "allowed_durations": list(resolved.allowed_durations) if resolved is not None else None,
            "excluded_durations": dict(resolved.excluded_durations) if resolved is not None else None,
            "duration_endpoint_fixed": fixed,
            "duration_endpoint_fixed_reason": duration_endpoint_fixed_reason(fixed),
            "problem": failure.problem_payload() if failure is not None else None,
            "problems": [problem.to_payload(unit_id=self.unit_id) for problem in hydration.problems],
        }


def hydrate_reference_units(
    project: dict,
    project_path: Path,
    units: Iterable[dict],
    *,
    availability: ReferenceAssetAvailability | None = None,
) -> tuple[ReferenceUnitHydration, ...]:
    """Hydrate declared references per unit with the same criterion as the execution side, giving each unit's current
    bucket and split problems.

    ``availability`` defaults to the artifact-manifest-aware check (file exists and claimed by the manifest), built only
    once per batch; with no units, project assets are not touched. The whole batch shares one reference catalog, path
    resolution and per-image memoized availability.
    """

    pending = list(units)
    if not pending:
        return ()
    current = availability if availability is not None else CurrentReferenceAssets(project_path, project)
    expansion = ReferenceExpansionCache(project, project_path)
    groups = [resolve_reference_assets(project, project_path, unit, expansion=expansion) for unit in pending]
    if isinstance(current, CurrentReferenceAssets):
        current.preload(groups)
    assets = MemoizedReferenceAssets(current)
    return tuple(
        hydrate_unit_references(project, unit, group, assets, catalog=expansion.catalog)
        for unit, group in zip(pending, groups, strict=True)
    )


async def evaluate_reference_unit_capabilities(
    project: dict,
    project_path: Path,
    units: Iterable[dict],
    *,
    request_facts: ReferenceRequestFactsLookup,
    availability: ReferenceAssetAvailability | None = None,
) -> tuple[ReferenceUnitCapability, ...]:
    """Pick the bucket per unit and get the video request facts of that bucket.

    ``availability`` defaults to the same artifact-manifest-aware check as the execution side; the per-bucket
    ``request_facts`` lookup is provided by the caller (the read side uses ``configured_reference_request_facts``).
    """

    pending = list(units)
    # Hydration needs to read the artifact manifest and digest design images, so the whole batch runs in a worker thread.
    hydrations = await asyncio.to_thread(
        hydrate_reference_units, project, project_path, pending, availability=availability
    )
    results: list[ReferenceUnitCapability] = []
    for unit, hydration in zip(pending, hydrations, strict=True):
        results.append(
            ReferenceUnitCapability(
                unit_id=str(unit.get("unit_id") or ""),
                hydration=hydration,
                request_facts=await request_facts(hydration.hydrated_generation_type),
            )
        )
    return tuple(results)


def reference_unit_capability_payloads(capabilities: Sequence[ReferenceUnitCapability]) -> dict[str, dict[str, object]]:
    """Per-unit envelopes indexed by ``unit_id``, for direct attachment to the response body."""

    return {capability.unit_id: capability.to_payload() for capability in capabilities}
