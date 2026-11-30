"""Test connection: really submit one generation and poll to a terminal state; this incurs cost.

Video and image endpoints share this one path: they differ only in which generation request is built, which
``call_type`` is recorded and which filename the artifact is saved under, while the six things "submit, poll, fetch,
account, write to disk, cancel" do not depend on whether it produces an image or a video.

It runs the production path -- the same backend class, the same ``poll_with_retry`` (on the video side the global
``video_poll_timeout_seconds``, consecutive failure budget, backoff and ``Retry-After``), the same download path.
Only the carrier differs: an in-process asyncio task, not the tasks/worker queue, and the artifact goes into neither
a project nor the asset library. Only this way does "test connection passed" mean "this model row really works"
rather than "another path that only exists in tests works".

State lives in memory only until the terminal state; at the terminal state it is written to disk
(``DataRootLayout.trial_runs_dir/{id}/``) and removed from memory, and the read endpoints always read from disk; the
whole directory is removed after 24 hours. Cancelling stops the local polling and the accounting settles as failed --
whether the remote side can be stopped is decided by the backend on its own cancel path and is unrelated to
settlement: the money may already be spent, and the ledger cannot pretend nothing happened because the user clicked
cancel.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shutil
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from arcreel_market_core.endpoint_definition import definition_media_type
from arcreel_market_core.video_backend_contract import (
    ProviderResponseStage,
    VideoCapabilities,
    VideoCapabilityError,
    VideoGenerationRequest,
)
from lib.backends.container_sniff import CONTAINER_HEAD_BYTES, sniff_container
from lib.backends.image_backends.base import (
    ImageCapabilityError,
    ImageGenerationRequest,
    ReferenceImage,
)
from lib.backends.image_capabilities import gate_image_request
from lib.backends.input_limits import reference_image_sources
from lib.backends.providers import CALL_TYPE_IMAGE, CALL_TYPE_VIDEO, CallPurpose
from lib.backends.video_backends.registry import backend_metered_usage
from lib.backends.video_capabilities import billed_audio_for_request
from lib.backends.video_frame_slots import (
    resolve_first_frame_aspect_ratio,
    resolve_video_capabilities,
    snapshot_request_capabilities,
    video_request_conditions,
)
from lib.billing.ledger import Ledger
from lib.capabilities.kernel import CapabilitySnapshot
from lib.custom_provider.comfyui.failures import ComfyuiError
from lib.custom_provider.declarative_backend import DeclarativeRuntimeError, DeclarativeVideoBackend
from lib.custom_provider.declarative_image_backend import DeclarativeImageBackend
from lib.db.base import DEFAULT_USER_ID
from lib.db.repositories.usage_repo import bound_provider_response
from lib.generation.task_failure import encode_failure
from lib.infra.async_thread import run_noninterruptible_async, run_noninterruptible_sync, run_sync_transaction
from lib.infra.data_root_layout import DataRootLayout

from .check import STAGES, check_response, stage_report_payload
from .inputs import EndpointTestCredentials, EndpointTestParameters
from .modes import EndpointTestMode, supports_test_mode

logger = logging.getLogger(__name__)

#: Lifetime of result directories. Cleanup happens at process start and on every new run; no timer is scheduled.
TRIAL_RUN_TTL_SECONDS = 24 * 3600

MAX_POLL_RESPONSES = 20

#: The four stage points the result body gives: the first three are the three stages the runtime traces, the fourth is saving the artifact.
TRIAL_RUN_STAGES = ("submit", "poll", "result", "artifact")

_RESULT_FILE = "result.json"

#: ``media_type`` -> filename the artifact is saved as. The extension is not decoration: besides read endpoints
#: declaring MIME from the saved bytes, the two artifact kinds must also be distinguishable in the same result directory.
_ARTIFACT_FILE_BY_MEDIA_TYPE: Mapping[str, str] = {"video": "artifact.mp4", "image": "artifact.png"}

_RUN_ID_PATTERN = re.compile(r"[0-9a-f]{32}")


class TrialRunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class TrialRunBusyError(Exception):
    """This user already has a test connection running."""


@dataclass(frozen=True)
class TrialRunTarget:
    """Target of one test connection: accounting identity + how to build the backend.

    The inline definition and model row entry points converge here into the same value object, after which accounting,
    polling, disk writes and cancellation are identical for both -- "built-in and custom share the same resource, the
    same result body, the same accounting" is a direct consequence of this convergence point. ``definition`` is only
    present when the target is a declarative endpoint (an inline definition, or a model row carrying a custom / built-in
    declarative endpoint); it decides whether the result body can give the rendered request and per-stage extraction;
    for Python-implemented endpoints both sections are empty.
    """

    provider: str
    model: str
    build_backend: Callable[[], Awaitable[Any]]
    definition: Mapping[str, Any] | None = None
    #: Whether this endpoint produces video or images: decides which generation request is built, which call_type is
    #: recorded and which filename the artifact gets. Both declarative and ComfyUI endpoints declare it in their definition, read via ``definition_media_type``.
    media_type: str = "video"
    #: Whether to run the production capability gate before submitting. Paid channels always run it (declared violations
    #: are rejected before paying); ComfyUI endpoints have a fixed cost of 0, and capabilities are derived from node bindings
    #: which the inline definition entry point cannot get, so running the gate would only turn "the binding missed the first
    #: frame" into a capability rejection -- while the user clicks test connection precisely to see what ComfyUI itself says.
    gate_capabilities: bool = True
    snapshot: CapabilitySnapshot | None = None


def _as_float(value: object) -> float | None:
    """Narrow fields read from disk to their declared types: bad values raise and ``get`` routes them into the controlled failure path (read endpoint 404, not 500)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise TypeError(f"Not a number: {value!r}")
    return float(value)


def _as_int(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise TypeError(f"Not an integer: {value!r}")
    return int(value)


def _as_str(value: object) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise TypeError(f"Not a string: {value!r}")


@dataclass
class TrialRun:
    """Full result body of one test connection. While running only the first few fields have values."""

    id: str
    status: TrialRunStatus
    provider: str
    model: str
    created_at: float
    #: Whether this job produces video or an image. The read side uses it to decide whether to show the artifact in a player or as an image.
    media_type: str = "video"
    finished_at: float | None = None
    api_call_id: int | None = None
    #: The id the provider gave this call (ComfyUI's ``prompt_id``, a declarative endpoint's ``task_id``).
    provider_job_id: str | None = None
    #: Rendered and redacted submit request; None when there is no definition to render (Python-implemented endpoints, ComfyUI endpoints).
    request: dict[str, Any] | None = None
    submit_response: object | None = None
    poll_responses: list[object] = field(default_factory=list)
    result_response: object | None = None
    #: Per-stage extraction, keys from :data:`check.STAGES`; empty when there is no definition to read (Python-implemented endpoints).
    extractions: dict[str, Any] = field(default_factory=dict)
    video_url: str | None = None
    duration_seconds: int | None = None
    error: str | None = None
    has_artifact: bool = False

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status.value,
            "provider": self.provider,
            "model": self.model,
            "media_type": self.media_type,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "api_call_id": self.api_call_id,
            "provider_job_id": self.provider_job_id,
            "stages": self.stage_states(),
            "request": self.request,
            "submit_response": self.submit_response,
            "poll_responses": self.poll_responses,
            "result_response": self.result_response,
            "extractions": self.extractions,
            "video_url": self.video_url,
            "duration_seconds": self.duration_seconds,
            "error": self.error,
            "has_artifact": self.has_artifact,
        }

    def stage_states(self) -> dict[str, str]:
        """The four stage points: stages reached are ``done``; stages not reached are ``skipped`` in a terminal state and ``pending`` while running.

        Don't guess "which stage the failure was in". When submission is rejected the trace already has a submit response,
        and marking "the first stage not reached" red would point the error at polling; which stage failed is told by the
        failure code in ``error`` itself.

        Computed on the fly by ``to_payload`` rather than stored as a field: everything the four stages rely on is in the same
        result body, a stored copy would only add one more place that could disagree with it, and old results read back from
        disk can be recomputed by the current rules.
        """
        reached = {
            "submit": self.submit_response is not None,
            "poll": bool(self.poll_responses),
            "result": self.result_response is not None,
            "artifact": self.has_artifact,
        }
        settled = self.status in (TrialRunStatus.SUCCEEDED, TrialRunStatus.FAILED)
        return {
            stage: "done" if reached[stage] else ("skipped" if settled else "pending") for stage in TRIAL_RUN_STAGES
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> TrialRun:
        return cls(
            id=str(payload["id"]),
            status=TrialRunStatus(payload["status"]),
            provider=str(payload.get("provider", "")),
            model=str(payload.get("model", "")),
            media_type=str(payload.get("media_type") or "video"),
            created_at=_as_float(payload.get("created_at")) or 0.0,
            finished_at=_as_float(payload.get("finished_at")),
            api_call_id=_as_int(payload.get("api_call_id")),
            provider_job_id=_as_str(payload.get("provider_job_id")),
            request=payload.get("request"),
            submit_response=payload.get("submit_response"),
            poll_responses=list(payload.get("poll_responses") or []),
            result_response=payload.get("result_response"),
            extractions=dict(payload.get("extractions") or {}),
            video_url=_as_str(payload.get("video_url")),
            duration_seconds=_as_int(payload.get("duration_seconds")),
            error=_as_str(payload.get("error")),
            has_artifact=bool(payload.get("has_artifact")),
        )


class _ResponseCapture:
    """Collect provider responses by the stage the runtime marks, each capped at the 64 KiB limit of the ledger's diagnostic column."""

    def __init__(self) -> None:
        self.submit: object | None = None
        self.polls: deque[object] = deque(maxlen=MAX_POLL_RESPONSES)
        self.result: object | None = None

    def add(self, stage: ProviderResponseStage, body: object) -> None:
        bounded = bound_provider_response(body)
        if stage == "submit":
            self.submit = bounded
        elif stage == "poll":
            self.polls.append(bounded)
        else:
            self.result = bounded


class TrialRunManager:
    """In-process registry of test connections: concurrency gate, background tasks, terminal disk writes and TTL cleanup."""

    def __init__(
        self,
        *,
        root: Path | None = None,
        ledger: Ledger | None = None,
        read_poll_timeout: Callable[[], Awaitable[int]] | None = None,
    ) -> None:
        self._root = root
        self._ledger = ledger or Ledger()
        self._read_poll_timeout = read_poll_timeout
        self._runs: dict[str, TrialRun] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._owners: dict[str, str] = {}  # run_id -> user_id
        self._staging: dict[str, Path] = {}
        self._response_writes: dict[str, set[asyncio.Task[None]]] = {}
        # runs that already have an outcome and are wrapping up; cancellation no longer interrupts them
        self._settling: set[str] = set()

    @property
    def root(self) -> Path:
        root = self._root or DataRootLayout.current().trial_runs_dir
        root.mkdir(parents=True, exist_ok=True)
        return root

    def purge_expired(self, *, now: float | None = None) -> int:
        """Remove result directories past their TTL and return the number removed. Scanned once at process start and on every new run."""
        return self._purge_expired(frozenset(self._runs), now if now is not None else time.time())

    def _purge_expired(self, active: Collection[str], moment: float) -> int:
        """The scanning body of ``purge_expired``. The caller snapshots running runs on the event loop and passes them in, for calling in a thread."""
        removed = 0
        for entry in self.root.iterdir():
            if not entry.is_dir() or entry.name in active:
                continue
            try:
                if not _expired(entry, moment):
                    continue
                _remove_tree(entry)
            except OSError:
                logger.warning("Failed to clean up the connection test result directory: %s", entry.name, exc_info=True)
                continue
            removed += 1
        return removed

    def _expired(self, run_id: str) -> bool:
        """Whether a result is past its TTL. Cleanup and reading share this one check.

        Cleanup only scans at process start and on each new run, and the read endpoint judges on its own: on a server with no
        new runs for a long time, "results unreadable after 24 hours" cannot depend on whether someone happens to run another
        test connection.
        """
        try:
            return _expired(self.root / run_id, time.time())
        except OSError:
            return False

    async def start(
        self,
        target: TrialRunTarget,
        parameters: EndpointTestParameters,
        *,
        user_id: str = DEFAULT_USER_ID,
        assets: Mapping[str, Path | list[Path] | None] | None = None,
        asset_sources: Mapping[Path, Path] | None = None,
        staging: Path | None = None,
        request_preview: dict[str, Any] | None = None,
    ) -> TrialRun:
        """Dispatch one test connection. Rejected when the same user already has a run in progress.

        Raises:
            TrialRunBusyError: this user already has a test connection running.


        Raises:
        """
        if user_id in self._owners.values():
            raise TrialRunBusyError(user_id)
        run_id = uuid.uuid4().hex
        run = TrialRun(
            id=run_id,
            status=TrialRunStatus.QUEUED,
            provider=target.provider,
            model=target.model,
            media_type=target.media_type,
            created_at=time.time(),
            request=request_preview,
        )
        self._runs[run_id] = run
        self._owners[run_id] = user_id
        if staging is not None:
            self._staging[run_id] = staging
        # Claim the slot and materials directory first, then create directories: if directory creation fails (disk full,
        # read-only mount) the claim is not returned, later tests are rejected as busy forever, and cancel 404s because the task
        # is not registered yet -- the same deadlock as on the settlement failure path. The claim must also happen before the
        # first await: the concurrency gate relies on there being no yield point between "check busy" and "claim".
        try:
            run_dir = await run_sync_transaction(self._prepare_run_dir, run_id, frozenset(self._runs))
            with reference_image_sources(asset_sources or {}):
                task = asyncio.create_task(self._execute(run, run_dir, target, parameters, assets or {}))
        except BaseException:
            await run_sync_transaction(self._discard, run_id, self._release(run_id))
            raise
        self._tasks[run_id] = task
        task.add_done_callback(lambda _task: self._tasks.pop(run_id, None))
        return run

    def get(self, run_id: str) -> TrialRun | None:
        """Read a run: from memory while running, from disk in a terminal state. Runs interrupted by cancel or restart have no result file."""
        if run_id in self._runs:
            return self._runs[run_id]
        # run_id is a path segment passed in by the caller; validate it against the generated format before reading disk, to keep ".." (and backslashes on Windows) from escaping root.
        if _RUN_ID_PATTERN.fullmatch(run_id) is None:
            return None
        if self._expired(run_id):
            return None
        path = self.root / run_id / _RESULT_FILE
        try:
            # Deserialisation and disk reads belong to the same controlled failure path: anything that cannot yield a usable run is None.
            return TrialRun.from_payload(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, KeyError, TypeError, ValueError):
            return None

    async def wait(self, run_id: str) -> TrialRun | None:
        """Wait for a run to stop and return its terminal state. Runs already terminal or nonexistent return immediately.

        The product path relies on ``GET`` polling, not this; it serves cases that "must wait for this job to finish" --
        draining before process shutdown, and tests.
        """
        task = self._tasks.get(run_id)
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        return await asyncio.to_thread(self.get, run_id)

    def artifact_path(self, run_id: str) -> Path | None:
        """The artifact saved by this run; each kind has its own filename, so the read endpoint need not read the result body first to know which to look for."""
        if _RUN_ID_PATTERN.fullmatch(run_id) is None:
            return None
        if self._expired(run_id):
            return None
        for name in _ARTIFACT_FILE_BY_MEDIA_TYPE.values():
            path = self.root / run_id / name
            if path.is_file():
                return path
        return None

    async def cancel(self, run_id: str) -> bool:
        """Stop local polling and settle as cancelled.

        Whether the remote side can be stopped is not this layer's concern: the backend's generation path handles the cancel
        itself (ComfyUI stops once by ``prompt_id``), while for channels that cannot be stopped the remote task keeps running
        and money keeps being spent, so settlement always goes the cancel way.

        A run that already has an outcome (provider returned success, or failure already decided) rejects a late cancel and
        returns False: the ledger is already settled by the outcome, and deleting the directory now would only lose an
        already billed result.
        """
        task = self._tasks.get(run_id)
        run = self._runs.get(run_id)
        if task is None or run is None or run_id in self._settling:
            return False
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        # The backend's artifact save may swallow the cancel and return successfully; recheck after the task ends, and never delete an already settled result.
        if run.status in (TrialRunStatus.SUCCEEDED, TrialRunStatus.FAILED):
            return False
        # A shield-protected diagnostic write may still be running after the task stops: wait for it before settling, otherwise
        # resume_cancelled would write the same row concurrently, and the shutdown path might close the DB before the write finishes.
        for write in list(self._response_writes.get(run_id, ())):
            with contextlib.suppress(Exception):
                await write
        # The accounting bracket itself settles a cancel as cancelled; this is the fallback when it didn't (write failure, loop
        # already shut down): ``resume_cancelled`` has a ``status='pending'`` guard, so settled rows are not rewritten. A
        # pending row must never be left for a call the user already abandoned.
        # Even if settlement raises, the slot and on-disk directories must be returned -- the task has already stopped, a
        # leftover claim would reject later tests as busy forever, and retrying the cancel would 404 because the task was
        # already removed; the deadlock could only be broken by a restart.
        try:
            if run.api_call_id is not None:
                await self._ledger.resume_cancelled(call_id=run.api_call_id)
        finally:
            await run_sync_transaction(self._discard, run_id, self._release(run_id))
        return True

    async def _execute(
        self,
        run: TrialRun,
        run_dir: Path,
        target: TrialRunTarget,
        parameters: EndpointTestParameters,
        assets: Mapping[str, Path | list[Path] | None],
    ) -> None:
        capture = _ResponseCapture()
        run.status = TrialRunStatus.RUNNING
        try:
            poll_timeout = await self._poll_timeout()
            # Assemble the backend first, then open the accounting: if assembly fails (model row missing, provider misconfigured)
            # not a single byte was sent, and recording a pending entry and flipping it to failed would add a call to the ledger that was never made.
            backend = await target.build_backend()
            is_video = target.media_type == "video"
            if is_video and target.snapshot is not None:
                conditions = video_request_conditions(
                    resolution=parameters.resolution,
                    has_first_frame=_single(assets.get("start_image")) is not None,
                    has_last_frame=_single(assets.get("end_image")) is not None,
                    has_reference_images=bool(assets.get("reference_images")),
                    has_reference_audio=bool(assets.get("reference_audio_files")),
                )
                video_caps = snapshot_request_capabilities(target.snapshot, conditions, model=target.model)
            else:
                # The capability gate and aspect ratio override share one set of capabilities resolved by this request's tier, from the
                # same source as production: endpoints declaring ``video_capabilities_for_tier`` narrow by resolution, and reading the
                # un-narrowed properties would be more permissive than production. Test requests carry no ``service_tier``, so the
                # request default tier is what is sent, and resolution also takes the default tier.
                video_caps = resolve_video_capabilities(backend, resolution=parameters.resolution) if is_video else None
            # The production path runs the same capability gate before the accounting bracket (declared violations are rejected
            # before paying, not sent to the provider); test connection runs the production path, so the gate is the same.
            # Targets exempt from the gate: see ``TrialRunTarget.gate_capabilities``.
            if target.gate_capabilities:
                if video_caps is None:
                    refs = assets.get("reference_images")
                    paths = refs if isinstance(refs, list) else []
                    await gate_image_request(
                        backend,
                        provider_id=target.provider,
                        reference_count=len(paths),
                        reference_paths=paths,
                        snapshot=target.snapshot,
                    )
                else:
                    await _gate_trial_video_request(video_caps, target, parameters, assets)
            # Endpoints declaring first_frame_ratio_adaptive_only only accept adaptive on requests with a first frame; the sent value
            # and the accounted value are separate, and the ledger still records the aspect ratio the user entered as intent (same division as production).
            request_aspect_ratio = resolve_first_frame_aspect_ratio(
                caps=video_caps,
                aspect_ratio=parameters.aspect_ratio,
                has_first_frame=_single(assets.get("start_image")) is not None,
            )
            billed_audio = (
                billed_audio_for_request(
                    target.provider,
                    video_caps,
                    "r2v" if assets.get("reference_images") else "i2v",
                    parameters.generate_audio,
                )
                if is_video
                else None
            )
            async with self._ledger.record(
                project_name="",
                call_type=CALL_TYPE_VIDEO if is_video else CALL_TYPE_IMAGE,
                model=target.model,
                provider=target.provider,
                prompt=parameters.prompt,
                resolution=parameters.resolution,
                # Duration and final-video audio track belong to the video dimension; an image job records them as "none": recording 5
                # seconds would show a nonexistent duration on the usage page, and the image request shape has no audio track dimension
                # at all (``ImageGenerationRequest`` doesn't carry it), so copying the video switch from the form would only make this row claim it produced sound.
                duration_seconds=parameters.duration_seconds if is_video else None,
                aspect_ratio=parameters.aspect_ratio,
                generate_audio=billed_audio if is_video else False,
                purpose=CallPurpose.ENDPOINT_TRIAL,
            ) as call:
                run.api_call_id = call.call_id
                on_response = self._response_writer(run, capture, call.call_id)
                request = (
                    self._video_request(
                        run_dir,
                        parameters,
                        assets,
                        poll_timeout,
                        aspect_ratio=request_aspect_ratio,
                        video_capabilities=video_caps,
                        billed_audio=billed_audio,
                        on_provider_response=on_response,
                    )
                    if is_video
                    else self._image_request(
                        run_dir, parameters, assets, aspect_ratio=request_aspect_ratio, on_provider_response=on_response
                    )
                )
                result = await backend.generate(request)
                # The provider has returned success: from here on cancel no longer interrupts this run, and it wraps up as a success (see ``cancel``).
                self._settling.add(run.id)
                usage = (
                    backend_metered_usage(backend, request, result)
                    if isinstance(request, VideoGenerationRequest)
                    else None
                )
                call.success(result, usage=usage)
                run.provider_job_id = getattr(result, "task_id", None)
                # The artifact's address at the provider: the two result kinds call it by different names, landing in the same cell.
                run.video_url = getattr(result, "video_uri", None) or getattr(result, "image_uri", None)
                run.duration_seconds = getattr(result, "duration_seconds", None)
                run.has_artifact = await run_noninterruptible_sync(_artifact_file(run_dir, target.media_type).is_file)
            await run_noninterruptible_async(self._finish(run, run_dir, target, capture, TrialRunStatus.SUCCEEDED))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The failure carriers of the two runtimes and the two capability gates have the same shape (stable code + serialisable
            # params); encoded into a failure code, the read side localises them by the same path; other exceptions have no stable code to encode and are kept as strings.
            structured = isinstance(
                exc, DeclarativeRuntimeError | ComfyuiError | VideoCapabilityError | ImageCapabilityError
            )
            run.error = encode_failure(exc.code, **exc.params) if structured else str(exc)
            self._settling.add(run.id)
            await run_noninterruptible_async(self._finish(run, run_dir, target, capture, TrialRunStatus.FAILED))

    def _response_writer(
        self, run: TrialRun, capture: _ResponseCapture, call_id: int
    ) -> Callable[[ProviderResponseStage, object], Awaitable[None]]:
        """Diagnostic callback for provider responses: merged into the result body and written into the ledger's diagnostic column. Shared by both request shapes."""

        async def on_provider_response(stage: ProviderResponseStage, body: object) -> None:
            capture.add(stage, body)
            # Merge into the result body as responses arrive: the four stage points read these three fields; merging only once at
            # the terminal state would make a GET while running always see four empty points.
            _merge_capture(run, capture)
            # The user may cancel at any time, and the cancel may land right in the middle of this write. A diagnostic trace write
            # cut off midway would leave a half-open transaction, and the subsequent failure settlement would have to run on a broken
            # connection -- shield lets this write finish on its own, while the cancel still propagates to the layer that called it.
            # The write task is registered under the run: shield only protects the coroutine from cancellation; it keeps running
            # after the outer task stops, and the cancelling side must wait for it before settling (see ``cancel``).
            write = asyncio.ensure_future(self._ledger.record_provider_response(call_id=call_id, body=body))
            writes = self._response_writes.setdefault(run.id, set())
            writes.add(write)
            write.add_done_callback(writes.discard)
            await asyncio.shield(write)

        return on_provider_response

    def _video_request(
        self,
        run_dir: Path,
        parameters: EndpointTestParameters,
        assets: Mapping[str, Path | list[Path] | None],
        poll_timeout: int,
        *,
        aspect_ratio: str,
        video_capabilities: VideoCapabilities | None,
        billed_audio: bool | None,
        on_provider_response: Callable[[ProviderResponseStage, object], Awaitable[None]],
    ) -> VideoGenerationRequest:
        reference_images = assets.get("reference_images")
        reference_audio = assets.get("reference_audio_files")
        return VideoGenerationRequest(
            prompt=parameters.prompt,
            output_path=_artifact_file(run_dir, "video"),
            aspect_ratio=aspect_ratio,
            duration_seconds=parameters.duration_seconds,
            resolution=parameters.resolution,
            start_image=_single(assets.get("start_image")),
            end_image=_single(assets.get("end_image")),
            reference_images=list(reference_images) if isinstance(reference_images, list) else None,
            reference_audio_files=list(reference_audio) if isinstance(reference_audio, list) else None,
            generate_audio=parameters.generate_audio,
            poll_timeout_seconds=poll_timeout,
            on_provider_response=on_provider_response,
            video_capabilities=video_capabilities,
            billed_audio=billed_audio,
        )

    def _image_request(
        self,
        run_dir: Path,
        parameters: EndpointTestParameters,
        assets: Mapping[str, Path | list[Path] | None],
        *,
        aspect_ratio: str,
        on_provider_response: Callable[[ProviderResponseStage, object], Awaitable[None]],
    ) -> ImageGenerationRequest:
        """The request for an image endpoint job.

        First/end frames and reference audio don't fit this shape: image endpoints have no such semantic keys (see
        ``comfyui.bindings``), and the UI doesn't render these cells for them. The polling limit is not in the request either
        -- the image lane uses its own fixed value (``comfyui_image_backend.IMAGE_POLL_TIMEOUT_SECONDS``) and does not read the
        video setting.
        """
        reference_images = assets.get("reference_images")
        return ImageGenerationRequest(
            prompt=parameters.prompt,
            output_path=_artifact_file(run_dir, "image"),
            reference_images=[
                ReferenceImage(path=str(path))
                for path in (reference_images if isinstance(reference_images, list) else [])
            ],
            aspect_ratio=aspect_ratio,
            image_size=parameters.resolution,
            on_provider_response=on_provider_response,
        )

    async def _poll_timeout(self) -> int:
        if self._read_poll_timeout is not None:
            return await self._read_poll_timeout()
        from lib.config.service import read_video_poll_timeout_seconds

        return await read_video_poll_timeout_seconds()

    async def _finish(
        self,
        run: TrialRun,
        run_dir: Path,
        target: TrialRunTarget,
        capture: _ResponseCapture,
        status: TrialRunStatus,
    ) -> None:
        """Mark terminal, write to disk, release the slot. The caller wraps the whole thing in a non-interruptible section with
        ``run_noninterruptible_async``: a cancel landing in the middle would leave a run "terminal in memory, no result on disk".
        """
        run.status = status
        run.finished_at = time.time()
        _merge_capture(run, capture)
        if run.provider_job_id is None:
            run.provider_job_id = _submitted_prompt_id(capture.submit)
        run.extractions = _stage_reports(target.definition, capture)
        payload = json.dumps(run.to_payload(), ensure_ascii=False, default=str)
        # Write to disk before releasing the in-memory run: the read endpoint reads disk only when the run is not in memory; the reverse order would leave a window reading as 404.
        await run_sync_transaction(_settle_files, run_dir / _RESULT_FILE, payload, self._staging.get(run.id))
        self._release(run.id)

    async def shutdown(self) -> None:
        """Process shutdown: stop all running runs and settle them as cancelled.

        When tasks die with the event loop no process comes back to fix the ledger, so the shutdown side goes the cancel path:
        first stop tasks (the accounting bracket settles cancelled accordingly), then as a fallback flip pending rows that did
        not get settled.

        A single run's settlement failure (e.g. the DB is already unavailable) does not interrupt this drain: an exception
        propagating out would leave all later runs unstopped, and closing HTTP clients and the DB, which come after this step
        in shutdown, would be skipped too.

        Runs already wrapping up reject the cancel, and shutdown waits for them to write results: once the DB is closed, the
        accounting writes in the wrap-up phase would have nowhere to land.
        """
        for run_id in list(self._tasks):
            task = self._tasks.get(run_id)
            try:
                if not await self.cancel(run_id) and task is not None:
                    # ``asyncio.wait`` does not raise the tasks' own exceptions to the shutdown side; if the shutdown side itself is cancelled, that propagates as usual.
                    await asyncio.wait([task])
            except Exception:
                logger.warning("Failed to settle the connection test on shutdown: %s", run_id, exc_info=True)

    def _release(self, run_id: str) -> Path | None:
        """Release the user's concurrency slot and hand back the temporary materials directory for the caller to delete -- materials are discarded after use, not left on disk."""
        self._runs.pop(run_id, None)
        self._owners.pop(run_id, None)
        self._response_writes.pop(run_id, None)
        self._settling.discard(run_id)
        return self._staging.pop(run_id, None)

    def _prepare_run_dir(self, run_id: str, active: Collection[str]) -> Path:
        """Scan expired directories before creating, then create this run's result directory. Runs in a thread."""
        self._purge_expired(active, time.time())
        run_dir = self.root / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        return run_dir

    def _discard(self, run_id: str, staging: Path | None) -> None:
        """Delete the temporary materials directory and result directory on disk of a run that did not reach a terminal state. Runs in a thread."""
        if staging is not None:
            _remove_tree(staging)
        _remove_tree(self.root / run_id)


def _artifact_file(run_dir: Path, media_type: str) -> Path:
    return run_dir / _ARTIFACT_FILE_BY_MEDIA_TYPE[media_type]


def _settle_files(result_file: Path, payload: str, staging: Path | None) -> None:
    """Terminal disk write: write the result body and delete the temporary materials directory. Runs in a thread."""
    try:
        result_file.write_text(payload, encoding="utf-8")
    except OSError:
        logger.warning("Failed to write the connection test result run_id=%s", result_file.parent.name, exc_info=True)
    if staging is not None:
        _remove_tree(staging)


async def _gate_trial_video_request(
    caps: VideoCapabilities,
    target: TrialRunTarget,
    parameters: EndpointTestParameters,
    assets: Mapping[str, Path | list[Path] | None],
) -> None:
    """Run the production video capability gate before submitting; ``caps`` are the capabilities resolved by this request's tier."""
    from lib.backends.video_frame_slots import gate_video_request, plan_frame_slots
    from lib.speech.audio_utils import probe_reference_audio_total_seconds

    reference_images = assets.get("reference_images")
    reference_audio = assets.get("reference_audio_files")
    audio_files = list(reference_audio) if isinstance(reference_audio, list) else None
    # Same probe as the production path: only probe when the capabilities declare a total duration constraint; if it cannot
    # be probed (bundled ffmpeg unavailable) pass None, and the gate skips that item as unknown rather than rejecting.
    total_seconds = (
        await probe_reference_audio_total_seconds(audio_files)
        if audio_files and caps.max_reference_audio_total_seconds is not None
        else None
    )
    images = list(reference_images) if isinstance(reference_images, list) else None
    end_image = _single(assets.get("end_image"))
    # has_image takes the whole slot plan, same source as production: endpoints driven by reference images (e.g. S2V) have
    # no first frame but carry reference images, and looking only at the first frame would judge every valid request as pure
    # text-to-video and reject it by text_to_video=false.
    slot_plan = plan_frame_slots(
        start_image=_single(assets.get("start_image")),
        end_image=end_image,
        reference_images=images,
    )
    gate_video_request(
        caps=caps,
        provider=target.provider,
        model=target.model,
        prompt=parameters.prompt,
        has_image=bool(slot_plan.specs),
        has_first_frame=slot_plan.start_index is not None,
        end_image=end_image,
        reference_images=images,
        reference_audio_files=audio_files,
        reference_audio_total_seconds=total_seconds,
    )


def declarative_target(
    definition: Mapping[str, Any],
    credentials: EndpointTestCredentials,
    parameters: EndpointTestParameters,
    *,
    provider: str | None = None,
) -> TrialRunTarget:
    """Target for an inline definition: build a declarative video or image backend directly by the media type the definition declares.

    ``provider`` defaults to the host of ``base_url`` -- inline credentials have no provider identity, and the ledger must
    record a value that lets the user later recognise where this money was spent. A definition with absolute addresses
    hard-coded in all three sections has no base_url, so fall back to the host of the submit address: that is exactly who
    this money is actually paid to.
    """
    label = provider or provider_from_base_url(credentials.base_url) or _definition_host(definition)
    media_type = definition_media_type(definition)
    backend_class = DeclarativeImageBackend if media_type == "image" else DeclarativeVideoBackend

    async def build() -> DeclarativeVideoBackend | DeclarativeImageBackend:
        return backend_class(
            api_key=credentials.api_key,
            base_url=credentials.base_url,
            model=parameters.model,
            definition=definition,
            provider=label,
        )

    return TrialRunTarget(
        provider=label,
        model=parameters.model,
        build_backend=build,
        definition=definition,
        media_type=media_type,
    )


def artifact_media_type(path: Path) -> str:
    """MIME of a saved artifact, determined from the file header.

    Not by extension: the artifact name is given by this layer according to ``media_type``, while the real container is
    decided by the provider's export settings, and switching within a family (mp4 / mov) doesn't change the name. Bytes
    that cannot be recognised get the generic binary type, leaving recognition to the read side -- declaring a wrong MIME
    would make the browser decode it as that type, which is harder to debug than declaring none.
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(CONTAINER_HEAD_BYTES)
    except OSError:
        return "application/octet-stream"
    return sniff_container(head) or "application/octet-stream"


def provider_from_base_url(base_url: str) -> str:
    return urlsplit(base_url).hostname or base_url


def _definition_host(definition: Mapping[str, Any]) -> str:
    return urlsplit(str(definition.get("submit", {}).get("url", ""))).hostname or ""


def _single(value: Path | list[Path] | None) -> Path | None:
    return value if isinstance(value, Path) else None


def _merge_capture(run: TrialRun, capture: _ResponseCapture) -> None:
    """Merge the provider responses received at this moment into the result body."""
    run.submit_response = capture.submit
    run.poll_responses = list(capture.polls)
    run.result_response = capture.result


def _submitted_prompt_id(submit: object) -> str | None:
    """When the failure happened after submission, recover the provider's id from the submit response.

    Only the ``prompt_id`` key is recognised (ComfyUI's submit response only has that): the id key of declarative
    endpoints varies by definition and is given by ``result.task_id`` on that side; guessing key names here would only
    take some unrelated field of the same name as the job id.
    """
    if isinstance(submit, Mapping):
        prompt_id = str(submit.get("prompt_id") or "").strip()
        return prompt_id or None
    return None


def _stage_reports(definition: Mapping[str, Any] | None, capture: _ResponseCapture) -> dict[str, Any]:
    """Generate per-section extraction reports by runtime stage. Return empty when there is no readable value path.

    The gate is the same as "check response": per-stage extraction is that mode's machinery; if this kind cannot answer
    "what do I read when the response comes back like this", there is nothing to report here either -- ComfyUI endpoint
    artifact extraction is fixed code, not a configurable path.
    """
    if definition is None or not supports_test_mode(str(definition.get("kind", "")), EndpointTestMode.CHECK_RESPONSE):
        return {}
    polls = list(capture.polls)
    bodies: dict[str, object] = {}
    if capture.submit is not None:
        bodies["submit"] = capture.submit
    if polls:
        bodies["poll"] = polls[-1]
    if capture.result is not None:
        bodies["result"] = capture.result
    reports: dict[str, Any] = {}
    for stage in STAGES:
        body = bodies.get(stage)
        if body is None:
            continue
        try:
            reports[stage] = stage_report_payload(check_response(definition, stage, body))
        except Exception:
            logger.debug("Connection test: failed to build the %s extraction report", stage, exc_info=True)
    return reports


def _expired(entry: Path, now: float) -> bool:
    return now - entry.stat().st_mtime > TRIAL_RUN_TTL_SECONDS


def _remove_tree(path: Path) -> None:
    # endpoint test trial run directory, under the data root rather than inside a project
    shutil.rmtree(path, ignore_errors=True)  # hard-delete: out-of-scope -- 端点测试的试跑目录，在数据根下而非项目内


_manager: TrialRunManager | None = None


def trial_run_manager() -> TrialRunManager:
    """The single in-process registry. On first use it scans expired directories (runs interrupted by restart have no result file and are removed too)."""
    global _manager
    if _manager is None:
        _manager = TrialRunManager()
        _manager.purge_expired()
    return _manager


async def shutdown_trial_runs() -> None:
    """Process shutdown entry point: if the registry was never used, don't create one just for shutdown."""
    if _manager is not None:
        await _manager.shutdown()
