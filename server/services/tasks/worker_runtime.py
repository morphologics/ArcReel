"""Runtime registration point of the in-process active GenerationWorker.

The FastAPI lifespan registers it when starting the worker and clears it after shutdown; the Agent tool runtime reaches the active
worker's real download-resume ability (``retry_artifact_download``) through it, so the embedded and the remote MCP hosts
share the same runtime fetch path instead of an in-memory placeholder.
"""

from __future__ import annotations

from typing import Any, Protocol


class ArtifactDownloadRetrier(Protocol):
    """Protocol of the runtime artifact download-resume downloader (implemented by GenerationWorker)."""

    async def retry_artifact_download(self, task_id: str) -> dict[str, Any]: ...


_active_generation_worker: ArtifactDownloadRetrier | None = None


def register_active_generation_worker(worker: ArtifactDownloadRetrier | None) -> None:
    """Register or clear the current process's active GenerationWorker."""
    global _active_generation_worker
    _active_generation_worker = worker


def get_active_generation_worker() -> ArtifactDownloadRetrier | None:
    """Return the current process's active GenerationWorker; returns None when not started or already shut down."""
    return _active_generation_worker


__all__ = [
    "ArtifactDownloadRetrier",
    "get_active_generation_worker",
    "register_active_generation_worker",
]
