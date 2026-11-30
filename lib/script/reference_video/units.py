"""Reference-to-video unit lookup and pure bucket mapping.

The actual bucket of an executable request is decided by ``ReferenceUnitRequestProjector``, which first derives
reference images from the text and then hydrates project files; this module only keeps the pure mapping from given
boolean facts and unit lookup.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # Type-only import: lib.project.project_manager loads this module indirectly via the lib.script.reference_video
    # package init, and lib.config.resolver in turn imports lib.project.project_manager, so a runtime import would cycle.
    from lib.config.resolver import VideoGenerationType


def reference_video_bucket(*, with_references: bool) -> VideoGenerationType:
    """Task type bucket of a video unit: with reference images → r2v; without → i2v.

    This function only maps given boolean facts. Preflight, quoting, Agent, queue and execution layers must first have
    ``ReferenceUnitRequestProjector`` derive references from the text and hydrate the actually usable assets, and must
    not guess on their own.
    """
    return "r2v" if with_references else "i2v"


def find_reference_unit(script: dict, unit_id: str) -> dict | None:
    """Locate a unit among the script's self-contained ``video_units``."""
    units = script.get("video_units") or []
    return next((u for u in units if isinstance(u, dict) and u.get("unit_id") == unit_id), None)
