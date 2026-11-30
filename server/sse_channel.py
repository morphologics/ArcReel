"""Parameterized subscribe-and-broadcast component: subscribe/unsubscribe, broadcast, idle heartbeat, overflow
handling.

The session stream (SessionManager) and the project event stream (ProjectEventService) share this component for SSE
fanout; all semantic differences between the two are expressed through parameters:

- Overflow policy: the session stream uses :class:`EvictNonCriticalAndSignal` (a critical message evicts one
  non-critical message; if still full, clear the queue and end that subscriber's stream; ending the stream is the
  reconnect signal), the project event stream uses :class:`DropSubscriber` (when the queue is full, remove the
  subscriber and end its stream; after reconnecting the client realigns from the initial snapshot).
- Optional first/last-subscriber lifecycle hooks (the project event stream uses them to start/stop the background
  scan).

The opening (the session stream's buffer replay, the project event stream's initial snapshot) is not part of the
component: atomicity of subscribing and the opening is guaranteed by the consumer holding a lock / synchronous
critical section (see docs/adr/0046).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any


class _IdleMarker:
    """Idle heartbeat marker: produced by :meth:`SseChannel.iterate` when no message arrives within idle_timeout.

    Consumers map it to their own heartbeat event (session stream ``Heartbeat``, project event stream ``{"type":
    "_idle"}``) and run their disconnect self-check on it. Compare by identity with the singleton ``IDLE``.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "IDLE"


IDLE = _IdleMarker()

# Overflow signal sentinel: injected by the overflow policy after clearing a removed subscriber's queue; iterate ends
# the stream on seeing it (ending the stream is the reconnect signal). Invisible outside the component; consumers only
# see the stream end.
_END_OF_STREAM = object()


def _end_stream(queue: asyncio.Queue) -> None:
    """清空 *queue* 并注入结束信号，让消费循环终止而非永久阻塞。"""
    while not queue.empty():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            break
    with contextlib.suppress(asyncio.QueueFull):
        queue.put_nowait(_END_OF_STREAM)


class EvictNonCriticalAndSignal:
    """Overflow policy: a critical message evicts one non-critical message; if still full, end that subscriber's
    stream.

    ``is_critical`` decides message criticality. When the queue is full, non-critical messages are silently dropped
    (the subscriber stays); a critical message first evicts one non-critical message from the queue to make room and
    retries; if the retry is still full (the queue is all critical messages), the subscriber is hopelessly behind:
    clear its queue and inject the overflow signal; :meth:`SseChannel.iterate` ends the stream on the signal, and
    the consumer recovers by reconnecting.
    """

    def __init__(self, *, is_critical: Callable[[Any], bool]) -> None:
        self._is_critical = is_critical

    def deliver(self, queue: asyncio.Queue, item: Any) -> bool:
        try:
            queue.put_nowait(item)
            return True
        except asyncio.QueueFull:
            if not self._is_critical(item):
                return True
        self._evict_one_non_critical(queue)
        try:
            queue.put_nowait(item)
            return True
        except asyncio.QueueFull:
            return False

    def finalize_removal(self, queue: asyncio.Queue) -> None:
        _end_stream(queue)

    def on_removed(self, count: int) -> None:
        pass

    def _evict_one_non_critical(self, queue: asyncio.Queue) -> None:
        """Remove one non-critical message from *queue* and put the rest back in original order."""
        temp: list[Any] = []
        evicted = False
        while not queue.empty():
            try:
                msg = queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not evicted and not self._is_critical(msg):
                evicted = True
                continue
            temp.append(msg)
        for msg in temp:
            try:
                queue.put_nowait(msg)
            except asyncio.QueueFull:
                break


class DropSubscriber:
    """Overflow policy: when the queue is full, remove the subscriber and end its stream.

    If the stream did not end, the client would only receive idle heartbeats and never reconnect, and all later
    events would be silently lost; after it ends the client reconnects and realigns from the initial snapshot,
    discarding the backlog. ``on_removed`` receives the number removed after a single broadcast removes subscribers
    (for logging).
    """

    def __init__(self, *, on_removed: Callable[[int], None] | None = None) -> None:
        self._on_removed = on_removed

    def deliver(self, queue: asyncio.Queue, item: Any) -> bool:
        try:
            queue.put_nowait(item)
            return True
        except asyncio.QueueFull:
            return False

    def finalize_removal(self, queue: asyncio.Queue) -> None:
        _end_stream(queue)

    def on_removed(self, count: int) -> None:
        if self._on_removed is not None:
            self._on_removed(count)


SseOverflowPolicy = EvictNonCriticalAndSignal | DropSubscriber


async def empty_stream() -> AsyncIterator[Any]:
    for item in ():
        yield item


class SseChannel:
    """Registry of a group of subscription queues + broadcast fanout.

    ``subscribe`` runs synchronously, so the consumer can take the opening snapshot and register the subscription
    within the same synchronous critical section, ensuring a seamless handoff from replay to live (the opening
    itself is not part of the component).
    """

    def __init__(
        self,
        *,
        overflow: SseOverflowPolicy,
        queue_maxsize: int = 100,
        on_first_subscriber: Callable[[], None] | None = None,
        on_last_subscriber: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._overflow = overflow
        self._queue_maxsize = queue_maxsize
        self._on_first_subscriber = on_first_subscriber
        self._on_last_subscriber = on_last_subscriber
        self._subscribers: set[asyncio.Queue] = set()

    @property
    def has_subscribers(self) -> bool:
        return bool(self._subscribers)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def subscribe(self) -> asyncio.Queue:
        """Register and return a new subscription queue.

        If the set was empty before registration, ``on_first_subscriber`` is triggered (called only after
        registration completes, so the hook can see the new subscriber; the project event stream's background scan
        uses has_subscribers to decide liveness).
        If the hook raises, the new queue is rolled back before re-raising: the caller gets no queue and cannot
        unsubscribe, so the queue must not linger in the set.
        """
        was_empty = not self._subscribers
        queue: asyncio.Queue = asyncio.Queue(maxsize=self._queue_maxsize)
        self._subscribers.add(queue)
        if was_empty and self._on_first_subscriber is not None:
            try:
                self._on_first_subscriber()
            except BaseException:
                self._subscribers.discard(queue)
                raise
        return queue

    async def unsubscribe(self, queue: asyncio.Queue) -> None:
        """Remove a subscription queue; if the set is empty after removal, trigger and await ``on_last_subscriber``.

        Triggered on "set empty after removal" rather than a strict 1->0 transition: a subscriber removed by
        overflow can still trigger the teardown when it later unsubscribes (overflow removal itself does not trigger
        the hook), so hook implementations must be idempotent.
        """
        self._subscribers.discard(queue)
        if not self._subscribers and self._on_last_subscriber is not None:
            await self._on_last_subscriber()

    def unsubscribe_nowait(self, queue: asyncio.Queue) -> bool:
        """Remove a subscription queue synchronously without triggering lifecycle hooks; returns whether no subscribers
        remain after removal.

        For cleanup paths that cannot ``await`` (e.g. during cancellation handling, where an await could be
        interrupted by a second cancel and leave the teardown half done); background task teardown is handled by the
        caller.
        """
        self._subscribers.discard(queue)
        return not self._subscribers

    def end_streams(self) -> None:
        for queue in self._subscribers:
            _end_stream(queue)
        self._subscribers.clear()

    def broadcast(self, item: Any) -> None:
        """Deliver *item* to all subscription queues; subscribers that fail delivery are removed per the overflow
        policy.
        """
        stale: list[asyncio.Queue] = [queue for queue in self._subscribers if not self._overflow.deliver(queue, item)]
        for queue in stale:
            self._overflow.finalize_removal(queue)
            self._subscribers.discard(queue)
        if stale:
            self._overflow.on_removed(len(stale))

    async def iterate(self, queue: asyncio.Queue, *, idle_timeout: float) -> AsyncIterator[Any]:
        """把订阅队列变为异步迭代器：逐条产出广播项，空闲时产出 :data:`IDLE`。

        本生成器刻意不带 ``finally`` 清理——退订由消费方的 async CM ``__aexit__``
        确定性执行（见 docs/adr/0046），裸生成器的 finally 只在 GC 时跑，正是
        该设计要避免的泄漏路径。
        """
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=idle_timeout)
            except TimeoutError:
                yield IDLE
                continue
            if item is _END_OF_STREAM:
                return
            yield item
