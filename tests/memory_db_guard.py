"""Concurrent-write check on the in-memory SQLite shared connection.

``sqlite+aiosqlite:///:memory:`` uses StaticPool, and all sessions share the same DBAPI connection; each one's
"transaction" is only SQLAlchemy-level bookkeeping: one task's commit also commits another task's uncommitted
writes, a rollback undoes them too, and with heavy interleaving they block each other. Cases needing multiple
tasks writing at once should use the file DB fixture instead, with independent connections.

Check rule: when a task executes a write statement on one connection while another task's write transaction
opened on a different connection is not yet committed or rolled back, it is judged a concurrent write; it
also counts when the task that started the write transaction has ended but left the transaction unfinished.
Violations raise ``SharedMemoryDbConcurrentWrite`` directly at the write statement; when swallowed by a broad
exception catch in business code, ``raise_if_violated`` raises again when the engine closes. Sessions opened
nested in the same task are not concurrency.
"""

from __future__ import annotations

import asyncio
import re
import weakref
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.ext.asyncio import AsyncEngine

_WRITE_STATEMENT = re.compile(r"^\s*(INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE)


_GUARDS: weakref.WeakKeyDictionary[Engine, SharedConnectionWriteGuard] = weakref.WeakKeyDictionary()


class SharedMemoryDbConcurrentWrite(AssertionError):
    """Concurrent writes from multiple tasks occurred on the in-memory DB shared connection."""


def _current_task() -> asyncio.Task[Any] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


@dataclass
class SharedConnectionWriteGuard:
    """Concurrent-write check attached to an in-memory DB engine; ``file_fixture`` is the name of the file DB
    fixture suggested on violation.
    """

    file_fixture: str
    violations: list[str] = field(default_factory=list)
    _dirty: dict[Connection, asyncio.Task[Any] | None] = field(default_factory=dict)

    def _message(self, writer: asyncio.Task[Any] | None, holder: asyncio.Task[Any] | None) -> str:
        writer_name = writer.get_name() if writer is not None else "<无事件循环>"
        holder_name = holder.get_name() if holder is not None else "<无事件循环>"
        return (
            f"内存 SQLite 夹具的所有 session 共用同一个连接，任务 {writer_name} 写入时，任务 {holder_name} "
            f"的写事务尚未结束：一方提交或回滚会连带另一方，交错时会互相卡住。"
            f"多个任务同时写库的用例改用 `{self.file_fixture}` 夹具（文件库，每个连接独立）。"
        )

    def before_execute(self, conn: Connection, statement: str, context: Any) -> None:
        is_write = bool(context is not None and (context.isinsert or context.isupdate or context.isdelete)) or bool(
            _WRITE_STATEMENT.match(statement)
        )
        if not is_write:
            return
        writer = _current_task()
        for other, holder in self._dirty.items():
            if other is conn or holder is writer or holder is None:
                continue
            message = self._message(writer, holder)
            self.violations.append(message)
            raise SharedMemoryDbConcurrentWrite(message)
        self._dirty[conn] = writer

    def end_transaction(self, conn: Connection) -> None:
        self._dirty.pop(conn, None)

    def take_violations(self) -> list[str]:
        """Take the recorded violations; call it when the case asserted the violations itself, so they are not reported
        again when the engine closes.
        """
        taken, self.violations = self.violations, []
        return taken

    def raise_if_violated(self) -> None:
        if self.violations:
            raise SharedMemoryDbConcurrentWrite(self.violations[0])


def install_shared_connection_write_guard(engine: AsyncEngine, *, file_fixture: str) -> SharedConnectionWriteGuard:
    """Attach the concurrent-write check to an in-memory DB engine, returning the checker for ``raise_if_violated``
    at close.
    """
    guard = SharedConnectionWriteGuard(file_fixture=file_fixture)
    sync_engine = engine.sync_engine

    @event.listens_for(sync_engine, "before_cursor_execute")
    def _before_cursor_execute(conn, _cursor, statement, _parameters, context, _executemany):
        guard.before_execute(conn, statement, context)

    @event.listens_for(sync_engine, "commit")
    def _on_commit(conn):
        guard.end_transaction(conn)

    @event.listens_for(sync_engine, "rollback")
    def _on_rollback(conn):
        guard.end_transaction(conn)

    _GUARDS[sync_engine] = guard
    return guard


def guard_for(engine: AsyncEngine) -> SharedConnectionWriteGuard:
    """The checker attached to the in-memory DB fixture's engine."""
    return _GUARDS[engine.sync_engine]
