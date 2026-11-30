"""Make cancellations swallowed by dependency libraries take effect again in the task's own code.

When a task is inside an anyio task group or cancel scope (httpx enters the ``anyio.connect_tcp`` task group via
httpcore while connecting), if anyio cancels its own scope in the same scheduling round, an external ``Task.cancel()``
merges with it into one anyio cancellation that is swallowed entirely at the scope exit: the task keeps running and
``cancelling()`` stays non-zero.

Don't re-send ``cancel()`` repeatedly from outside: a re-issued cancellation would interrupt the wind-down the task
is doing inside ``asyncio.shield`` (closing the SQLAlchemy session and returning the connection), and the waiter
would return before the wind-down finishes. Instead the task calls :func:`raise_if_cancel_absorbed` at a checkpoint
after dependency library calls, and the waiter cancels only once and waits until the task ends.
"""

from __future__ import annotations

import asyncio


def raise_if_cancel_absorbed() -> None:
    """Raise ``CancelledError`` when the current task has a cancellation request that hasn't taken effect.

    Only called at the task's own checkpoints, where no cancellation is propagating: a non-zero ``cancelling()`` means the
    cancellation request was swallowed by a lower layer.
    """
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


__all__ = ["raise_if_cancel_absorbed"]
