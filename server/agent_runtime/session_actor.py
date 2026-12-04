"""SessionActor: one dedicated asyncio task per session, wrapping all protocol calls of ClaudeSDKClient.

Design decision: docs/adr/0028-session-actor-single-task-serialization.md
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any, Literal, assert_never

from server.agent_runtime import sdk_frames
from server.agent_runtime.sdk_frames import CommandLifecycle


class _ActorClosed(Exception):
    """Sentinel: the actor has exited (normally or abnormally); remaining commands in the queue are marked as error
              with this.
    """


class MessageStreamClosed(Exception):
    """The SDK message stream has terminated (CLI exited); the session is no longer usable."""


async def _single_message(message: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
    """Wrap one user message frame into a stream accepted by ``client.query``: only the stream form writes the frame
    (including uuid) to the CLI as is.
    """
    yield message


@dataclass
class SessionCommand:
    type: Literal["query", "interrupt", "cancel", "set_model", "get_context_usage", "disconnect"]
    message: dict[str, Any] | None = None
    message_uuid: str | None = None
    model: str | None = None
    # Result of cancel: True means withdrawn from the CLI queue, False means the CLI already took it or never received
    # this message
    cancelled: bool | None = None
    context_usage: dict[str, Any] | None = None
    max_wait_seconds: float | None = None
    session_id: str = "default"
    # Interrupt the current turn before disconnect: set by the session layer while the session is still running
    interrupt_first: bool = False
    # Command handled: query has been written to the CLI input stream (which does not mean the CLI has started
    # processing it), or interrupt / cancel / disconnect has executed
    done: asyncio.Event = field(default_factory=asyncio.Event)
    error: BaseException | None = None

    def complete(self, error: BaseException | None = None) -> None:
        """Wake the waiter, optionally carrying an error; every completion path goes through here."""
        if error is not None:
            self.error = error
        self.done.set()


OnMessage = Callable[[Any], None]
OnCommandLifecycle = Callable[[CommandLifecycle], None]
ClientFactory = Callable[[], AbstractAsyncContextManager[Any]]


class _MessagePump:
    """Continuously read the raw frame stream of the SDK Query and parse each frame into an SDK message or
    CommandLifecycle.

    Frames the SDK parser does not recognize are dropped, consistent with ``ClaudeSDKClient.receive_messages()``;
    when the frame stream ends (CLI exit), the read raises ``MessageStreamClosed``.

    At most one read task is in flight at a time, reused across idle periods and turns and only cancelled when the
    actor exits: repeatedly cancelling and recreating would drop a message that just arrived inside the cancelled
    task.
    """

    def __init__(self, client: Any):
        self._client = client
        self._frames: AsyncIterator[dict[str, Any]] | None = None
        self._task: asyncio.Task[Any] | None = None

    def arm(self) -> asyncio.Task[Any]:
        """Return the in-flight read task, creating one if none."""
        if self._task is None:
            self._task = asyncio.create_task(self._next(), name="actor-recv")
        return self._task

    def take(self) -> Any:
        """Take the result of a completed read task: an SDK message or CommandLifecycle; read exceptions are raised as
        is.
        """
        task, self._task = self._task, None
        assert task is not None
        return task.result()

    def cancel(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()

    async def _next(self) -> Any:
        frames = self._frames
        if frames is None:
            frames = self._frames = sdk_frames.raw_frames(self._client)
        while True:
            try:
                frame = await anext(frames)
            except StopAsyncIteration:
                # Exit the actor so the session layer gets the exit notification and finishes up in the final state;
                # if it stayed waiting for commands, later queries would be sent to a client that no longer has a CLI.
                raise MessageStreamClosed("SDK message stream closed") from None
            item = sdk_frames.parse_frame(frame)
            if item is not None:
                return item


class SessionActor:
    """A single task owns one ClaudeSDKClient; all SDK operations run in the same async context.

    The actor does not match queries with results: user messages are always sent to the CLI immediately, and the CLI
    queues them, merges them into the current turn or starts a new turn; a result only means one turn ended. Whether
    a turn is in flight is decided by the session layer from the session state the CLI reports.
    """

    def __init__(
        self,
        client_factory: ClientFactory,
        on_message: OnMessage,
        on_command_lifecycle: OnCommandLifecycle | None = None,
        *,
        disconnect_interrupt_timeout: float = 3.0,
    ):
        self._client_factory = client_factory
        self._on_message = on_message
        # Where the CLI reports a user message went (queued, merged into a turn, withdrawn, etc.); delivered in frame
        # order inside the actor task together with on_message; dropped when not provided.
        self._on_command_lifecycle = on_command_lifecycle
        self._disconnect_interrupt_timeout = disconnect_interrupt_timeout
        self._cmd_queue: asyncio.Queue[SessionCommand] = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._started: asyncio.Event = asyncio.Event()
        self._fatal: BaseException | None = None

    async def start(self) -> None:
        """Start the actor task; returns only once connect succeeds or fails fast."""
        assert self._task is None, "SessionActor.start() must not be called re-entrantly"
        self._task = asyncio.create_task(self._run(), name="session-actor")
        started_task = asyncio.create_task(self._started.wait())
        try:
            await asyncio.wait(
                {started_task, self._task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            if not started_task.done():
                started_task.cancel()
        fatal = self._fatal
        if fatal is not None:
            raise fatal

    async def _run(self) -> None:
        try:
            async with self._client_factory() as client:
                self._started.set()
                await self._command_loop(client)
        except BaseException as exc:
            self._fatal = exc
            raise
        finally:
            self._drain_pending_commands(self._closed_error())

    def _closed_error(self) -> BaseException:
        """Completion value for unhandled commands after the actor exits: on exception exit reuse that exception; when
        cancelled or on normal exit, report that the actor is closed.

        Cancellation is the actor's own control flow and must not be handed to the caller: when the caller does
        ``raise cmd.error`` in another task, ``CancelledError`` would slip past ``except Exception`` and propagate
        all the way out of the HTTP request.
        """
        fatal = self._fatal
        return _ActorClosed() if fatal is None else self._as_closed_error(fatal)

    @staticmethod
    def _as_closed_error(exc: BaseException) -> BaseException:
        """Completion value given to the caller: cancellation becomes "actor closed", other exceptions as is."""
        return _ActorClosed() if isinstance(exc, asyncio.CancelledError) else exc

    async def _command_loop(self, client: Any) -> None:
        """Interleave consumption of the message stream and the command queue in the same task until disconnect.

        The message stream is read continuously for the lifetime of the session, not started and stopped with
        queries: after a background task completes, the CLI starts a new turn on its own without a query, and
        stopping reads while idle would leave that turn stuck in the SDK buffer until the next query reads it.
        """
        pump = _MessagePump(client)
        cmd_task: asyncio.Task[SessionCommand] | None = None
        try:
            while True:
                if cmd_task is None:
                    cmd_task = asyncio.create_task(self._cmd_queue.get(), name="actor-cmd")
                msg_task = pump.arm()
                done, _ = await asyncio.wait({cmd_task, msg_task}, return_when=asyncio.FIRST_COMPLETED)

                if msg_task in done:
                    item = pump.take()
                    if isinstance(item, CommandLifecycle):
                        if self._on_command_lifecycle is not None:
                            self._on_command_lifecycle(item)
                    else:
                        self._on_message(item)

                if cmd_task not in done:
                    continue
                cmd, cmd_task = cmd_task.result(), None
                if await self._dispatch(client, cmd):
                    return
        finally:
            pump.cancel()
            if cmd_task is not None:
                if not cmd_task.done():
                    cmd_task.cancel()
                elif not cmd_task.cancelled() and cmd_task.exception() is None:
                    # Commands taken in the same round as a message stream exception and not yet handled: not
                    # releasing them would hang the callers
                    cmd_task.result().complete(self._closed_error())

    async def _dispatch(self, client: Any, cmd: SessionCommand) -> bool:
        """Run one dequeued command and make sure it is completed on every exit path. Returns True for disconnect,
        meaning the command loop should exit.

        Once dequeued, the command is out of reach of the queue cleanup; when the handler raises or the actor is
        cancelled, only this place can wake the waiter. Commands the handler completed itself (non-fatal withdrawal
        failures) keep their value; other normal returns close as success; exception exits attach that exception; if
        the actor is cancelled, report actor closed, and the exception propagates as usual so the actor exits.
        """
        try:
            if cmd.type == "disconnect":
                if cmd.interrupt_first:
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(self._disconnect_interrupt_timeout):
                            await client.interrupt()
            elif cmd.type == "interrupt":
                await client.interrupt()
            elif cmd.type == "query":
                assert cmd.message is not None
                await client.query(_single_message(cmd.message), session_id=cmd.session_id)
            elif cmd.type == "cancel":
                await self._cancel_message(client, cmd)
            elif cmd.type == "set_model":
                await self._set_model(client, cmd)
            elif cmd.type == "get_context_usage":
                await self._get_context_usage(client, cmd)
            else:
                assert_never(cmd.type)
        except BaseException as exc:
            if not cmd.done.is_set():
                cmd.complete(self._as_closed_error(exc))
            raise
        if not cmd.done.is_set():
            cmd.complete()
        return cmd.type == "disconnect"

    @staticmethod
    async def _set_model(client: Any, cmd: SessionCommand) -> None:
        """A failed hot switch of the main-conversation model is reported only to the caller: the message stream stays and the old state is unchanged."""
        try:
            await client.set_model(cmd.model)
        except Exception as exc:
            cmd.complete(exc)

    @staticmethod
    async def _get_context_usage(client: Any, cmd: SessionCommand) -> None:
        """A failed or timed-out query of the SDK context-window usage is reported only to the caller: the message stream and the session stay alive."""
        if cmd.done.is_set():
            return
        getter: Any = getattr(client, "get_context_usage", None)
        if getter is None:
            cmd.context_usage = None
            return
        try:
            if cmd.max_wait_seconds is not None:
                async with asyncio.timeout(cmd.max_wait_seconds):
                    raw = await getter()
            else:
                raw = await getter()
            cmd.context_usage = dict(raw) if isinstance(raw, Mapping) else None
        except Exception as exc:
            cmd.complete(exc)

    @staticmethod
    async def _cancel_message(client: Any, cmd: SessionCommand) -> None:
        """Withdrawal failures (CLI error, control request timeout) are only reported to the caller: the message stream
        is still there and the session remains usable.
        """
        assert cmd.message_uuid is not None
        try:
            cmd.cancelled = await sdk_frames.cancel_async_message(client, cmd.message_uuid)
        except Exception as exc:
            cmd.complete(exc)

    async def enqueue(self, cmd: SessionCommand) -> None:
        if self._task is not None and self._task.done():
            cmd.complete(self._closed_error())
            return
        await self._cmd_queue.put(cmd)

    def _drain_pending_commands(self, exc: BaseException) -> None:
        while not self._cmd_queue.empty():
            try:
                cmd = self._cmd_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not cmd.done.is_set():
                cmd.complete(exc)

    @property
    def task(self) -> asyncio.Task | None:
        """Underlying actor task; None before start()."""
        return self._task

    def add_done_callback(self, callback: Callable[[asyncio.Task], None]) -> None:
        """Register a callback on the actor task. No-op if task not started yet."""
        if self._task is not None:
            self._task.add_done_callback(callback)

    async def wait(self) -> None:
        """Wait for the actor without cancelling it when the waiter is cancelled."""
        task = self._task
        if task is None:
            return
        if not task.done():
            await asyncio.wait({task})
        if not task.cancelled():
            _ = task.exception()

    async def cancel_and_wait(self) -> None:
        """Cancel the actor task and wait for it to finish."""
        if self._task is None or self._task.done():
            return
        self._task.cancel()
        with contextlib.suppress(BaseException):
            _ = await self._task  # result intentionally discarded
