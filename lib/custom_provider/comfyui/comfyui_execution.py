"""One submitted ComfyUI execution: poll to a terminal state, decide success or failure, fetch and save the artifact,
and stop the remote side along the way on cancel and timeout.

From the moment of submission the image and video lanes do the same thing: once ``prompt_id`` is in hand, all that
remains is "has this execution finished", "did it succeed or fail", "which file is the artifact" and "how to stop
the remote side when we no longer want it locally". These four decisions do not depend on the media type (the only
difference is the artifact extension allowlist, kept in that table in :mod:`.artifacts`); if the two backends each
wrote their own copy, logic like lost detection and stopping, which only runs on error paths, would sooner or later
drift apart.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from lib.backends.artifact_download_guard import ARTIFACT_MAX_BYTES_BY_MEDIA_TYPE, artifact_http_client
from lib.backends.backend_runtime import poll_with_retry, should_retry_poll
from lib.backends.container_sniff import CONTAINER_HEAD_BYTES
from lib.custom_provider.comfyui.artifacts import (
    container_matches,
    filename_of,
    history_digest,
    output_artifacts,
    output_nodes_of,
    pick_artifact,
    terminal_failure,
)
from lib.custom_provider.comfyui.comfyui_client import ComfyuiClient, RecordResponse
from lib.custom_provider.comfyui.failures import (
    JOB_LOST,
    OUTPUT_CONTAINER_MISMATCH,
    OUTPUT_MISSING,
    OUTPUT_TYPE_MISMATCH,
    ComfyuiError,
)

logger = logging.getLogger(__name__)

HTTP_TIMEOUT_SECONDS = 60

#: Timeout used to stop the remote side. Much shorter than the generation path's: these requests are sent after the
#: task has already been cancelled, and an unresponsive ComfyUI should not drag the worker's shutdown out for minutes.
_STOP_TIMEOUT_SECONDS = 15

#: From this version on, the single action ``POST /api/jobs/{id}/cancel`` covers both queued and running; earlier
#: versions only had two separate actions, "delete queue item" and "interrupt current execution".
_JOB_CANCEL_MIN_VERSION = (0, 26, 0)


@dataclass(frozen=True)
class PickedArtifact:
    """The artifact this execution took, and how many it was picked from.

    ``count`` is handed to the caller: on the video lane multiple artifacts become a note in the task's
    ``result.warnings``, on the image lane only a log line (``ImageGenerationResult`` has no slot for notes); each
    side decides what to say.
    """

    artifact: Mapping[str, Any]
    count: int

    @property
    def filename(self) -> str:
        return filename_of(self.artifact)


class ComfyuiExecution:
    """The half of a generation that is attached to one ComfyUI and revolves around one ``prompt_id``.

    The constructor only records the connection and definition and sends no request: the HTTP client of one generation
    is held by the backend (material upload and submission use it too), and this class's fetch methods take it as a
    parameter. Stopping is the exception: it opens its own short-timeout client.
    """

    def __init__(self, *, client: ComfyuiClient, definition: Mapping[str, Any], media_type: str) -> None:
        self._client = client
        self._media_type = media_type
        self._output_nodes = output_nodes_of(definition)

    async def fetch_artifact(
        self,
        http: httpx.AsyncClient,
        prompt_id: str,
        *,
        output_path: Path,
        poll_timeout_seconds: float,
        record: RecordResponse | None = None,
        lost_error: Callable[[str], BaseException] | None = None,
    ) -> PickedArtifact:
        """Poll to a terminal state, pick the artifact, download it to ``output_path``; if we locally no longer want this
        execution, stop the remote side along the way.

        ``lost_error`` replaces the exception raised in the "execution can no longer be found on ComfyUI" case: the
        generation path uses ``comfyui_job_lost`` (a generation failure that can be retried in place), the resume path
        needs ``ResumeExpiredError`` -- the worker uses it to settle that pending call row instead of treating it as a
        retryable generation.

        Stopping only wraps polling and fetching: before submission there is no ``prompt_id`` to stop, and the ambiguous
        state of the submission itself is handled by ``submit_post``. ComfyUI runs on the user's own GPU; an abandoned
        execution nobody wants would keep occupying the card.
        """
        try:
            entry = await self._poll_to_terminal(
                http, prompt_id, poll_timeout_seconds=poll_timeout_seconds, record=record, lost_error=lost_error
            )
            picked = self._pick(entry)
            if record is not None:
                await record("result", {"artifact": dict(picked.artifact), "count": picked.count})
            await self._client.download_output(
                http,
                picked.artifact,
                output_path,
                max_wait=poll_timeout_seconds,
                max_bytes=ARTIFACT_MAX_BYTES_BY_MEDIA_TYPE[self._media_type],
            )
            await self._verify_container(output_path, picked)
            return picked
        except (asyncio.CancelledError, TimeoutError):
            await self.stop_remote(prompt_id)
            raise

    def view_url(self, artifact: Mapping[str, Any]) -> str:
        """The artifact's fetch URL on this ComfyUI, kept as the provenance trace of this version."""
        query = urlencode(
            {
                "filename": filename_of(artifact),
                "subfolder": str(artifact.get("subfolder") or ""),
                "type": str(artifact.get("type") or "output"),
            }
        )
        return f"{self._client.base_url}/view?{query}"

    async def _poll_to_terminal(
        self,
        http: httpx.AsyncClient,
        prompt_id: str,
        *,
        poll_timeout_seconds: float,
        record: RecordResponse | None,
        lost_error: Callable[[str], BaseException] | None,
    ) -> Mapping[str, Any]:
        """Poll until this execution's record appears in history, and decide success or failure from it; raise the failure code on failure."""

        # A single-element list wraps this round's execution record: ``poll_with_retry`` decides the terminal state by
        # is_done, and "is there a record" is the terminal state itself; an empty list means "not there yet".
        async def poll_once() -> list[Mapping[str, Any]]:
            entry = await self._client.fetch_history(http, prompt_id)
            if entry is None:
                entry = await self._history_or_lost(http, prompt_id, lost_error=lost_error)
            if entry is None:
                return []
            if record is not None:
                await record("poll", history_digest(entry, self._output_nodes))
            return [entry]

        found = await poll_with_retry(
            poll_fn=poll_once,
            # Having a record means terminal: ComfyUI only writes to history after an execution finishes (success, error or interrupted).
            is_done=bool,
            is_failed=lambda _found: None,
            max_wait=poll_timeout_seconds,
            retry_if=should_retry_poll,
            label="comfyui",
        )
        entry = found[0]
        failure = terminal_failure(entry)
        if failure is not None:
            raise failure
        return entry

    def _pick(self, entry: Mapping[str, Any]) -> PickedArtifact:
        """Pick the artifact of this media type from a successful terminal record."""
        artifacts = output_artifacts(entry, self._output_nodes)
        if not artifacts:
            raise ComfyuiError(OUTPUT_MISSING, nodes=" / ".join(self._output_nodes))
        artifact = pick_artifact(artifacts, self._media_type)
        if artifact is None:
            raise ComfyuiError(OUTPUT_TYPE_MISMATCH, filename=filename_of(artifacts[0]), media_type=self._media_type)
        if len(artifacts) > 1:
            logger.warning("ComfyUI produced %d artifacts, taking: %s", len(artifacts), filename_of(artifact))
        return PickedArtifact(artifact=artifact, count=len(artifacts))

    async def _verify_container(self, output_path: Path, picked: PickedArtifact) -> None:
        """Verify the container of the saved bytes; on mismatch delete the file and report a container mismatch.

        The extension allowlist only covers the string in history: a save node can write webm bytes under a ``.mp4``
        name, while ingestion derives the resource path from the extension and serving declares the MIME by extension.
        Delete the file rather than leaving it on the artifact path -- this attempt settles as a failure, and an
        unopenable file left on the path would be taken by later artifact checks as this version already existing.
        """
        head = await asyncio.to_thread(_read_head, output_path)
        if container_matches(head, self._media_type):
            return
        # freshly downloaded output whose container format does not match
        await asyncio.to_thread(output_path.unlink, True)  # hard-delete: temp -- 刚下载、容器格式不符的输出
        raise ComfyuiError(OUTPUT_CONTAINER_MISMATCH, filename=picked.filename, media_type=self._media_type)

    async def _history_or_lost(
        self, http: httpx.AsyncClient, prompt_id: str, *, lost_error: Callable[[str], BaseException] | None
    ) -> Mapping[str, Any] | None:
        """A round where history is still empty: confirm this execution is still in the queue, otherwise report it lost.

        A ComfyUI restart drops the queue together with executions not yet written to history, and the client side only
        sees history staying empty forever -- without checking the queue it would poll all the way to the global timeout.

        Queue and history are two independent requests; when an execution happens to finish between the two, it has already
        left the queue while the first history read had not seen it yet. So after "not in the queue" check history once
        more, and accept it as usual if found, separating this case from a real loss.
        """
        snapshot = await self._queue_snapshot(http)
        if snapshot is None:
            return None
        running, pending = snapshot
        if prompt_id in running or prompt_id in pending:
            return None
        entry = await self._client.fetch_history(http, prompt_id)
        if entry is not None:
            return entry
        if lost_error is not None:
            raise lost_error(prompt_id)
        raise ComfyuiError(JOB_LOST, prompt_id=prompt_id)

    async def _queue_snapshot(self, http: httpx.AsyncClient) -> tuple[list[str], list[str]] | None:
        """Queue snapshot for lost detection: ``None`` when it cannot be read (keep polling), without using the polling failure budget.

        ``/queue`` is only an auxiliary criterion for lost detection, while the task's own address is ``/history`` -- when
        we get here that one was fine this round, only ``/queue`` is broken. Throwing its HTTP failure to
        ``poll_with_retry`` would let a reverse proxy that only blocks ``/queue`` mark an execution that is still producing
        output as failed after ten consecutive empty rounds, and the whole point of this path is that "don't know" when it
        cannot be read is safer than "declare dead".
        """
        try:
            return await self._client.queue_snapshot(http)
        except httpx.HTTPError:
            logger.info("Failed to read the ComfyUI queue, not marking anything lost this round", exc_info=True)
            return None

    async def stop_remote(self, prompt_id: str) -> None:
        """Best-effort stop of the remote side: failures are only logged, the local state machine is not touched.

        Open a separate short-timeout client instead of reusing the generation one: these requests are sent after the task
        was already cancelled or timed out, and an unresponsive ComfyUI should not drag the worker's shutdown out by another
        generation-path timeout. This client also validates the destination via
        :func:`~lib.backends.artifact_download_guard.artifact_http_client`; a rejected destination is only logged like any
        other failure.

        Read the version fresh via ``/system_stats`` rather than caching it at construction: a ComfyUI can be upgraded
        between two generations, and this decision is only needed at the moment of cancelling; if it cannot be read, take
        the old-version path.
        """
        try:
            async with artifact_http_client(timeout=_STOP_TIMEOUT_SECONDS) as http:
                if _supports_job_cancel(await self._server_version(http)):
                    await self._client.cancel_job(http, prompt_id)
                    return
                snapshot = await self._client.queue_snapshot(http)
                if snapshot is None:
                    return
                running, pending = snapshot
                if prompt_id in pending:
                    await self._client.drop_from_queue(http, prompt_id)
                elif prompt_id in running:
                    # ``/interrupt`` interrupts "whichever one is currently executing" and ignores ids: sending it when the running one
                    # is not ours would stop someone else's work.
                    await self._client.interrupt(http)
        except Exception:
            logger.warning("Failed to stop the remote ComfyUI job prompt_id=%s", prompt_id, exc_info=True)

    async def _server_version(self, http: httpx.AsyncClient) -> str | None:
        try:
            return await self._client.server_version(http)
        except Exception:
            # Failing to read the version is not a failure: old versions and some proxies don't return this field anyway, and the old-version path stops it just as well.
            logger.info("Failed to read the ComfyUI version, stopping via the old-version path", exc_info=True)
            return None


def _read_head(path: Path) -> bytes:
    """The first few bytes of the saved artifact; determining the container needs only this part."""
    with open(path, "rb") as handle:
        return handle.read(CONTAINER_HEAD_BYTES)


def _supports_job_cancel(version: str | None) -> bool:
    """Whether this ComfyUI has ``POST /api/jobs/{id}/cancel``.

    If the version cannot be read or is not shaped ``x.y.z``, treat it as "no": the old-version path (check queue +
    delete item / interrupt) also works on new versions, and a wrong guess costs two extra requests; guessing wrong the
    other way hits a 404 and stops nothing.
    """
    if not version:
        return False
    matched = re.match(r"v?(\d+)\.(\d+)(?:\.(\d+))?", version.strip())
    if matched is None:
        return False
    major, minor, patch = matched.groups()
    return (int(major), int(minor), int(patch or 0)) >= _JOB_CANCEL_MIN_VERSION
