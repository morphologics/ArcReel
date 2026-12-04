"""
Project data change detection and SSE fanout for workspace realtime updates.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import uuid
from collections import Counter
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lib import PROJECT_ROOT
from lib.artifacts.artifact_manifest import (
    MANIFEST_FILENAME,
    ArtifactKey,
    ArtifactManifestEntry,
    ArtifactManifestError,
    ProjectArtifactManifestAdapter,
)
from lib.episode.episode_paths import AGENT_PROTECTED_SCRIPT_PLAN_FILENAMES
from lib.infra.content_digest import FileIdentity, file_identity, file_version
from lib.infra.path_safety import try_safe_join
from lib.generation.task_lifecycle_events import coalesce_task_signals
from lib.project.project_change_hints import (
    ProjectChangeBatch,
    ProjectChangeSource,
    register_project_change_batch_listener,
    register_project_change_listener,
    register_project_signal_listener,
)
from lib.project.project_manager import ProjectManager
from lib.script.script_skeleton import SKELETON_ENTITY_TYPES
from server.services.project.project_state_projection import (
    ProjectSnapshot,
    ProjectState,
    build_snapshot,
    diff_snapshots,
    locate_items,
    script_plan_state_key,
)
from server.sse_channel import IDLE, DropSubscriber, SseChannel, empty_stream

logger = logging.getLogger(__name__)

PROJECT_EVENTS_POLL_SECONDS = 0.5

#: How long task signals (task_queued / task_started) are collected before one ``changes`` broadcast: a batch route
#: enqueuing 60 members, or the worker dispatching several at once, becomes one message (members folded into
#: ``batch_queued``) instead of a storm.
TASK_SIGNAL_COALESCE_SECONDS = 0.25

# Name of the terminal event broadcast to subscribers after the project directory is deleted; the stream ends normally
# after it (see stream_events._iter).
PROJECT_DELETED_EVENT = "project_deleted"
# An Agent session under the project returns to running because the CLI starts a new turn on its own (woken after a
# background task completes); an open session panel receives this turn through its resident entry stream; other views
# such as the session list learn of the state change from this.
ASSISTANT_SESSION_RESUMED_EVENT = "assistant_session_resumed"

#: Disk-reading entry point for a project's current state; called in the thread pool. Raises ``FileNotFoundError`` when
#: the project directory does not exist.
ProjectStateReader = Callable[[str], ProjectState]


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _episode_draft_dirs(project_path: Path) -> list[tuple[int, Path]]:
    """``drafts/`` 下名为 ``episode_<数字>`` 的目录列表，路径沿用磁盘真实目录名。"""
    drafts_root = project_path / "drafts"
    dirs: list[tuple[int, Path]] = []
    if not drafts_root.is_dir():
        return dirs
    for episode_dir in sorted(drafts_root.glob("episode_*")):
        suffix = episode_dir.name.removeprefix("episode_")
        if not suffix.isdigit() or not episode_dir.is_dir():
            continue
        dirs.append((int(suffix), episode_dir))
    return dirs


def _script_plan_paths(project_path: Path) -> list[tuple[str, Path]]:
    """可能在场的正式脚本规划文件（状态键 → 路径）。"""
    filenames = sorted(AGENT_PROTECTED_SCRIPT_PLAN_FILENAMES)
    return [
        (script_plan_state_key(episode, filename), episode_dir / filename)
        for episode, episode_dir in _episode_draft_dirs(project_path)
        for filename in filenames
    ]


def _read_script_plan_manifest_entries(project_path: Path) -> Mapping[ArtifactKey, ArtifactManifestEntry]:
    try:
        return ProjectArtifactManifestAdapter(project_path).snapshot_entries()
    except (ArtifactManifestError, OSError):
        return {}


def _read_script_plan_states(project_path: Path, paths: list[tuple[str, Path]]) -> dict[str, str]:
    manifest_entries = _read_script_plan_manifest_entries(project_path)
    states: dict[str, str] = {}
    for key, path in paths:
        try:
            payload = path.read_bytes()
        except FileNotFoundError:
            continue
        digest = hashlib.sha256(payload).hexdigest()
        episode = int(key.partition(":")[0])
        entry = manifest_entries.get(ArtifactKey.episode_script_plan(episode))
        rel_path = path.relative_to(project_path).as_posix()
        if entry is not None and entry.artifact_path == rel_path:
            states[key] = f"{digest}:registered:{entry.basis_digest}"
        else:
            states[key] = digest
    return states


def read_project_state(pm: ProjectManager, project_name: str) -> ProjectState:
    """Load project state read-only: no write-back of script migration, no episode index sync; scripts that cannot be
    parsed are skipped.
    """
    project_path = pm.get_project_path(project_name)
    scripts_dir = project_path / "scripts"
    project = pm.load_project(project_name)
    scripts: dict[str, dict[str, Any]] = {}
    if scripts_dir.exists():
        for script_path in sorted(scripts_dir.glob("*.json")):
            try:
                scripts[script_path.name] = pm.load_script_readonly(project_name, script_path.name)
            except Exception:
                logger.warning("Skipping unparseable script snapshot project=%s file=%s", project_name, script_path.name)
    return ProjectState(
        project=project,
        scripts=scripts,
        script_plans=_read_script_plan_states(project_path, _script_plan_paths(project_path)),
    )


#: Stat identity of all input files of the project state: (path relative to the project directory, (device, inode,
#: size, mtime in ns)) sorted by path; absent files are not listed.
ProjectInputStamp = tuple[tuple[str, FileIdentity], ...]


def _file_stat(path: Path) -> FileIdentity | None:
    try:
        return file_identity(path.stat())
    except FileNotFoundError:
        return None


def project_input_stamp(pm: ProjectManager, project_name: str) -> ProjectInputStamp:
    """The stat stamp of every input file :func:`read_project_state` reads: ``project.json``, the artifact manifest,
    ``scripts/*.json`` and the final script plans. Only stats, reads no content; raises ``FileNotFoundError`` when the project directory does not exist.

    An unchanged stamp means unchanged inputs, so polling skips re-parsing and rebuilding. When the reading entry point gains an input
    file it must be added here too, or polling will not notice changes to it.
    """
    project_path = pm.get_project_path(project_name)
    candidates = [
        (ProjectManager.PROJECT_FILE, project_path / ProjectManager.PROJECT_FILE),
        (MANIFEST_FILENAME, project_path / MANIFEST_FILENAME),
    ]
    scripts_dir = project_path / "scripts"
    if scripts_dir.exists():
        candidates.extend((f"scripts/{path.name}", path) for path in sorted(scripts_dir.glob("*.json")))
    candidates.extend((f"script_plans:{key}", path) for key, path in _script_plan_paths(project_path))
    stamp: list[tuple[str, FileIdentity]] = []
    for label, path in candidates:
        identity = _file_stat(path)
        if identity is not None:
            stamp.append((label, identity))
    return tuple(stamp)


# The same event is named differently by the publisher and by the snapshot diff: when a reference-to-video task
# completes, the publisher maps it by task_type to ``reference_video_ready`` (see
# generation_tasks._SKELETON_DRIVEN_TASK_ACTIONS), while the snapshot diff represents it as ``video_ready``.
# entity_type/entity_id are the same on both sides and only action differs; without normalization the same completion
# would be broadcast twice.
_EQUIVALENT_ACTIONS: dict[str, str] = {"reference_video_ready": "video_ready"}


def _change_identity(change: dict[str, Any]) -> tuple[Any, Any, Any]:
    """Dedup identity of a change.

    Only entity_type/action/entity_id are taken: script_file and episode are attached selectively by the publisher
    depending on task_type, and including them in the identity would count the same event twice when one side is
    None. action is normalized via ``_EQUIVALENT_ACTIONS`` to smooth out naming differences between the publisher
    and the snapshot diff for the same event.
    """
    action = change.get("action")
    if isinstance(action, str):
        action = _EQUIVALENT_ACTIONS.get(action, action)
    return (change.get("entity_type"), action, change.get("entity_id"))


@dataclass
class _ProjectChannel:
    sse: SseChannel
    ready_event: asyncio.Event = field(default_factory=asyncio.Event)
    scan_now: asyncio.Event = field(default_factory=asyncio.Event)
    # Serialize the read-modify-write of "read disk -> settle baseline -> broadcast": when a polling scan and an
    # explicit rebuild run concurrently, different read times can make the side that read the older disk state settle
    # later, writing a stale snapshot back as the baseline and diffing out reverse changes (entities that actually
    # exist broadcast as deleted). This lock is not reset: a rebuild task may still hold it across a watch task
    # restart.
    rebuild_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Change identities described by each explicit batch that has been published but not yet broadcast. A rebuild read
    # picks up artifacts other batches have already written, and the catch-up scan must leave those to their own batch
    # to broadcast; otherwise the same event is sent once by the catch-up and again by its batch.
    inflight_batch_identities: Counter[tuple[Any, Any, Any]] = field(default_factory=Counter)
    pending_sources: set[ProjectChangeSource] = field(default_factory=set)
    task: asyncio.Task | None = None
    snapshot: ProjectSnapshot | None = None
    # Input stat identity before the ``snapshot`` disk read, updated together with ``snapshot``; polling uses it to
    # skip rebuilding when inputs have not changed.
    input_stamp: ProjectInputStamp | None = None
    # Task signals collected for the next coalesced broadcast, and the timer that sends them.
    pending_signals: list[dict[str, Any]] = field(default_factory=list)
    signal_flush: asyncio.TimerHandle | None = None


class ProjectEventService:
    def __init__(
        self,
        project_root: Path | None = None,
        *,
        data_root: Path | None = None,
        poll_interval: float = PROJECT_EVENTS_POLL_SECONDS,
        read_state: ProjectStateReader | None = None,
    ):
        """``read_state`` defaults to :func:`read_project_state` (read-only load through this service's ``pm``)."""
        self.project_root = Path(project_root or PROJECT_ROOT)
        # An explicitly passed ``data_root`` takes precedence (production entry points pass the configured data root);
        # otherwise use the default data root (``projects/`` under the repo root) for compatibility with test
        # fixtures.
        resolved_data_root = (
            Path(data_root).resolve(strict=False) if data_root is not None else self.project_root / "projects"
        )
        self.pm = ProjectManager(resolved_data_root)
        self._read_state: ProjectStateReader = read_state or (lambda name: read_project_state(self.pm, name))
        self.poll_interval = max(0.1, float(poll_interval))
        self._channels: dict[str, _ProjectChannel] = {}
        self._stopping = False
        self._listener_unregister = None
        self._batch_listener_unregister = None
        self._signal_listener_unregister = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pending_batch_tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        if self._listener_unregister is not None or self._batch_listener_unregister is not None:
            return
        self._loop = asyncio.get_running_loop()
        self._listener_unregister = register_project_change_listener(self._on_hint)
        self._batch_listener_unregister = register_project_change_batch_listener(self._on_batch_hint)
        self._signal_listener_unregister = register_project_signal_listener(self._on_signal_batch)

    def stop_streams(self) -> None:
        self._stopping = True
        for channel in self._channels.values():
            channel.sse.end_streams()
            channel.ready_event.set()

    async def shutdown(self) -> None:
        unregister = self._listener_unregister
        self._listener_unregister = None
        if unregister is not None:
            unregister()
        batch_unregister = self._batch_listener_unregister
        self._batch_listener_unregister = None
        if batch_unregister is not None:
            batch_unregister()
        signal_unregister = self._signal_listener_unregister
        self._signal_listener_unregister = None
        if signal_unregister is not None:
            signal_unregister()
        for channel in self._channels.values():
            if channel.signal_flush is not None:
                channel.signal_flush.cancel()
                channel.signal_flush = None

        tasks = [channel.task for channel in self._channels.values() if channel.task is not None]
        tasks.extend(self._pending_batch_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._pending_batch_tasks.clear()
        self._channels.clear()
        self._loop = None

    def _create_channel(self, project_name: str) -> _ProjectChannel:
        """Build the project channel: overflow policy "remove subscriber"; first/last subscriber hooks start and stop
        the background scan.
        """
        sse = SseChannel(
            overflow=DropSubscriber(
                on_removed=lambda count: logger.warning(
                    "Project event subscription queue overflowed, removed %s subscribers project=%s",
                    count,
                    project_name,
                ),
            ),
            on_first_subscriber=lambda: self._start_watch(project_name),
            on_last_subscriber=lambda: self._stop_watch(project_name),
        )
        return _ProjectChannel(sse=sse)

    def _start_watch(self, project_name: str) -> None:
        """First-subscriber hook: start (or restart one that has exited on its own) the background scan task.

        When overflow removes the last subscriber, the watch task exits on its own via ``while has_subscribers``
        while the channel stays in the registry, so the restart condition is "task not running" rather than only
        "first subscription".
        """
        channel = self._channels.get(project_name)
        if channel is None:
            return
        if channel.task is not None and not channel.task.done():
            return
        channel.ready_event = asyncio.Event()
        channel.scan_now = asyncio.Event()
        channel.pending_sources.clear()
        channel.task = asyncio.create_task(
            self._watch_project(project_name, channel),
            name=f"project-events-{project_name}",
        )

    async def _stop_watch(self, project_name: str) -> None:
        """Last-subscriber hook: stop the background scan task and unregister the channel.

        Remove the channel from the registry first, then await the watch task exit: there is no yield point between
        removing and fetching, so the channel removed is exactly the current one. When the event loop is yielded
        during teardown, a new subscriber coming in concurrently cannot get this dying channel; it creates and
        registers a separate channel and is not removed along with this teardown's deletion.
        """
        channel = self._channels.pop(project_name, None)
        if channel is None:
            return
        task = channel.task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _subscribe(
        self, project_name: str, episode: int | None = None
    ) -> tuple[SseChannel, asyncio.Queue, dict[str, Any]]:
        """Register a queue for *project_name* and return it with the initial snapshot.

        Private: the only consumer is :meth:`stream_events`, which owns the
        deterministic unsubscribe via its context-manager ``__aexit__``.
        """
        channel = self._channels.get(project_name)
        if channel is None:
            channel = self._create_channel(project_name)
            self._channels[project_name] = channel

        # The queue is registered before the first scan starts (the first-subscriber hook fires after registration);
        # otherwise events broadcast between scan completion and registration would be missed.
        queue = channel.sse.subscribe()

        try:
            await channel.ready_event.wait()
            payload = self._build_snapshot_payload(project_name, channel)
            if episode is not None and channel.snapshot is not None:
                entry = channel.snapshot.data["episodes"].get(str(episode), {})
                binding = entry.get("script_file")
                filename = (
                    ProjectManager.normalize_script_filename(binding) if isinstance(binding, str) and binding else None
                )

                def current_file_version() -> str | None:
                    if filename is None:
                        return None
                    path = try_safe_join(self.pm.get_project_path(project_name) / "scripts", filename)
                    identity = _file_stat(path) if path else None
                    return file_version(identity) if identity else None

                payload["episode_script"] = {
                    "episode": episode,
                    "filename": filename,
                    "file_version": await asyncio.to_thread(current_file_version),
                }
            return channel.sse, queue, payload
        except BaseException:
            # A client disconnecting during the first scan cancels here: at that point _subscribe has not returned the
            # queue yet, so the try/finally of stream_events is never entered. Synchronously clean up the subscriber
            # just registered (on an idle project the watch task does not self-heal), without awaiting to avoid
            # cancellation re-entry: bypass the async last-subscriber hook and handle teardown ourselves.
            if channel.sse.unsubscribe_nowait(queue) and channel.task is not None:
                channel.task.cancel()
                self._channels.pop(project_name, None)
            raise

    async def _unsubscribe(self, project_name: str, queue: asyncio.Queue) -> None:
        """Remove a queue; the last-subscriber hook stops the watch task."""
        channel = self._channels.get(project_name)
        if channel is None:
            return
        await channel.sse.unsubscribe(queue)

    @contextlib.asynccontextmanager
    async def stream_events(
        self, project_name: str, *, idle_timeout: float = 1.0, episode: int | None = None
    ) -> AsyncGenerator[AsyncIterator[tuple[str, Any] | dict[str, Any]]]:
        """Subscribe to a project's events as a self-cleaning async iterator.

        Yields an async iterator producing, in order:

        - a ``("snapshot", payload)`` tuple as the first event (initial state),
        - live ``(event_name, payload)`` tuples as changes are broadcast,
        - a ``{"type": "_idle"}`` sentinel whenever *idle_timeout* elapses with no
          event (consumers poll disconnect on it).

        When the subscriber's queue fills, :class:`DropSubscriber` removes it and
        the iterator ends; the client reconnects and the fresh snapshot realigns
        it. Subscription and unsubscribe live behind this seam; cleanup is
        carried by ``__aexit__`` (see ADR-0046). Consume as
        ``async with stream_events(...) as stream: async for item in stream``.
        """
        if not self._stopping:
            await asyncio.to_thread(self.pm.get_project_path, project_name)
        if self._stopping:
            yield empty_stream()
            return
        sse, queue, snapshot = await self._subscribe(project_name, episode)

        async def _iter() -> AsyncIterator[tuple[str, Any] | dict[str, Any]]:
            if self._stopping:
                return
            # NOTE: intentionally NO ``finally: _unsubscribe`` here — cleanup is owned
            # by the enclosing context manager's __aexit__ (ADR-0005). Do not add one.
            yield ("snapshot", snapshot)
            async for item in sse.iterate(queue, idle_timeout=idle_timeout):
                yield {"type": "_idle"} if item is IDLE else item
                # The project was deleted: the stream ends normally after the terminal event, no longer waiting for
                # the next broadcast or idle heartbeat.
                if isinstance(item, tuple) and item[0] == PROJECT_DELETED_EVENT:
                    return

        try:
            yield _iter()
        finally:
            await self._unsubscribe(project_name, queue)

    def publish_task_progress(self, project_name: str, payload: dict[str, Any]) -> None:
        channel = self._channels.get(project_name)
        if channel is not None:
            channel.sse.broadcast(("task_progress", payload))

    def locate_items(self, project_name: str, ids: list[str]) -> list[dict[str, Any]]:
        channel = self._channels.get(project_name)
        return locate_items(channel.snapshot if channel else None, ids)

    def publish_assistant_session_resumed(self, project_name: str, session_id: str) -> None:
        """Broadcast to project subscribers that a session returned to running; dropped when there are no subscribers.
        Must be called on the event loop thread.
        """
        channel = self._channels.get(project_name)
        if channel is None:
            return
        payload = {"project_name": project_name, "session_id": session_id, "status": "running"}
        channel.sse.broadcast((ASSISTANT_SESSION_RESUMED_EVENT, payload))

    def _on_hint(
        self,
        project_name: str,
        source: ProjectChangeSource,
        changed_paths: tuple[str, ...],
    ) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(
            self._apply_hint,
            project_name,
            source,
            changed_paths,
        )

    def _on_batch_hint(
        self,
        project_name: str,
        source: ProjectChangeSource,
        changes: tuple[ProjectChangeBatch, ...],
    ) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(
            self._apply_emitted_batch,
            project_name,
            source,
            changes,
        )

    def _on_signal_batch(self, project_name: str, changes: tuple[ProjectChangeBatch, ...]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._apply_signal_batch, project_name, changes)

    def _apply_signal_batch(self, project_name: str, changes: tuple[ProjectChangeBatch, ...]) -> None:
        """Collect task signals for the project's next coalesced broadcast; dropped when nobody subscribes.

        收集任务信号，留给该项目下一次合并广播；没有订阅者时丢弃。"""
        channel = self._channels.get(project_name)
        if channel is None or not changes:
            return
        channel.pending_signals.extend(dict(change) for change in changes)
        if channel.signal_flush is None:
            loop = asyncio.get_running_loop()
            channel.signal_flush = loop.call_later(
                TASK_SIGNAL_COALESCE_SECONDS, self._flush_signals, project_name, channel
            )

    def _flush_signals(self, project_name: str, channel: _ProjectChannel) -> None:
        """Broadcast the collected task signals as one ``changes`` message, without re-reading the project.

        The fingerprint is the channel's current one: signals change no project file, so subscribers have nothing
        to refetch. Called by the timer, and before an explicit change batch is applied, so a task's
        ``task_started`` is always sent before its terminal change.

        把收集到的任务信号作为一条 ``changes`` 广播，不重读项目。

        指纹沿用通道当前的指纹：信号不改任何项目文件，订阅者没有要重拉的。由定时器调用，也在应用显式变更批之前
        调用，因此任务的 ``task_started`` 总在它的终态变更之前发出。
        """
        if channel.signal_flush is not None:
            channel.signal_flush.cancel()
            channel.signal_flush = None
        signals = channel.pending_signals
        channel.pending_signals = []
        if not signals or self._channels.get(project_name) is not channel or channel.snapshot is None:
            return
        self._broadcast_changes(
            project_name,
            channel,
            fingerprint=channel.snapshot.fingerprint,
            source="worker",
            changes=coalesce_task_signals(signals),
        )

    def _apply_hint(
        self,
        project_name: str,
        source: ProjectChangeSource,
        changed_paths: tuple[str, ...],
    ) -> None:
        channel = self._channels.get(project_name)
        if channel is None:
            return
        channel.pending_sources.add(source)
        channel.scan_now.set()
        logger.debug(
            "Project change hint project=%s source=%s paths=%s",
            project_name,
            source,
            changed_paths,
        )

    def _apply_emitted_batch(
        self,
        project_name: str,
        source: ProjectChangeSource,
        changes: tuple[ProjectChangeBatch, ...],
    ) -> None:
        channel = self._channels.get(project_name)
        if channel is None or not changes:
            return

        # Pending task signals describe earlier steps (queued / started) than this batch's terminal changes.
        self._flush_signals(project_name, channel)
        channel.scan_now.clear()

        # Registration must happen before this batch's rebuild read, so other batches' catch-up scans can leave these
        # identities alone
        identities = Counter(_change_identity(change) for change in changes)
        channel.inflight_batch_identities.update(identities)

        task = asyncio.create_task(
            self._async_rebuild_and_broadcast(project_name, channel, source, changes, identities),
            name=f"batch-rebuild-{project_name}",
        )
        self._pending_batch_tasks.add(task)
        task.add_done_callback(self._pending_batch_tasks.discard)

    async def _async_rebuild_and_broadcast(
        self,
        project_name: str,
        channel: _ProjectChannel,
        source: ProjectChangeSource,
        changes: tuple[ProjectChangeBatch, ...],
        identities: Counter[tuple[Any, Any, Any]],
    ) -> None:
        """File I/O runs in a thread; state updates and broadcasting run on the event loop thread."""
        try:
            async with channel.rebuild_lock:
                # Swap out the whole set of origin markers registered before the read: hints added during the read go
                # into the new set, take part in this round's settlement, and are also kept for the next scan. If
                # instead the old set were subtracted after the read, repeated arrivals of the same origin within the
                # window would be subtracted too, and that new change would be mislabeled filesystem by
                # _resolve_batch_source in the next scan.
                covered_sources = channel.pending_sources
                channel.pending_sources = set()
                try:
                    stamp, snapshot = await asyncio.to_thread(self._rebuild_snapshot, project_name)
                except FileNotFoundError:
                    channel.pending_sources |= covered_sources
                    await self._handle_scan_file_not_found(
                        project_name, channel, log_message="Failed to build explicit project event snapshot project=%s"
                    )
                    return
                except Exception:
                    channel.pending_sources |= covered_sources
                    logger.exception("Failed to build explicit project event snapshot project=%s", project_name)
                    return

                previous = channel.snapshot
                channel.snapshot = snapshot
                channel.input_stamp = stamp

                self._broadcast_changes(
                    project_name,
                    channel,
                    fingerprint=snapshot.fingerprint,
                    source=source,
                    changes=[dict(change) for change in changes],
                )

                swept = self._sweep_uncovered_changes(previous, snapshot, channel.inflight_batch_identities)
                if swept:
                    # Changes from the catch-up scan do not belong to this batch; their origin is resolved from their
                    # own hint markers, the same convention as the polling scan: reusing this batch's source would
                    # label the WebUI's own edits as worker (the frontend then pops a notification and navigates
                    # automatically), or conversely miss notifications for worker artifacts.
                    self._broadcast_changes(
                        project_name,
                        channel,
                        fingerprint=snapshot.fingerprint,
                        source=self._settled_source(channel, covered_sources),
                        changes=swept,
                    )
        finally:
            channel.inflight_batch_identities -= identities

    def _broadcast_changes(
        self,
        project_name: str,
        channel: _ProjectChannel,
        *,
        fingerprint: str,
        source: ProjectChangeSource,
        changes: list[dict[str, Any]],
    ) -> None:
        """Broadcast a batch of changes to subscribers (the polling scan and explicit rebuild paths share the same
        payload shape).
        """
        pending = [
            change
            for change in changes
            if change.get("entity_type") in SKELETON_ENTITY_TYPES.values() and "position" not in change
        ]
        for change, location in zip(
            pending, self.locate_items(project_name, [c["entity_id"] for c in pending]), strict=True
        ):
            change.update(
                item_id=location["item_id"],
                location_status=location["status"],
                position=location["position"],
                episode=change.get("episode") or location["episode"],
            )
        payload = {
            "project_name": project_name,
            "batch_id": uuid.uuid4().hex,
            "fingerprint": fingerprint,
            "generated_at": _utc_now_iso(),
            "source": source,
            "changes": changes,
        }
        channel.sse.broadcast(("changes", payload))

    def _sweep_uncovered_changes(
        self,
        previous: ProjectSnapshot | None,
        snapshot: ProjectSnapshot,
        covered: Counter[tuple[Any, Any, Any]],
    ) -> list[dict[str, Any]]:
        """Changes the new snapshot has beyond the baseline that no in-flight explicit batch describes.

        A rebuild read picks up any change already on disk, while this batch's changes only describe the publisher's
        own event. The new snapshot is written back as the baseline unconditionally; if a picked-up change is not in
        this broadcast, later scans see no difference from the baseline and no mechanism would ever send it. So diff
        against the baseline here once and send the uncovered part.

        ``covered`` is the registry of in-flight batch identities (including this batch); these identities are left
        for their own batch to broadcast, so the same event is not sent once by the catch-up and again by its own
        batch. Remaining window: if a batch's artifact is already on disk but its emit call comes after this read
        returns, the identity is not registered yet and will still be sent twice.
        """
        if previous is None:
            return []
        return [change for change in diff_snapshots(previous, snapshot) if _change_identity(change) not in covered]

    def _rebuild_snapshot(self, project_name: str) -> tuple[ProjectInputStamp, ProjectSnapshot]:
        """Synchronous method (runs in the thread pool): load the project state read-only and normalize it into a
        snapshot, together with the input identity from before the read.

        The identity is taken before the read: changes written during the read only make the next round's identity
        comparison count as changed and rebuild once more; they never record a newer disk state as the snapshot
        under the old identity.
        """
        stamp = project_input_stamp(self.pm, project_name)
        return stamp, build_snapshot(self._read_state(project_name))

    def _poll_snapshot(
        self, project_name: str, known_stamp: ProjectInputStamp | None
    ) -> tuple[ProjectInputStamp, ProjectSnapshot | None]:
        """Synchronous method (runs in the thread pool): the rebuild used by polling; skipped when the input identity
        equals ``known_stamp``, in which case the snapshot is ``None``.
        """
        stamp = project_input_stamp(self.pm, project_name)
        if stamp == known_stamp:
            return stamp, None
        return stamp, build_snapshot(self._read_state(project_name))

    def _project_directory_gone(self, project_name: str) -> bool:
        """Decide whether the project directory really no longer exists right now (``get_project_path`` semantics).

        Used by the scan / hint rebuild paths after catching ``FileNotFoundError`` for an independent check of the
        current state, distinguishing it from "a deep file such as project.json is missing but the directory is
        still there"; the latter keeps the status quo, is logged as ERROR by the generic exception fallback, and
        does not trigger termination. A recheck is used rather than a one-time check at scan start because directory
        deletion (e.g. ``shutil.rmtree``) is itself not atomic: the scan may hit ``FileNotFoundError`` at any
        intermediate state of the deletion (e.g. project.json removed before the directory itself), and a start-time
        check would misjudge it as "not deleted"; the recheck reflects the actual state after the exception.
        """
        try:
            self.pm.get_project_path(project_name)
        except FileNotFoundError:
            return True
        return False

    def _handle_project_deleted(self, project_name: str, channel: _ProjectChannel) -> None:
        """The project directory has been deleted: terminate the channel: broadcast the terminal event, remove it from
        the registry, cancel the watch task.

        Both the polling scan and the hint rebuild paths may independently detect the same deletion and land in this
        method; whether this is the first termination is decided by "is this channel still the current channel in
        the registry", avoiding duplicate broadcasts/logs and also avoiding killing a new channel registered after a
        project with the same name was recreated.
        """
        if self._channels.get(project_name) is not channel:
            return
        self._channels.pop(project_name, None)
        channel.sse.broadcast((PROJECT_DELETED_EVENT, {"project_name": project_name}))
        logger.info("Project was deleted, ending the event stream project=%s", project_name)
        task = channel.task
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _handle_scan_file_not_found(
        self, project_name: str, channel: _ProjectChannel, *, log_message: str
    ) -> bool:
        """Common handling after the scan / hint rebuild paths catch ``FileNotFoundError``: recheck whether the
        directory really is gone; if so, terminate the channel and return ``True``; otherwise keep the status quo,
        log ERROR as the fallback and return ``False``.

        Shared by the two independent paths :meth:`_async_rebuild_and_broadcast` and :meth:`_watch_project`, so they
        do not each keep a copy of the same decision logic and miss one when the condition changes later.
        """
        if await asyncio.to_thread(self._project_directory_gone, project_name):
            self._handle_project_deleted(project_name, channel)
            return True
        logger.exception(log_message, project_name)
        return False

    async def _watch_project(self, project_name: str, channel: _ProjectChannel) -> None:
        # The first round and hint-woken scans read and rebuild as usual; only timed polling skips when the input
        # identity is unchanged.
        forced = True
        try:
            while channel.sse.has_subscribers:
                try:
                    async with channel.rebuild_lock:
                        known_stamp = None if forced or channel.snapshot is None else channel.input_stamp
                        # Same convention as the explicit rebuild: origin markers registered before the read are
                        # swapped out and consumed by this round's settlement; hints arriving during the read go into
                        # the new set, take part in this round and are kept for the next. The read may come before
                        # that write; if they were cleared with this round, the next round reading that write would
                        # have no marker left and label it filesystem.
                        covered_sources = channel.pending_sources
                        channel.pending_sources = set()
                        try:
                            stamp, snapshot = await asyncio.to_thread(self._poll_snapshot, project_name, known_stamp)
                        except BaseException:
                            channel.pending_sources |= covered_sources
                            raise
                        # When inputs are unchanged the snapshot is reused, and the swapped-out origin markers are
                        # settled with it (same convention as a scan with no differences)
                        if snapshot is not None:
                            channel.input_stamp = stamp
                            self._apply_scan_result(project_name, channel, snapshot, covered_sources)
                except asyncio.CancelledError:
                    raise
                except FileNotFoundError:
                    if await self._handle_scan_file_not_found(
                        project_name, channel, log_message="Project event scan failed project=%s"
                    ):
                        return
                except Exception:
                    logger.exception("Project event scan failed project=%s", project_name)
                finally:
                    channel.ready_event.set()

                try:
                    await asyncio.wait_for(channel.scan_now.wait(), timeout=self.poll_interval)
                except TimeoutError:
                    # A hint that arrives after the timeout cancels the wait but before this coroutine resumes only
                    # leaves the event set, and is likewise rebuilt as a hint.
                    forced = channel.scan_now.is_set()
                else:
                    forced = True
                finally:
                    channel.scan_now.clear()
        except asyncio.CancelledError:
            raise

    def _apply_scan_result(
        self,
        project_name: str,
        channel: _ProjectChannel,
        snapshot: ProjectSnapshot,
        covered_sources: set[ProjectChangeSource],
    ) -> None:
        """Update channel state and broadcast changes on the event loop thread."""
        previous = channel.snapshot
        channel.snapshot = snapshot
        source = self._settled_source(channel, covered_sources)
        if previous is None or previous.fingerprint == snapshot.fingerprint:
            return

        changes = diff_snapshots(previous, snapshot)
        if not changes:
            return

        self._broadcast_changes(
            project_name,
            channel,
            fingerprint=snapshot.fingerprint,
            source=source,
            changes=changes,
        )

    def _build_snapshot_payload(
        self,
        project_name: str,
        channel: _ProjectChannel,
    ) -> dict[str, Any]:
        return {
            "project_name": project_name,
            "fingerprint": channel.snapshot.fingerprint if channel.snapshot is not None else "",
            "generated_at": _utc_now_iso(),
        }

    @classmethod
    def _settled_source(
        cls, channel: _ProjectChannel, covered_sources: set[ProjectChangeSource]
    ) -> ProjectChangeSource:
        """Origins of one read round: markers swapped out before the read, plus markers delivered during the read that
        are still kept for the next round.
        """
        return cls._resolve_batch_source(covered_sources | channel.pending_sources)

    @staticmethod
    def _resolve_batch_source(
        pending_sources: set[ProjectChangeSource],
    ) -> ProjectChangeSource:
        if "worker" in pending_sources:
            return "worker"
        if "webui" in pending_sources:
            return "webui"
        return "filesystem"
