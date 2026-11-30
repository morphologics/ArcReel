"""Weak-reference registry that hands out asyncio.Lock by string key (a shared primitive for in-process mutual
exclusion).
"""

from __future__ import annotations

import asyncio
import weakref


class KeyedLocks:
    """Requests with the same key share the same lock; when no coroutine holds or waits on it, the lock object is
    reclaimed automatically through the weak reference.

    Suitable for critical sections serialized by key (e.g. lazy session creation, creating a new session with the
    same idempotency key): the caller holds a strong reference during ``async with lock_for(key)``, keeping the lock
    alive; once the critical section exits and there are no more waiters it disappears from the registry
    automatically, so no key stays resident in memory forever.
    """

    def __init__(self) -> None:
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    def lock_for(self, key: str) -> asyncio.Lock:
        """Get the lock for this key, creating it if missing; concurrent callers get the same instance."""
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def discard(self, key: str) -> None:
        """Actively clear the lock reference for a key; waiters already holding the lock object are unaffected."""
        self._locks.pop(key, None)

    def __len__(self) -> int:
        return len(self._locks)

    def __contains__(self, key: str) -> bool:
        return key in self._locks
