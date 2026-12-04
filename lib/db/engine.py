"""Async engine and session factory configuration."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

# Suppress noisy pool/connection errors caused by SSE task cancellation.
# When an SSE client disconnects, Starlette cancels the response task.
# aiosqlite connections that are being returned to the pool at that moment
# fail with CancelledError or "no active connection" during rollback.
# These are harmless — the connection was going to be discarded anyway.
logging.getLogger("sqlalchemy.pool.impl").setLevel(logging.CRITICAL)


logger = logging.getLogger(__name__)

#: A callable opening an ``AsyncSession`` context (an ``async_sessionmaker`` or a test factory). YouReel fork: upstream
#: added this alias with its lazy-engine refactor (9d0b2f5ae, not taken); 0.39 code taken by the fork types its
#: session factories with it, so only the alias is carried here.
type AsyncSessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]

_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm")
_LEGACY_SQLITE_DB_NAME = ".arcreel.db"


def _adopt_legacy_sqlite_db(db_path: Path, legacy: Path) -> None:
    """When the data root only has the old-name default DB ``legacy``, rename it together with ``-wal`` / ``-shm`` to ``db_path``.

    ``-wal`` / ``-shm`` are renamed first and the main file last: if the old main file is still there the move is not
    finished, and after a crash midway the next resolution continues the move, so the WAL is never left under the old
    name. When both old and new main files exist, nothing is touched; only a warning is logged.
    """
    if not legacy.exists():
        return
    if db_path.exists():
        logger.warning("Default database %s already exists, the old database %s stays in place and is not used", db_path, legacy)
        return
    for suffix in _SQLITE_SIDECAR_SUFFIXES:
        with contextlib.suppress(FileNotFoundError):
            legacy.with_name(legacy.name + suffix).replace(db_path.with_name(db_path.name + suffix))
    with contextlib.suppress(FileNotFoundError):
        legacy.rename(db_path)
    logger.info("Default database file %s was renamed to %s", legacy, db_path)


def get_database_url() -> str:
    """Resolve DATABASE_URL from environment or default to SQLite.

    默认 SQLite 路径解析时顺带把旧布局的库文件改名过来；应用、alembic 与脚本都经过这里，
    不会有一方先在新文件名下建出空库。显式设置 ``DATABASE_URL`` 时不改名。
    """
    url = os.environ.get("DATABASE_URL", "").strip()
    if url:
        return url
    from lib.infra.data_root_layout import DataRootLayout

    layout = DataRootLayout.current()
    db_path = layout.sqlite_db_path
    _adopt_legacy_sqlite_db(db_path, layout.root / _LEGACY_SQLITE_DB_NAME)
    return f"sqlite+aiosqlite:///{db_path}"


def is_sqlite_backend() -> bool:
    """Check whether the configured backend is SQLite."""
    return get_database_url().startswith("sqlite")


def register_sqlite_functions(dbapi_conn) -> None:
    """SQLite's built-in lower only folds ASCII; search over ordinary Unicode letters matches PostgreSQL.

    Special folding of PostgreSQL locales (e.g. Greek final sigma, Turkish İ) is not emulated.
    """
    dbapi_conn.create_function(
        "lower", 1, lambda value: str(value).lower() if value is not None else None, deterministic=True
    )


def _create_engine():
    url = get_database_url()
    _is_sqlite = url.startswith("sqlite")

    connect_args = {}
    kwargs = {}
    if _is_sqlite:
        connect_args["timeout"] = 30
    else:
        kwargs.update(pool_size=10, max_overflow=20, pool_recycle=3600)

    engine = create_async_engine(
        url,
        echo=False,
        pool_pre_ping=True,
        connect_args=connect_args,
        **kwargs,
    )

    if _is_sqlite:

        @event.listens_for(engine.sync_engine, "connect")
        def _set_sqlite_pragma(dbapi_conn, connection_record):
            register_sqlite_functions(dbapi_conn)
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine


async_engine = _create_engine()

async_session_factory = async_sessionmaker(
    async_engine,
    expire_on_commit=False,
)


class _SafeSessionFactory:
    """A session factory whose context manager suppresses close() errors.

    When SSE clients disconnect, Starlette cancels the response task.
    aiosqlite connections that are mid-flight at that point raise
    ``OperationalError: no active connection`` during the implicit
    rollback inside ``AsyncSession.close()``.  This is harmless — the
    connection was going to be discarded anyway — so we swallow it.

    Usage is identical to ``async_session_factory``::

        async with safe_session_factory() as session:
            ...
    """

    def __call__(self) -> _SafeSessionContext:
        return _SafeSessionContext(async_session_factory())


class _SafeSessionContext:
    """Async context manager wrapping AsyncSession with safe close."""

    def __init__(self, session: AsyncSession):
        self._session = session

    async def __aenter__(self) -> AsyncSession:
        return self._session

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        with contextlib.suppress(OperationalError, asyncio.CancelledError):
            await self._session.close()
        return False


safe_session_factory = _SafeSessionFactory()


def dispose_pool() -> None:
    """Dispose the connection pool so a fresh event loop gets fresh connections.

    ``asyncio.run()`` creates a new event loop each time, but the module-level
    ``async_engine`` persists.  Stale pool connections may hold Futures bound
    to a now-closed loop, causing "Future attached to a different loop".
    Call this before ``asyncio.run()`` in sync wrappers.
    """
    async_engine.sync_engine.dispose()


async def get_async_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI Depends generator for per-request AsyncSession."""
    async with async_session_factory() as session:
        yield session
