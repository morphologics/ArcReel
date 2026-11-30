"""Cancellation hitting the disk write after the provider returns: observe the interleaving of cancellation and the write thread.

The rule is in docs/standards/backend.md "the settlement section after the provider returns is uninterruptible": when
cancellation lands during the write, the write thread finishes, the cancellation disappears, and the caller's subsequent
transcoding and artifact commit continue. The cases hold the write at a gate, cancel the task during the write, then release
it, and assert that the task ends normally and later steps run as usual.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path


class WriteGate:
    """Gate for the write thread: the thread sets ``started`` on entering the write and waits for ``release`` before continuing."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def block(self) -> None:
        self.started.set()
        if not self.release.wait(5):
            raise TimeoutError("写盘闸门未放行")


class GatedWritePath(type(Path())):
    """An ``output_path`` whose ``write_bytes`` is held at the gate.

    Injected as the request's input object; no production symbol is patched.
    """

    def attach(self, gate: WriteGate) -> GatedWritePath:
        self._gate = gate
        return self

    def write_bytes(self, data) -> int:
        self._gate.block()
        return super().write_bytes(data)

    def with_name(self, name: str) -> GatedWritePath:
        return super().with_name(name).attach(self._gate)


async def cancel_during_write(operation: Callable[[], Awaitable[object]], gate: WriteGate) -> list[str]:
    """Run ``operation``, cancel the task while its write thread is stuck, and after release return the record of later steps.

    A "later step" marker is appended after ``operation``, standing for the caller's transcoding and artifact commit. If the
    cancellation pierced the write section, the task ends with ``CancelledError``, which is raised here, and no later-step record appears.
    """
    steps: list[str] = []

    async def settle_then_commit() -> None:
        await operation()
        steps.append("follow-up")

    task = asyncio.create_task(settle_then_commit())
    try:
        assert await asyncio.to_thread(gate.started.wait, 5), "写盘线程未启动"
        task.cancel()
        # The thread round trip hands control back to the event loop; an interruptible implementation would end here.
        await asyncio.to_thread(lambda: None)
        assert not task.done(), "取消不得在写盘结算前结束任务"
    finally:
        gate.release.set()
    await asyncio.wait_for(task, 5)
    return steps
