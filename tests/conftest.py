"""Shared pytest fixtures for the ArcReel test suite.

本文件只放 fixture、收集期钩子与会话启动期的定向选择校验，不被任何模块 import；
替身实现放在 `tests/fakes.py`，测试输入构造器放在 `tests/factories.py`。

DB fixture 一律派生自唯一的 engine 构造点 `make_test_engine`：

- `session_factory` / `async_session` 方言感知，`DATABASE_URL` 指向 PostgreSQL 时走真实 PostgreSQL；
  `concurrent_session_factory` 同样方言感知，并为 SQLite 提供允许独立连接的 WAL 文件库；
  `file_session_factory` 恒为文件 SQLite，消费方是标了 `sqlite_only` 的边界用例。
  四者由 `pytest_collection_modifyitems` 注入 `uses_db`，构成需要数据库的选择集；
  PostgreSQL 兼容 job 取其中 `uses_db and not sqlite_only` 的部分。
- `db_engine` / `db_session` / `db_factory`（内存）与 `file_db_factory`（文件）固定走 SQLite、
  不带 `uses_db`，供不进该选择集的 models 与 repositories 单测使用。
- 唯一的例外是 `async_session` 的 PostgreSQL 分支：它绑定 CI job 已 `alembic upgrade head` 建好的
  public schema，隔离原语是外层事务 + SAVEPOINT，与 `make_test_engine` 的 per-test schema +
  `create_all` 不同，故自建 engine。
"""

from __future__ import annotations

import os

# YouReel: the production default locale is English; upstream's tests are written against the Chinese default, so the
# suite runs with "zh" (set before any lib.i18n import). tests/unit/lib/i18n/test_youreel_default_locale.py checks "en".
os.environ.setdefault("ARCREEL_DEFAULT_LOCALE", "zh")

import asyncio
import atexit
import functools
import ipaddress
import json
import os
import shutil
import socket
import sys
import tempfile
import uuid as _uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
# The same entry point pytest uses at collection time to resolve positional command-line arguments and raise
# UsageError for missing ones; `pytest_sessionstart` below reuses it so session-start validation matches collection.
from _pytest.main import resolve_collection_argument
from sqlalchemy import create_mock_engine, event, pool, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from tests.memory_db_guard import install_shared_connection_write_guard

# The module-level engine of `lib.db.engine` binds to `DATABASE_URL` at import time and is never rebuilt in the
# process, so the override must happen before any import below that reaches that module. If not set explicitly it
# lands in `projects/arcreel.db` at the repo root: one file shared by several xdist workers, with the schema built
# only incidentally by whichever test runs first, so tests have hidden ordering dependencies. Pin it to a temp DB
# owned by this process, with the schema built explicitly by `shared_db_schema`. Stay out of it when DATABASE_URL is
# given from outside (the postgres-compat job, alembic tests that monkeypatch it per test).
# xdist workers inherit environ from the controller, including the URL written here;
# `_OWNED_DB_MARKER` lets a worker recognize "minted by the tests, not given from outside" and mint its own, so each
# process owns its DB.
#
_OWNED_DB_MARKER = "ARCREEL_TEST_OWNED_DB"
_OWNED_TEST_DB_DIR: str | None = None
_OWNED_TEST_DB_OWNER_PID = os.getpid()


def _remove_owned_test_db_dir() -> None:
    """fork 子进程继承 atexit 回调，只有创建者可回收临时库。"""
    if _OWNED_TEST_DB_DIR is None or os.getpid() != _OWNED_TEST_DB_OWNER_PID:
        return
    shutil.rmtree(_OWNED_TEST_DB_DIR, ignore_errors=True)


if not os.environ.get("DATABASE_URL", "").strip() or os.environ.get(_OWNED_DB_MARKER) == "1":
    _OWNED_TEST_DB_DIR = tempfile.mkdtemp(prefix="arcreel-test-db-")
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_OWNED_TEST_DB_DIR}/arcreel.db"
    os.environ[_OWNED_DB_MARKER] = "1"
    # Cleanup hangs off atexit rather than fixture teardown: `--collect-only` (CI's classification marker gate) and
    # collection-time interruption only import conftest and run no fixtures.
    atexit.register(_remove_owned_test_db_dir)

# Same for the data root and the Claude SDK config dir: the defaults are `projects/` at the repo root and the user's
# `~/.claude`, and layout migration moves directories and changes session dirs on them. Importing `server.app` at
# collection time creates the Assistant service singleton and fixes it to the data root at that moment, so they must
# be pinned to process-owned temp dirs before any import; each test is then switched to its own empty data root by
# `isolated_data_root`.
_OWNED_TEST_HOME_DIR = tempfile.mkdtemp(prefix="arcreel-test-home-")
os.environ["ARCREEL_DATA_DIR"] = str(Path(_OWNED_TEST_HOME_DIR) / "data")
os.environ["HYPOTHESIS_STORAGE_DIRECTORY"] = str(Path(_OWNED_TEST_HOME_DIR) / "hypothesis")
os.environ["CLAUDE_CONFIG_DIR"] = str(Path(_OWNED_TEST_HOME_DIR) / "claude-config")
os.environ.pop("AI_ANIME_PROJECTS", None)
# A deployment's engine token (server/engine_token.py) would turn every test request into a 401; the tests that need
# it set it themselves.
os.environ.pop("ENGINE_PROXY_TOKEN", None)

# Without AUTH_TOKEN_SECRET, lifespan reads or generates the signing key from the data root at startup and then caches
# it in the process. Tests that issue tokens without lifespan read/write the key file on the event loop the first time,
# and the cache is shared across tests, so which test hits the first read/write depends on execution order. Pin a
# fixed value; tests that verify key persistence delenv it themselves.
if not os.environ.get("AUTH_TOKEN_SECRET"):
    os.environ["AUTH_TOKEN_SECRET"] = "arcreel-test-token-secret-0123456789abcdef"

# On `import lib`, `lib.infra.env_init` reads .env: with no .env at the project root it walks upward, so a worktree
# under `.worktrees/` reads the main checkout's .env, whose provider keys make lifespan tests get stopped by the
# startup key check. Test results should not depend on a .env inside or outside the checkout, so the whole test
# process (and its children) does not read .env; tests that verify the read rules delenv it themselves.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

# lifespan's `ensure_auth_password` generates a password when AUTH_PASSWORD is unset and writes it back to the project
# root's .env. Pin a fixed value so lifespan tests that do not replace this step no longer rewrite the repo's .env;
# tests that verify generation and write-back clear AUTH_PASSWORD themselves and pass an env_path under tmp.
if not os.environ.get("AUTH_PASSWORD"):
    os.environ["AUTH_PASSWORD"] = "arcreel-test-password"


def _remove_owned_test_home_dir() -> None:
    """Clean up only in the process that created the temp dir (pid guard for the same reason as
    ``_remove_owned_test_db_dir``).
    """
    if os.getpid() == _OWNED_TEST_DB_OWNER_PID:
        shutil.rmtree(_OWNED_TEST_HOME_DIR, ignore_errors=True)


atexit.register(_remove_owned_test_home_dir)

from lib.db.base import Base
from lib.db.engine import register_sqlite_functions

if TYPE_CHECKING:
    from lib.generation.video_request_facts import VideoRequestFacts, VideoRequestFactsFailure
    from server.agent_runtime.session_manager import SessionManager
    from server.agent_runtime.session_store import SessionMetaStore

pytest_plugins = ["tests.blocking_guard", "tests.hang_watchdog", "tests.invariant_profiles"]


@pytest.fixture
def set_admission_video_request_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[VideoRequestFacts | VideoRequestFactsFailure], None]:
    """Make batch admission consume the video request facts the test provides explicitly."""
    from server.services.admission import video_batch_admission

    def configure(facts: VideoRequestFacts | VideoRequestFactsFailure) -> None:
        monkeypatch.setattr(video_batch_admission, "read_video_request_facts", AsyncMock(return_value=facts))

        async def pair(_project, *, include_end_frame=False, **_kwargs):
            return facts, facts if include_end_frame else None

        monkeypatch.setattr(video_batch_admission, "read_video_facts_pair", AsyncMock(side_effect=pair))

    return configure


type VideoRequestFactsResult = VideoRequestFacts | VideoRequestFactsFailure


@pytest.fixture
def set_video_request_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[VideoRequestFactsResult | Mapping[str, VideoRequestFactsResult]], None]:
    """Make video-capability consumers read fact results built by the test, while evaluation tests still use the real
    resolver.

    With a single result, every bucket gets the same one; with a mapping keyed by task-type bucket (``"i2v"`` /
    ``"r2v"``), answer per bucket, for consumer tests where the two buckets are configured differently.
    """
    from lib.generation import video_request_facts as facts_mod
    from lib.script import script_generator
    from lib.script.reference_video import request_projection
    from lib.video_runtime import resolution as video_resolution
    from server.services.admission import cost_estimation
    from server.services.tasks import video_caps

    def configure(facts: VideoRequestFactsResult | Mapping[str, VideoRequestFactsResult]) -> None:
        by_bucket = dict(facts) if isinstance(facts, Mapping) else None

        def _pick(generation_type: str) -> VideoRequestFactsResult:
            if by_bucket is not None:
                return by_bucket[generation_type]
            assert not isinstance(facts, Mapping)
            return facts

        async def evaluate(_project, *, generation_type="i2v", **_kwargs):
            return _pick(generation_type)

        async def evaluate_pair(_project, *, generation_type="i2v", include_end_frame=False, **_kwargs):
            result = _pick(generation_type)
            return result, result if include_end_frame else None

        def sync_evaluate(_snapshot, _project, *, generation_type="i2v", **_kwargs):
            return _pick(generation_type)

        fake = AsyncMock(side_effect=evaluate) if by_bucket is not None else AsyncMock(return_value=facts)
        fake_pair = AsyncMock(side_effect=evaluate_pair)
        for consumer in (video_resolution, script_generator, request_projection, video_caps):
            monkeypatch.setattr(consumer, "read_video_request_facts", fake)
        monkeypatch.setattr(cost_estimation, "read_video_facts_pair", fake_pair)
        monkeypatch.setattr(facts_mod, "snapshot_video_request_facts", sync_evaluate)

        orig_read_bucket = video_resolution.VideoRuntime.read_bucket

        async def _read_bucket(self, project, bucket, *, payload=None):
            if hasattr(self.resolver, "fake_video_read_snapshot"):
                return self.resolver.fake_video_read_snapshot(project, bucket)
            return await orig_read_bucket(self, project, bucket, payload=payload)

        from tests.fakes import use_video_read_bucket

        use_video_read_bucket(monkeypatch, _read_bucket)

    return configure


@pytest.fixture
def video_request_facts(set_video_request_facts) -> None:
    """Provide a fixed i2v tier for consumer tests that do not care about duration branches."""
    from tests.factories import make_video_request_facts

    set_video_request_facts(make_video_request_facts(route="reference_video", generation_type="i2v"))


@pytest.fixture
def set_error_handler_sessions(monkeypatch: pytest.MonkeyPatch) -> Callable[[async_sessionmaker[AsyncSession]], None]:
    """Make the app-level error handler use the test's session factory when loading the display-name catalog.

    The error handler gets no dependency injection and opens its own session (see
    ``server.i18n.request_display_names``), which ``dependency_overrides[get_async_session]`` does not reach.
    """
    from server import i18n

    def configure(sessions: async_sessionmaker[AsyncSession]) -> None:
        monkeypatch.setattr(i18n, "async_session_factory", sessions)

    return configure


def _discard_pooled_connections_in_forked_child() -> None:
    """fork 出的子进程丢弃模块级 engine 池里从父进程继承的连接。

    aiosqlite 每个连接由一条专属工作线程驱动，fork 只复制调用线程，子进程里池中
    连接的工作线程不存在，经它发出的任何查询都永远等不到结果。``close=False``
    只丢引用不关连接，父进程可继续使用原连接。
    """
    engine_module = sys.modules.get("lib.db.engine")
    if engine_module is None:
        return
    engine_module.async_engine.sync_engine.dispose(close=False)


_fork_hook_registered = False


@pytest.fixture(scope="session", autouse=True)
def discard_pooled_connections_after_fork() -> None:
    """fork 钩子不可注销，同一进程内的多个 pytest 会话共用一次注册。"""
    global _fork_hook_registered
    if _fork_hook_registered or not hasattr(os, "register_at_fork"):
        return
    os.register_at_fork(after_in_child=_discard_pooled_connections_in_forked_child)
    _fork_hook_registered = True


@pytest.fixture(autouse=True)
def isolated_data_root(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """Each test uses an empty temp data root by default.

    ``app_data_dir()`` and ``get_project_manager()`` are cached in the process; clear them before and after each test,
    so that after a test setenvs ``ARCREEL_DATA_DIR`` itself, the first call resolves the new value. Autouse fixtures that
    import app modules must declare a dependency on this fixture so that resolution triggered meanwhile lands on the temp
    root.
    """
    from lib.infra.app_data_dir import reset_for_tests
    from lib.project.project_manager import reset_project_manager_for_tests

    monkeypatch.setenv("ARCREEL_DATA_DIR", str(tmp_path_factory.mktemp("data-root")))
    reset_for_tests()
    reset_project_manager_for_tests()
    yield
    reset_for_tests()
    reset_project_manager_for_tests()


_TEST_CATALOG_FILE = Path(__file__).parent / "fixtures" / "catalog.json"


@functools.cache
def _test_catalog_data():
    """测试目录数据：进程内只读一次，各用例共用同一个对象，目录查询的索引缓存因此跨用例有效。"""
    from arcreel_catalog_core import parse_catalog

    return parse_catalog(json.loads(_TEST_CATALOG_FILE.read_text(encoding="utf-8")))


@pytest.fixture(autouse=True)
def use_test_catalog_data(monkeypatch):
    """目录查询读测试目录数据 ``tests/fixtures/catalog.json``，不读出厂快照。

    出厂快照由发版 PR 刷新成目录数据仓库的最新数据，那边改数据时不跑本仓的测试；用例若读出厂快照，
    数据一变就在发版 PR 上失败。用例自己装入的目录数据（``install_catalog``）在本 fixture 之后生效。
    只有 ``tests/unit/lib/catalog/test_factory_snapshot.py`` 换回出厂快照，核对它本身的格式与可加载性。

    生命周期判定的「今天」同时固定为这份数据的数据集日期：数据冻结后，其中登记的关停日期不能随真实日期到来而让
    用例改判已下线。需要跨过关停日期的用例自己调用 ``set_catalog_today``。
    """
    from tests.catalog_support import install_catalog, set_catalog_today

    data = _test_catalog_data()
    install_catalog(monkeypatch, data)
    set_catalog_today(monkeypatch, datetime.fromisoformat(data.dataset_version).date())


@pytest.fixture(autouse=True)
def installed_bare_provider_models():
    """v19→v20 迁移的补全来源换成测试目录此刻的推荐（不查停用状态），用例结束后还原。

    生产环境由应用启动装入升级前的推荐（``lib.config.pre_upgrade_recommendations``）；只走迁移链、不起应用的用例
    没有这一步。要验证补全来源本身的用例自己装入（``install_bare_provider_models``）或传入。
    """
    from lib.catalog import query as catalog
    from lib.project.project_migrations import v19_to_v20_bare_provider_models as v19_to_v20

    previous = v19_to_v20.installed_bare_provider_models()
    v19_to_v20.install_bare_provider_models(catalog.default_model)
    yield
    v19_to_v20.install_bare_provider_models(previous)


@pytest.fixture
def app_lifespan_stubs(isolated_data_root, monkeypatch):
    """真实应用 lifespan 用例跳过宿主沙箱探测，用可取消的空循环替代后台轮询。"""
    import server.app as app_module
    from lib.asset_library import ingest
    from lib.material import maintenance

    def start_offline(*args, **kwargs) -> asyncio.Task[bool]:
        return asyncio.get_running_loop().create_task(asyncio.Event().wait(), name="catalog-official-sync-offline")

    class _IdleRunner(ingest.AssetIngestRunner):
        async def _loop(self) -> None:
            await asyncio.Event().wait()

    def start_idle(session_factory) -> ingest.AssetIngestRunner:
        runner = _IdleRunner(session_factory)
        runner.start()
        return runner

    class _IdleMaintenance(maintenance.MaterialMaintenance):
        async def _loop(self) -> None:
            await asyncio.Event().wait()

    def start_idle_maintenance(
        session_factory, projects_dir, deleted_projects_dir=None, data_root=None
    ) -> maintenance.MaterialMaintenance:
        runner = _IdleMaintenance(session_factory, projects_dir, deleted_projects_dir, data_root)
        runner.start()
        return runner

    monkeypatch.setattr(app_module, "check_sandbox_available", lambda: True)
    monkeypatch.setattr(app_module, "start_official_sync", start_offline)
    monkeypatch.setattr(app_module, "start_asset_ingest", start_idle)
    monkeypatch.setattr(app_module, "start_material_maintenance", start_idle_maintenance)


#: The address every hostname resolves to in tests (TEST-NET-3, a public, non-routable range).
_OFFLINE_DNS_ADDRESS = "203.0.113.10"


def _is_localhost(host: str | bytes) -> bool:
    return host.lower() in ("localhost", b"localhost")


def _parse_ip(host: str | bytes) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host.decode() if isinstance(host, bytes) else host)
    except ValueError:
        return None


def _is_loopback_host(host: object) -> bool:
    if not isinstance(host, (str, bytes)):
        return False
    if _is_localhost(host):
        return True
    ip = _parse_ip(host)
    return ip is not None and ip.is_loopback


def _block_outbound_network(address: object) -> None:
    raise AssertionError(
        f"Non-loopback network blocked for {address!r}. "
        "Use a network test double or a loopback server. Put live external requests in tests/e2e/."
    )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item):
    """Guard Python socket calls across the entire test, including fixture setup and teardown."""
    if item.get_closest_marker("e2e") is not None:
        return (yield)

    unix_socket_family = getattr(socket, "AF_UNIX", None)

    def check_destination(sock: socket.socket, address: object) -> None:
        if sock.family == unix_socket_family:
            return
        if isinstance(address, tuple) and address and _is_loopback_host(address[0]):
            return
        _block_outbound_network(address)

    def guard_connect(connect):
        def checked_connect(sock, address, /):
            check_destination(sock, address)
            return connect(sock, address)

        return checked_connect

    sendto = socket.socket.sendto
    getaddrinfo = socket.getaddrinfo
    gethostbyname = socket.gethostbyname
    getnameinfo = socket.getnameinfo

    def checked_sendto(sock, data, *args):
        if args:
            check_destination(sock, args[-1])
        return sendto(sock, data, *args)

    def checked_getaddrinfo(host, port, *args, **kwargs):
        if host is not None and not _is_localhost(host) and _parse_ip(host) is None:
            _block_outbound_network(host)
        return getaddrinfo(host, port, *args, **kwargs)

    def checked_gethostbyname(host, /):
        if not _is_localhost(host) and not isinstance(_parse_ip(host), ipaddress.IPv4Address):
            _block_outbound_network(host)
        return gethostbyname(host)

    def guard_host_lookup(lookup):
        def checked_lookup(host, /):
            if not _is_loopback_host(host):
                _block_outbound_network(host)
            return lookup(host)

        return checked_lookup

    def checked_getnameinfo(address, flags, /):
        numeric_flags = socket.NI_NUMERICHOST | socket.NI_NUMERICSERV
        if flags & numeric_flags != numeric_flags and not (
            isinstance(address, tuple) and address and _is_loopback_host(address[0])
        ):
            _block_outbound_network(address)
        return getnameinfo(address, flags)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", guard_connect(socket.socket.connect))
        patch.setattr(socket.socket, "connect_ex", guard_connect(socket.socket.connect_ex))
        patch.setattr(socket.socket, "sendto", checked_sendto)
        patch.setattr(socket, "getaddrinfo", checked_getaddrinfo)
        patch.setattr(socket, "gethostbyname", checked_gethostbyname)
        patch.setattr(socket, "gethostbyname_ex", guard_host_lookup(socket.gethostbyname_ex))
        patch.setattr(socket, "gethostbyaddr", guard_host_lookup(socket.gethostbyaddr))
        patch.setattr(socket, "getnameinfo", checked_getnameinfo)
        if hasattr(socket.socket, "sendmsg"):
            sendmsg = socket.socket.sendmsg

            def checked_sendmsg(sock, buffers, ancdata=(), flags=0, address=None, /):
                if address is not None:
                    check_destination(sock, address)
                return sendmsg(sock, buffers, ancdata, flags, address)

            patch.setattr(socket.socket, "sendmsg", checked_sendmsg)
        return (yield)


@pytest.fixture(autouse=True)
def offline_dns(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    """The event loop's ``getaddrinfo`` answers ``_OFFLINE_DNS_ADDRESS`` for any hostname and sends no real DNS query.

    The artifact download entry resolves the target host before each request; outbound traffic is intercepted by respx
    at the transport layer, but the resolution step would still hit the local resolver. IP literals and ``localhost``
    (local database, test servers) still resolve for real.
    """
    if request.node.get_closest_marker("e2e") is not None:
        return

    real_getaddrinfo = asyncio.base_events.BaseEventLoop.getaddrinfo

    async def getaddrinfo(self, host, port, *args, **kwargs):
        if host is None or _is_localhost(host) or _parse_ip(host) is not None:
            return await real_getaddrinfo(self, host, port, *args, **kwargs)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (_OFFLINE_DNS_ADDRESS, port or 0))]

    monkeypatch.setattr(asyncio.base_events.BaseEventLoop, "getaddrinfo", getaddrinfo)


@pytest.fixture(scope="session", autouse=True)
def profile_env(tmp_path_factory):
    """Provide one minimal runtime profile per pytest worker.

    Tests exercising another profile location set ``ARCREEL_PROFILE_DIR`` explicitly.
    """
    profile_dir = tmp_path_factory.mktemp("agent-runtime-profile")
    (profile_dir / "CLAUDE.md").write_text("", encoding="utf-8")

    previous = os.environ.get("ARCREEL_PROFILE_DIR")
    os.environ["ARCREEL_PROFILE_DIR"] = str(profile_dir)
    yield
    if previous is None:
        os.environ.pop("ARCREEL_PROFILE_DIR", None)
    else:
        os.environ["ARCREEL_PROFILE_DIR"] = previous


@pytest.fixture
def fd_count():
    """Return a callable that reports the current process file-descriptor count.

    Returns -1 on platforms where /dev/fd and /proc/self/fd are unavailable.
    """

    def _count() -> int:
        for fd_dir in ("/dev/fd", "/proc/self/fd"):
            try:
                return len(os.listdir(fd_dir))
            except OSError:
                continue
        return -1

    return _count


@pytest.fixture(scope="session", autouse=True)
def shared_db_schema():
    """Migrate the DB the module-level engine points to up to head so any test can use it directly.

    Only runs on the temp DB this conftest created: when DATABASE_URL is given from outside (postgres-compat job), that
    job's alembic step owns the schema. It uses alembic rather than ``create_all`` because ``lib.db.init_db()`` stamps
    base and then upgrades a DB that "has tables but no alembic_version", and a preset create_all schema would make it
    create tables twice.
    """
    if _OWNED_TEST_DB_DIR is None:
        return

    from alembic.config import Config

    from alembic import command

    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parent.parent / "alembic"))
    command.upgrade(cfg, "head")


def _pg_url_from_env() -> str | None:
    """Return DATABASE_URL iff it's a PostgreSQL+asyncpg URL, else None."""
    url = os.environ.get("DATABASE_URL")
    if url and url.startswith("postgresql+asyncpg://"):
        return url
    return None


# Test fixtures attribute writes to a small set of fixed user_ids; seed them
# on PG so FK constraints (which SQLite tests bypass via PRAGMA foreign_keys=OFF)
# don't reject inserts.
_PG_TEST_USER_IDS = ("default", "u1", "conformance", "e2e", "crash-recover", "long-turn")


async def _seed_pg_users(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        for uid in _PG_TEST_USER_IDS:
            await conn.execute(
                text(
                    "INSERT INTO users (id, username, role, is_active, created_at, updated_at) "
                    "VALUES (:id, :username, 'user', true, NOW(), NOW()) "
                    "ON CONFLICT (id) DO NOTHING"
                ),
                {"id": uid, "username": uid},
            )


def _register_models() -> None:
    """Register all ORM models in ``Base.metadata``.

    Otherwise which tables get created depends on the import chain of the module under test, and the same fixture builds
    different schemas in different files.
    """
    from lib.agent.agent_session_store.models import register_models as register_agent_session_models
    from lib.db.models import register_models as register_db_models

    register_agent_session_models()
    register_db_models()


@functools.cache
def _sqlite_schema_ddl() -> str:
    """仅缓存 ORM 生成的 SQLite 建表语句，每例在自己的空库中执行。"""
    _register_models()
    statements: list[str] = []

    def collect(statement, _parameters):
        statements.append(str(statement.compile(dialect=compiler.dialect)))

    compiler = create_mock_engine("sqlite+aiosqlite://", collect)
    Base.metadata.create_all(compiler, checkfirst=False)
    return ";\n".join(statements) + ";"


@asynccontextmanager
async def make_test_engine(
    *, dialect_aware: bool = True, file_path: Path | None = None, sqlite_template: Path | None = None
) -> AsyncGenerator[AsyncEngine]:
    """Engine construction point for DB fixtures; the only exception is the PostgreSQL branch of `async_session`.

    That branch binds the public schema the CI job built with `alembic upgrade head`, and its isolation primitive is an
    outer transaction + SAVEPOINT, unlike the per-test schema + `create_all` here, so it builds its own engine.

    With ``dialect_aware`` and ``DATABASE_URL`` pointing to PG, create a per-test schema, create tables via search_path,
    seed the user row the FKs depend on, and ``DROP SCHEMA CASCADE`` on exit; this gives real coverage of
    dialect-specific code paths (partial unique index + ON CONFLICT, SELECT ... FOR UPDATE).

    Otherwise build SQLite: an in-memory DB when ``file_path`` is None; with a path, a NullPool file DB for concurrent
    tests that must avoid StaticPool serialization. The in-memory DB gets the concurrent-write check of
    ``tests.memory_db_guard``: when several tasks write at once the test fails and suggests the matching file DB fixture.
    ``dialect_aware=False`` always uses SQLite and is not rerouted even in the postgres-compat job: unit-tier tests
    should not be pulled into running on PG.
    """
    if sqlite_template is not None:
        if dialect_aware or file_path is None:
            raise ValueError("a SQLite template requires an isolated SQLite file")
        await asyncio.to_thread(shutil.copyfile, sqlite_template, file_path)
    pg_url = _pg_url_from_env() if dialect_aware else None
    if pg_url:
        schema = f"test_{_uuid.uuid4().hex[:12]}"
        engine = create_async_engine(pg_url, connect_args={"server_settings": {"search_path": schema}})
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
        async with engine.begin() as conn:
            _register_models()
            await conn.run_sync(Base.metadata.create_all)
        # PG enforces FK constraints (SQLite tests run with PRAGMA foreign_keys=OFF).
        await _seed_pg_users(engine)
        try:
            yield engine
        finally:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await engine.dispose()
        return

    write_guard = None
    if file_path is None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        # All sessions of the in-memory DB share one connection; concurrent writes from several tasks fail right away and point
        # to the matching file DB fixture.
        write_guard = install_shared_connection_write_guard(
            engine, file_fixture="concurrent_session_factory" if dialect_aware else "file_db_factory"
        )
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{file_path}", poolclass=pool.NullPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _record):
        register_sqlite_functions(dbapi_conn)
        if file_path is None:
            return
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.close()

    try:
        if sqlite_template is None:
            async with engine.connect() as conn:
                raw = await conn.get_raw_connection()
                await raw.driver_connection.executescript("BEGIN;\n" + _sqlite_schema_ddl() + "\nCOMMIT;")
        yield engine
    finally:
        await engine.dispose()
    if write_guard is not None:
        write_guard.raise_if_violated()


@pytest.fixture(scope="module")
async def example_database(tmp_path_factory: pytest.TempPathFactory):
    """每个生成样例复制一份空库，避免每次重新建表。"""
    template = tmp_path_factory.mktemp("example-schema") / "schema.sqlite3"
    async with make_test_engine(dialect_aware=False, file_path=template):
        pass

    @asynccontextmanager
    async def open_database(path: Path):
        async with make_test_engine(dialect_aware=False, file_path=path, sqlite_template=template) as engine:
            yield async_sessionmaker(engine, expire_on_commit=False)

    return open_database


@pytest.fixture
async def db_engine() -> AsyncIterator[AsyncEngine]:
    """In-memory SQLite engine: the shared entry for models / repositories unit tests."""
    async with make_test_engine(dialect_aware=False) as engine:
        yield engine


@pytest.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """AsyncSession on ``db_engine``."""
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        yield session


@pytest.fixture
async def file_db_factory(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """File SQLite + NullPool factory: for concurrent tests that need independent connections.

    The only difference from ``file_session_factory`` is that it carries no `uses_db`: unit-tier concurrent tests should
    not be pulled into the postgres-compat selection.
    """
    async with make_test_engine(dialect_aware=False, file_path=tmp_path / "concurrency.db") as engine:
        yield async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def db_factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Session factory on ``db_engine``."""
    return async_sessionmaker(db_engine, expire_on_commit=False)


@pytest.fixture
def bound_db_factory(
    db_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> async_sessionmaker[AsyncSession]:
    """Bind the in-memory SQLite ``db_factory`` as the runtime default session factory (does not inject ``uses_db``).

    YouReel fork: upstream added this fixture in its test-infrastructure rework ba6a32387 (not taken); here it rests on
    :func:`tests.fakes.bind_session_factory`, which rebinds every place the code reads the session factory.
    """
    from tests.fakes import bind_session_factory

    bind_session_factory(monkeypatch, db_factory)
    return db_factory


@pytest.fixture
async def custom_providers_app_session_factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """The session factory bound by ``custom_providers_app``; tests also use it directly to preset endpoint and model rows."""
    return async_sessionmaker(db_engine, expire_on_commit=False)


@pytest.fixture
def custom_providers_app(custom_providers_app_session_factory):
    """A FastAPI app that mounts only the custom provider routes, binds an in-memory DB and skips auth as admin.

    Three test files (protocol-agnostic CRUD, capability overrides, ComfyUI protocol) are split by behavior area and
    share the same app under test. The import sits inside the function body: the root conftest is loaded by the whole
    test session and should not pull the server package into every collection for three files.
    """
    from fastapi import FastAPI

    from lib.db import get_async_session
    from server.auth import CurrentUserInfo, get_current_user
    from server.error_handlers import register_error_handlers
    from server.routers import custom_providers
    from tests.auth_deps import AUTH_DEPENDENCIES

    app = FastAPI()

    async def _override_session():
        async with custom_providers_app_session_factory() as db_session:
            yield db_session

    app.dependency_overrides[get_async_session] = _override_session
    app.dependency_overrides[get_current_user] = lambda: CurrentUserInfo(id="test", sub="test", role="admin")
    app.include_router(custom_providers.router, prefix="/api/v1", dependencies=AUTH_DEPENDENCIES)
    register_error_handlers(app)
    return app


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Dialect-sensitive session factory: per-test schema under PG, otherwise in-memory SQLite."""
    async with make_test_engine() as engine:
        yield async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def concurrent_session_factory(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Dialect-sensitive and allows independent connections: real schema under PG, WAL file DB for local SQLite."""
    async with make_test_engine(file_path=tmp_path / "concurrency-aware.db") as engine:
        yield async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def file_session_factory(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """File-backed SQLite with NullPool — each connection is independent.

    Required for concurrency tests that must NOT serialize via StaticPool
    (which is the default for ``sqlite+aiosqlite:///:memory:``).

    Always SQLite regardless of ``DATABASE_URL`` — tests that depend on this
    fixture are SQLite-specific edge cases marked ``@pytest.mark.sqlite_only``.
    """
    async with make_test_engine(dialect_aware=False, file_path=tmp_path / "concurrency.db") as engine:
        yield async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def meta_store(db_factory: async_sessionmaker[AsyncSession]) -> SessionMetaStore:
    """Create an async SessionMetaStore backed by in-memory SQLite."""
    from server.agent_runtime.session_store import SessionMetaStore

    return SessionMetaStore(session_factory=db_factory)


@pytest.fixture
async def session_manager(tmp_path: Path, meta_store: SessionMetaStore) -> SessionManager:
    """Create a SessionManager wired to *tmp_path* and *meta_store*."""
    from server.agent_runtime.session_manager import SessionManager

    return SessionManager(
        project_root=tmp_path,
        meta_store=meta_store,
    )


TESTS_ROOT = Path(__file__).parent
CLASSIFICATION_MARKS = ("unit", "integration", "e2e")


@functools.cache
def _tier_from_path(path: Path) -> str | None:
    """用例所在的档位目录名（`tests/unit|integration|e2e/…` 的第一段）；子包测试归入 `unit`。"""
    if path.is_relative_to(TESTS_ROOT.parent / "packages/arcreel-catalog-core/tests"):
        return "unit"
    if path.is_relative_to(TESTS_ROOT):
        tier = path.relative_to(TESTS_ROOT).parts[0]
        return tier if tier in CLASSIFICATION_MARKS else None
    return None


def _validate_selection_args(config: pytest.Config) -> None:
    """Pass every positional command-line argument to pytest's own resolver; missing paths or modules raise UsageError.

    The criteria come entirely from ``resolve_collection_argument``: path existence, ``--pyargs`` module resolution
    (including whether a namespace package is accepted per ``consider_namespace_packages``), no ``::`` selection segment
    on directories, the position of ``[]`` parametrization, all consistent with collection time.
    """
    invocation_path = config.invocation_params.dir
    as_pypath = bool(config.getoption("pyargs"))
    consider_namespace_packages = bool(config.getini("consider_namespace_packages"))
    for index, arg in enumerate(config.args):
        resolve_collection_argument(
            invocation_path,
            arg,
            index,
            as_pypath=as_pypath,
            consider_namespace_packages=consider_namespace_packages,
        )


def pytest_sessionstart(session: pytest.Session) -> None:
    """Raise a usage error right away when a targeted selection contains a nonexistent path or module.

    Without -n, pytest itself reports the same UsageError at collection time and exits with 4; under xdist the
    controller only aggregates results from workers, drops the missing selection together with the real files in the
    same batch, and leaves only "no tests ran" and exit code 5, without any error line. Both modes are unified into
    failing loud before collection.
    """
    _validate_selection_args(session.config)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Inject classification markers by directory, then inject `uses_db` by fixture origin, and finally run the
    collection-time checks.

    The classification marker is decided by the test's `tests/unit|integration|e2e/` segment and is not written by hand.
    `uses_db` is injected only when the test consumes this conftest's dialect-sensitive fixtures (`async_session` /
    `session_factory` / `concurrent_session_factory` / `file_session_factory`); when a test locally overrides a fixture
    of the same name with a hard-coded SQLite engine, it is not injected, so the postgres-compat job keeps a real dialect
    signal instead of counting SQLite-only code toward the `postgres` coverage flag.
    """
    for item in items:
        tier = _tier_from_path(item.path)
        if tier is not None:
            item.add_marker(getattr(pytest.mark, tier))

    target_fixtures = {"async_session", "session_factory", "concurrent_session_factory", "file_session_factory"}
    canonical_modules = {"tests.conftest"}
    uses_db = pytest.mark.uses_db
    for item in items:
        info = getattr(item, "_fixtureinfo", None)
        if info is None:
            continue
        fixturenames = set(getattr(item, "fixturenames", ()) or ())
        for fname in target_fixtures & fixturenames:
            # `name2fixturedefs[fname]` is pytest's fixture override chain
            # (general → specific). The last element is the definition that
            # actually wins for this test; only it determines whether the
            # test really hits a dialect-sensitive engine.
            defs = info.name2fixturedefs.get(fname) or ()
            if not defs:
                continue
            active = defs[-1]
            if getattr(active.func, "__module__", "") in canonical_modules:
                item.add_marker(uses_db)
                break

    _enforce_classification_markers(items)
    _skip_local_port_tests_without_bind_permission(items)


def _skip_local_port_tests_without_bind_permission(items: list[pytest.Item]) -> None:
    """When the environment forbids binding 127.0.0.1, mark `local_port` tests as skip with a reason.

    The Agent sandbox may refuse to bind local ports; there such tests would only fail with `PermissionError`, so skip
    them with a reason, prompting a rerun in an environment that allows binding ports.
    """
    port_items = [item for item in items if item.get_closest_marker("local_port") is not None]
    if not port_items:
        return
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
    except PermissionError:
        skip = pytest.mark.skip(reason="当前环境禁止绑定 127.0.0.1 上的端口；在允许绑定本地端口的环境中运行此用例")
        for item in port_items:
            item.add_marker(skip)


def _enforce_classification_markers(items: list[pytest.Item]) -> None:
    """Enforced at collection time: exactly one classification marker, coming from the directory, and the `unit` tier must
    not touch a real database.

    Classification markers are injected by directory, so "missing" means the test is not under one of the three tier
    directories, and "extra" means the file still has a hand-written marker conflicting with the directory; both are
    stopped at collection time and never reach CI. `uses_db` and `unit` together is the tier boundary itself: the unit
    tier forbids a real DB, and a hit means the test is in the wrong directory.
    """
    missing = []
    conflicting = []
    db_in_unit = []
    for item in items:
        marks = {m.name for m in item.iter_markers()}
        classify = marks & set(CLASSIFICATION_MARKS)
        if not classify:
            missing.append(item.nodeid)
        elif len(classify) > 1:
            conflicting.append(f"{item.nodeid}（{'/'.join(sorted(classify))}）")
        if "uses_db" in marks and "unit" in classify:
            db_in_unit.append(item.nodeid)
    problems = []
    if missing:
        listing = "\n".join(f"  - {nodeid}" for nodeid in missing)
        problems.append(
            f"{len(missing)} 个测试用例不在档位目录下（分类 marker 由目录注入）：\n{listing}\n"
            "把文件移到 tests/unit|integration|e2e/<源码目录镜像>/ 下。"
        )
    if conflicting:
        listing = "\n".join(f"  - {entry}" for entry in conflicting)
        problems.append(
            f"{len(conflicting)} 个测试用例带多个分类 marker（三者互斥）：\n{listing}\n"
            "删掉用例/类/模块三层中手写的分类 marker，档位只由目录决定。"
        )
    if db_in_unit:
        listing = "\n".join(f"  - {nodeid}" for nodeid in db_in_unit)
        problems.append(
            f"{len(db_in_unit)} 个 unit 档用例触达真实数据库（`uses_db`）：\n{listing}\n"
            "unit 档禁真实 DB，把文件移到 tests/integration/ 下的镜像位置。"
        )
    if problems:
        raise pytest.UsageError("\n".join(problems))


@pytest.fixture
async def async_session():
    """Generic AsyncSession for repository tests.

    PG (DATABASE_URL=postgresql+...): trusts that ``alembic upgrade head`` has
    already created the schema (CI job does this before pytest). Each test
    opens a fresh NullPool engine, an outer transaction, and uses SAVEPOINT
    semantics so any `session.commit()` is contained — teardown ROLLBACKs the
    outer transaction, so data writes never persist.

    SQLite (default): each test gets a fresh in-memory engine + ORM
    ``create_all`` — engine is throwaway, no isolation primitive needed.
    """
    url = os.environ.get("DATABASE_URL", "")
    if url.startswith("postgresql"):
        # The only branch that does not use `make_test_engine`: it binds the public schema the CI job built with alembic,
        # while `make_test_engine` builds a per-test schema with create_all; the two have different isolation primitives.
        # Per-test engine with NullPool: avoids cross-event-loop reuse of
        # asyncpg connections (each pytest-asyncio test runs on a fresh loop).
        from sqlalchemy.pool import NullPool

        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.connect() as conn:
                outer = await conn.begin()
                try:
                    factory = async_sessionmaker(
                        bind=conn,
                        expire_on_commit=False,
                        join_transaction_mode="create_savepoint",
                    )
                    async with factory() as session:
                        yield session
                finally:
                    await outer.rollback()
        finally:
            await engine.dispose()
        return

    # SQLite in-memory — engine is throwaway, ORM-driven schema.
    async with make_test_engine(dialect_aware=False) as engine:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            yield session


@pytest.fixture
async def generation_queue(db_factory: async_sessionmaker[AsyncSession]):
    """Create an async GenerationQueue backed by in-memory SQLite.

    Automatically resets the module singleton on teardown.
    """
    import lib.generation.generation_queue as generation_queue_module

    queue = generation_queue_module.GenerationQueue(session_factory=db_factory)
    generation_queue_module._QUEUE_INSTANCE = queue
    yield queue
    generation_queue_module._QUEUE_INSTANCE = None


@pytest.fixture
def poll_clock():
    """Fixture form of ``bounded_poll_clock``: all polling and backoff waits of the whole test use the fake clock.

    Compression semantics and the timeout safety net are identical to the context-manager form; suitable when the whole
    test needs the fake clock.
    """
    from tests.fakes import bounded_poll_clock

    with bounded_poll_clock():
        yield


@pytest.fixture
def timeline_project(tmp_path: Path):
    """Project ``demo`` in reference-to-video mode: episode 1 has two video units E1U1 and E1U2, no videos yet; returns its
    ProjectManager.
    """
    from lib.project.project_manager import ProjectManager

    manager = ProjectManager(tmp_path / "projects")
    manager.create_project("demo")
    manager.create_project_metadata("demo", "Demo", "Anime", "narration")
    manager.update_project("demo", lambda project: project.update({"generation_mode": "reference_video"}))
    manager.save_script(
        "demo",
        {
            "episode": 1,
            "title": "第一集",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "summary": "摘要",
            "novel": {"title": "小说", "chapter": "第一章"},
            "video_units": [
                {"unit_id": unit_id, "text": f"镜头 {unit_id}", "duration_seconds": 4} for unit_id in ("E1U1", "E1U2")
            ],
        },
        "episode_1.json",
    )
    return manager
