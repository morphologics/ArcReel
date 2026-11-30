"""Official sync: fetch a new dataset from the catalog data repo's raw URL and apply it as a whole batch
(docs/adr/0103). The raw fetch is a respx double, bound to an in-memory DB.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from collections.abc import AsyncGenerator, Iterable
from dataclasses import replace
from datetime import date
from pathlib import Path

import anyio
import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from arcreel_catalog_core import CatalogData, CatalogEntry, EntryKey, TextFacts, dump_entry
from lib.catalog import builtin_models, official_sync
from lib.catalog import query as catalog
from lib.catalog.errors import ModelDiscontinuedError
from lib.config.repository import SystemSettingRepository
from lib.db.base import Base
from lib.db.models.catalog_official_sync import CatalogOfficialSync
from lib.db.models.config import SystemSetting
from lib.market.sources import PROXY_PREFIX_SETTING
from server.routers.provider_models import reload_user_added_models
from tests.catalog_support import catalog_of, install_catalog
from tests.http_capture import capture_http, only_request

PROVIDER = "agnes"


def _text(name: str, display_name: str) -> CatalogEntry:
    return CatalogEntry(maker="acme", name=name, media_type="text", display_name=display_name, facts=TextFacts())


def _key(name: str) -> EntryKey:
    return EntryKey("acme", name, "text")


def _dataset(version: str, entries: Iterable[CatalogEntry], listed: Iterable[str]) -> CatalogData:
    entries = tuple(entries)
    return replace(catalog_of(entries, {PROVIDER: tuple(f"acme/{n}" for n in listed)}), dataset_version=version)


def _files(data: CatalogData) -> tuple[bytes, bytes]:
    """The pair of files the catalog data repo publishes: the manifest file and the data file."""
    raw = {
        "dataset_version": data.dataset_version,
        "entries": [dump_entry(entry) for entry in data.entries],
        "builtin_providers": {
            pid: {
                "models": [{"api_model_name": m.api_model_name, "entry": m.entry} for m in listing.models],
                "defaults": dict(listing.defaults),
                "some_future_field": True,
            }
            for pid, listing in data.builtin_providers.items()
        },
    }
    content = json.dumps(raw).encode()
    return _manifest(data.dataset_version, content), content


def _manifest(version: str, content: bytes) -> bytes:
    return json.dumps({"dataset_version": version, "sha256": hashlib.sha256(content).hexdigest()}).encode()


SNAPSHOT = _dataset(
    "2026-01-01T00:00:00Z",
    [_text("chat", "Chat v1"), _text("legacy", "Legacy"), _text("pinned", "Pinned v1")],
    ["chat", "legacy"],
)
UPSTREAM = _dataset(
    "2026-02-01T00:00:00Z",
    [_text("chat", "Chat v2"), _text("pinned", "Pinned v2"), _text("fresh", "Fresh")],
    ["chat", "fresh"],
)


@pytest.fixture
async def http_client() -> AsyncGenerator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


@pytest.fixture(autouse=True)
def _catalog_state(monkeypatch: pytest.MonkeyPatch):
    install_catalog(monkeypatch, SNAPSHOT)
    yield
    official_sync.reset_for_tests()
    catalog.install_user_entries(())
    catalog.install_user_added_models(())


async def _sync(db_factory: async_sessionmaker[AsyncSession], client: httpx.AsyncClient, upstream: CatalogData) -> None:
    manifest, content = _files(upstream)
    with capture_http() as http:
        http.get(official_sync.MANIFEST_URL).respond(content=manifest)
        http.get(official_sync.CATALOG_URL).respond(content=content)
        await official_sync.sync_once(db_factory, lambda: client)


async def test_newer_dataset_is_applied_as_a_batch(db_factory, http_client) -> None:
    pinned_copy = _text("pinned", "Pinned (mine)")
    catalog.install_user_entries([pinned_copy])

    await _sync(db_factory, http_client, UPSTREAM)

    assert catalog.official_data().dataset_version == UPSTREAM.dataset_version
    assert catalog.get_entry(_key("chat")).display_name == "Chat v2"
    assert catalog.get_entry(_key("fresh")).display_name == "Fresh"
    # Entries deleted upstream keep their last local version
    assert catalog.get_entry(_key("legacy")).display_name == "Legacy"
    # Entries that stopped following official keep using the user copy, while the official values update with the sync
    assert catalog.get_entry(_key("pinned")) == pinned_copy
    assert catalog.official_entry(_key("pinned")).display_name == "Pinned v2"
    # The provider model list of built-in providers follows the data as a whole
    assert [view.model_id for view in catalog.provider_models(PROVIDER)] == ["chat", "fresh"]

    status = official_sync.sync_status()
    assert status.last_success_at is not None
    assert status.last_error is None

    # After restart the same data is loaded back from the DB, including the retained entries
    official_sync.reset_for_tests()
    assert catalog.official_data() is SNAPSHOT
    async with db_factory() as session:
        await official_sync.load_synced_data(session)
    assert catalog.official_data().dataset_version == UPSTREAM.dataset_version
    assert catalog.get_entry(_key("legacy")).display_name == "Legacy"
    assert official_sync.sync_status().last_success_at == status.last_success_at


async def test_retained_entry_keeps_its_lifecycle_after_upstream_deletes_it(db_factory, http_client) -> None:
    """官方数据删除了退役条目：本地保留的条目仍带关停日期与后继，引用它的调用报错照样写明下线说明。"""
    retired = replace(_text("retired", "Retired"), shutdown_date=date(2026, 1, 15), successor="acme/chat")
    await _sync(
        db_factory, http_client, _dataset("2026-02-01T00:00:00Z", [_text("chat", "Chat v2"), retired], ["chat"])
    )
    await _sync(db_factory, http_client, _dataset("2026-03-01T00:00:00Z", [_text("chat", "Chat v3")], ["chat"]))

    def assert_retained() -> None:
        entry = catalog.get_entry(_key("retired"))
        assert entry is not None
        assert (entry.shutdown_date, entry.successor) == (date(2026, 1, 15), "acme/chat")

    assert_retained()
    official_sync.reset_for_tests()
    async with db_factory() as session:
        await official_sync.load_synced_data(session)
    assert_retained()
    with pytest.raises(ModelDiscontinuedError) as excinfo:
        catalog.require_callable(PROVIDER, "retired", "text")
    assert (excinfo.value.params["shutdown_date"], excinfo.value.params["successor"]) == ("2026-01-15", "acme/chat")


async def test_unparseable_data_is_rejected_and_local_catalog_unchanged(db_factory, http_client) -> None:
    garbage = b'{"dataset_version": "2026-02-01T00:00:00Z", "entries": "nope"}'
    with capture_http() as http:
        http.get(official_sync.MANIFEST_URL).respond(content=_manifest("2026-02-01T00:00:00Z", garbage))
        http.get(official_sync.CATALOG_URL).respond(content=garbage)
        await official_sync.sync_once(db_factory, lambda: http_client)

    assert catalog.official_data() is SNAPSHOT
    assert official_sync.sync_status().last_error
    async with db_factory() as session:
        row = await session.get(CatalogOfficialSync, 1)
    assert row is not None
    assert row.catalog is None
    assert row.last_error


async def test_hash_mismatch_and_network_failure_are_recorded_silently(db_factory, http_client) -> None:
    manifest, content = _files(UPSTREAM)
    with capture_http() as http:
        http.get(official_sync.MANIFEST_URL).respond(content=manifest)
        http.get(official_sync.CATALOG_URL).respond(content=content + b" ")
        await official_sync.sync_once(db_factory, lambda: http_client)
    assert "sha256_mismatch" in (official_sync.sync_status().last_error or "")

    with capture_http() as http:
        http.get(official_sync.MANIFEST_URL).respond(status_code=503)
        await official_sync.sync_once(db_factory, lambda: http_client)
    assert official_sync.sync_status().last_error == "HTTP 503"
    assert catalog.official_data() is SNAPSHOT

    # The failure reason is cleared after the next successful round
    await _sync(db_factory, http_client, UPSTREAM)
    assert official_sync.sync_status().last_error is None


async def test_newer_factory_snapshot_replaces_older_synced_data(
    db_factory, http_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _sync(db_factory, http_client, UPSTREAM)

    upgraded = _dataset("2026-03-01T00:00:00Z", [_text("chat", "Chat v3")], ["chat"])
    install_catalog(monkeypatch, upgraded)

    assert catalog.official_data().dataset_version == upgraded.dataset_version
    assert catalog.get_entry(_key("chat")).display_name == "Chat v3"
    assert [view.model_id for view in catalog.provider_models(PROVIDER)] == ["chat"]
    # Entries only in the synced data are still kept
    assert catalog.get_entry(_key("fresh")).display_name == "Fresh"

    # The manifest's dataset version is not newer than local: do not fetch the data file
    manifest, _ = _files(UPSTREAM)
    with capture_http() as http:
        http.get(official_sync.MANIFEST_URL).respond(content=manifest)
        data_route = http.get(official_sync.CATALOG_URL)
        await official_sync.sync_once(db_factory, lambda: http_client)
    assert not data_route.called
    assert official_sync.sync_status().last_error is None


async def test_official_listing_takes_over_user_added_model_keeping_enabled_state(db_factory, http_client) -> None:
    async with db_factory() as session:
        await builtin_models.add_builtin_model(session, PROVIDER, "fresh", media_type="text")
        await session.commit()
        await reload_user_added_models(session)
        await builtin_models.set_builtin_model_enabled(session, PROVIDER, "fresh", False)
        await session.commit()
        before = {i.view.model_id: i for i in await builtin_models.list_builtin_models(session, PROVIDER)}
    assert before["fresh"].view.official is False

    await _sync(db_factory, http_client, UPSTREAM)

    async with db_factory() as session:
        after = {i.view.model_id: i for i in await builtin_models.list_builtin_models(session, PROVIDER)}
    assert after["fresh"].view.official is True
    assert after["fresh"].view.model.display_name == "Fresh"
    assert after["fresh"].enabled is False


async def test_fetch_goes_through_the_market_github_proxy_prefix(db_factory, http_client) -> None:
    async with db_factory() as session:
        await SystemSettingRepository(session).set(PROXY_PREFIX_SETTING, "https://proxy.example.net/")
        await session.commit()
    manifest, _ = _files(SNAPSHOT)
    with capture_http() as http:
        route = http.get(f"https://proxy.example.net/{official_sync.MANIFEST_URL}").respond(content=manifest)
        await official_sync.sync_once(db_factory, lambda: http_client)
    request = only_request(route)
    assert not any(name.lower().startswith("x-arcreel") for name in request.headers)


async def test_unexpected_failure_still_shows_in_sync_status() -> None:
    def broken_session_factory() -> AsyncSession:
        raise RuntimeError("database is locked")

    task = official_sync.start_official_sync(broken_session_factory)
    try:
        for _ in range(10):
            await asyncio.sleep(0)
            if official_sync.sync_status().last_error:
                break
    finally:
        await official_sync.stop_official_sync(task)
    assert official_sync.sync_status().last_error == "database is locked"


async def test_recording_can_skip_sync_without_requesting_the_official_catalog(db_factory, http_client, monkeypatch):
    monkeypatch.setenv("ARCREEL_SKIP_CATALOG_SYNC", "1")
    with capture_http() as http:
        task = official_sync.start_official_sync(db_factory, lambda: http_client)
        try:
            assert task is None
        finally:
            await official_sync.stop_official_sync(task)
        assert not http.calls
    assert catalog.official_data() is SNAPSHOT


class _AnyioConnectTransport(httpx.AsyncBaseTransport):
    """Connects via ``anyio.connect_tcp`` like httpcore: once connected, anyio cancels its own task group, then returns the
    manifest response.
    """

    def __init__(self, status_code: int) -> None:
        self.connected = asyncio.Event()
        self.status_code = status_code
        self.requested_urls: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requested_urls.append(str(request.url))
        async with anyio.create_task_group() as tg:

            async def connect() -> None:
                self.connected.set()
                tg.cancel_scope.cancel()

            tg.start_soon(connect)
            await anyio.sleep_forever()
        manifest, _ = _files(UPSTREAM)
        return httpx.Response(self.status_code, content=manifest)


@pytest.mark.parametrize("status_code", [500, 200])
async def test_stop_ends_the_sync_when_anyio_absorbs_the_cancellation(db_factory, status_code: int) -> None:
    transport = _AnyioConnectTransport(status_code)
    async with httpx.AsyncClient(transport=transport) as client:
        task = official_sync.start_official_sync(db_factory, lambda: client)
        assert task is not None

        async def stop_once_connected() -> None:
            await transport.connected.wait()
            # The shutdown cancellation and anyio's task-group cancellation land in the same scheduling round and are both
            # swallowed by anyio
            await official_sync.stop_official_sync(task)

        stopping = asyncio.create_task(stop_once_connected())
        # Anti-hang cap: do not wrap the await in asyncio.timeout, whose timeout cancellation would pass through the await to
        # the sync task and mask the hang
        await asyncio.wait({stopping}, timeout=5)

        assert stopping.done()
        assert task.cancelled()
        assert transport.requested_urls == [official_sync.MANIFEST_URL]


async def test_stop_returns_after_the_interrupted_database_write_is_cleaned_up(tmp_path: Path, http_client) -> None:
    # File SQLite with the default connection pool, same as the production DB: an interrupted session rolls back and
    # returns its connection inside asyncio.shield
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'catalog.db'}")
    loop = asyncio.get_running_loop()
    insert_running = asyncio.Event()
    release_insert = threading.Event()

    def hold_insert() -> int:
        # Runs on aiosqlite's worker thread: the INSERT recording the sync failure stops here until the test releases it
        loop.call_soon_threadsafe(insert_running.set)
        release_insert.wait()
        return 0

    @event.listens_for(engine.sync_engine, "connect")
    def _register(dbapi_conn, _record) -> None:
        dbapi_conn.create_function("hold_insert", 0, hold_insert)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, [CatalogOfficialSync.__table__, SystemSetting.__table__])
        await conn.exec_driver_sql(
            "CREATE TRIGGER hold BEFORE INSERT ON catalog_official_sync BEGIN SELECT hold_insert(); END"
        )
    before = asyncio.all_tasks()
    try:
        with capture_http() as http:
            http.get(official_sync.MANIFEST_URL).respond(status_code=500)
            task = official_sync.start_official_sync(async_sessionmaker(engine), lambda: http_client)
            assert task is not None
            await insert_running.wait()

            stopping = asyncio.create_task(official_sync.stop_official_sync(task))
            # Let the INSERT hang for a while before releasing: this only decides whether the wrap-up being interrupted by a
            # re-delivered cancellation is exposed; it does not affect the result of a correct implementation
            await asyncio.wait({stopping}, timeout=0.2)
            release_insert.set()
            # Anti-hang cap, same as the previous test; on a hang, finally cleans up leftover tasks
            await asyncio.wait({stopping}, timeout=5)
            assert stopping.done()

            assert task.cancelled()
            assert asyncio.all_tasks() - before == set()
            assert engine.pool.checkedout() == 0
    finally:
        release_insert.set()
        pending = asyncio.all_tasks() - before
        # After an assertion failure, stop the leftover cleanup task so a broken implementation does not keep the test event
        # loop waiting forever.
        while pending:
            for task in pending:
                task.cancel()
            _, pending = await asyncio.wait(pending, timeout=0.05)
        await engine.dispose()
