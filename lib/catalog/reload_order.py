"""Ordering of process-level loads: after each write commits, the whole table is re-read and loaded into catalog queries; of two concurrent re-reads, the one that started reading later wins."""

from __future__ import annotations

from collections.abc import Awaitable, Callable


class LatestReadWins:
    """When a read that started later has already been loaded, a read that started earlier does not load after it finishes.

    Two writes commit one after another and each re-reads the whole table: the read that started first may miss the later
    commit yet load later because it read slowly, swapping newer content back to old until the next write or restart.
    The read that started later certainly saw the commit of the earlier-started one, so skipping the older result loses nothing.
    """

    def __init__(self) -> None:
        self._started = 0
        self._installed = -1

    async def reload[T](self, read: Callable[[], Awaitable[T]], install: Callable[[T], None]) -> None:
        ticket = self._started
        self._started += 1
        loaded = await read()
        if ticket < self._installed:
            return
        self._installed = ticket
        install(loaded)
