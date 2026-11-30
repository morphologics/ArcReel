"""Local render lane ``render``: not bound to a provider, global concurrency fixed at 1 and not configurable (``docs/adr/0095``).

Rendering final cuts and exporting JianYing drafts both use this lane with task types starting with ``render_``. They
only call the bundled ffmpeg locally, not a provider, so they write no usage records; peak rendering memory is
measured in GB, so concurrency can only be 1.
"""

from __future__ import annotations

RENDER_MEDIA_TYPE = "render"
RENDER_PROVIDER_ID = "render"
RENDER_TASK_PREFIX = "render_"
RENDER_LANE_CONCURRENCY = 1


def is_render_task_type(task_type: str | None) -> bool:
    return isinstance(task_type, str) and task_type.startswith(RENDER_TASK_PREFIX)


__all__ = [
    "RENDER_LANE_CONCURRENCY",
    "RENDER_MEDIA_TYPE",
    "RENDER_PROVIDER_ID",
    "RENDER_TASK_PREFIX",
    "is_render_task_type",
]
