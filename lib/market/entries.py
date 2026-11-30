"""Browsing market entries: merge entries of enabled sources and fetch definition text and icons on demand.

Browsing only reads each source's cached index snapshot and sends no requests; definitions and icons are fetched
through the fetch boundary only when needed. An entry's ``path`` / ``icon`` resolve relative to the directory of
``index_url``, and fetches also go through the proxy prefix. Icons are re-checked by extension and 64 KB before being
returned, and valid results are kept in an in-process LRU cache. Entries with the same slug across sources are listed side by side, not merged.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from arcreel_market_core.market.fetch import (
    INDEX_MAX_BYTES,
    MarketPayloadNotJsonError,
    MarketPayloadTooLargeError,
    MarketTransportError,
    decode_json_payload,
    fetch_bytes,
)
from arcreel_market_core.market.icon import ICON_FORMATS, ICON_MAX_BYTES, inspect_icon
from arcreel_market_core.market.index import ENDPOINT_ENTRY_TYPE, MarketIndexEntry, MarketIndexError, parse_index
from lib.config.repository import SystemSettingRepository
from lib.db.models.market_source import MarketSource
from lib.db.repositories.market_source_repo import MarketSourceRepository
from lib.infra.httpx_shared import get_http_client

from .sources import PROXY_PREFIX_SETTING

logger = logging.getLogger(__name__)

ICON_CACHE_SIZE = 256


@dataclass(frozen=True)
class SourcedEntry:
    """An entry together with its market source."""

    source: MarketSource
    entry: MarketIndexEntry


@dataclass(frozen=True)
class FetchedDefinition:
    """The fetched definition text, plus the index URL and entry from the snapshot that chose the fetch URL."""

    definition: Any
    index_url: str
    entry: MarketIndexEntry


@dataclass(frozen=True)
class MarketIcon:
    content: bytes
    media_type: str


class MissingTarget(StrEnum):
    SOURCE = "source"
    ENTRY = "entry"
    ICON = "icon"


class MarketEntryNotFoundError(Exception):
    """The market source, entry or entry icon does not exist."""

    def __init__(self, target: MissingTarget) -> None:
        super().__init__(f"market {target.value} not found")
        self.target = target


class MarketSourceDisabledError(Exception):
    """The market source is disabled: no requests are made on its behalf."""


class MarketAssetFetchError(Exception):
    """The entry asset was not retrieved: network failure, timeout, non-success status or size limit exceeded. The message is the reason."""


class MarketAssetInvalidError(Exception):
    """The retrieved entry asset is unusable: the definition is not JSON, or the icon failed the format check. The message is the reason."""


def snapshot_entries(source: MarketSource) -> tuple[MarketIndexEntry, ...]:
    """Entries this client understands in a market source's cached snapshot; empty if never fetched or the snapshot is no longer understood.

    Entries are addressed by slug within a source and client refresh does not check slug uniqueness (rule 2 is enforced
    by the market source's CI); for duplicate slugs only the first is kept, so listing and fetching details, definition
    or icon by slug always point at the same entry.
    """
    if source.cached_index is None:
        return ()
    try:
        entries = parse_index(source.cached_index).entries
    except MarketIndexError:
        logger.warning("market source %s has an unreadable cached index", source.id)
        return ()
    unique: dict[str, MarketIndexEntry] = {}
    for entry in entries:
        unique.setdefault(entry.slug, entry)
    return tuple(unique.values())


def merge_entries(sources: Iterable[MarketSource], *, entry_type: str = ENDPOINT_ENTRY_TYPE) -> list[SourcedEntry]:
    """Merge entries of enabled sources: keep the given source order; within a source sort by entry name."""
    merged: list[SourcedEntry] = []
    for source in sources:
        if not source.is_enabled:
            continue
        entries = [entry for entry in snapshot_entries(source) if entry.type == entry_type]
        entries.sort(key=lambda entry: (entry.name.casefold(), entry.name, entry.slug))
        merged.extend(SourcedEntry(source=source, entry=entry) for entry in entries)
    return merged


def find_entry(source: MarketSource, slug: str) -> MarketIndexEntry | None:
    return next((entry for entry in snapshot_entries(source) if entry.slug == slug), None)


def entry_asset_url(index_url: str, relative_path: str) -> str:
    """Resolve a relative path within an entry to a URL under the directory of ``index_url``; reserved characters in the path are escaped segment by segment."""
    directory = index_url[: index_url.rfind("/") + 1]
    return directory + quote(relative_path, safe="/")


class MarketEntryService:
    """Fetch an entry's definition text and icon on demand. In production one instance is shared via :func:`get_market_entry_service` (and with it the icon cache)."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        http_client: Callable[[], httpx.AsyncClient] = get_http_client,
        icon_cache_size: int = ICON_CACHE_SIZE,
    ) -> None:
        self._session_factory = session_factory
        self._http_client = http_client
        self._icon_cache_size = icon_cache_size
        self._icons: OrderedDict[tuple[str, str, str], MarketIcon] = OrderedDict()

    async def fetch_definition(self, source_id: int, slug: str) -> FetchedDefinition:
        """Fetch the entry definition, parse it as JSON and return it as is, without definition validation.

        When the caller re-reads the snapshot after fetching, it uses the returned index URL and entry to tell whether the source was refreshed during the fetch.

        Raises:
            MarketEntryNotFoundError: the source or entry does not exist.
            MarketSourceDisabledError: the source is disabled.
            MarketAssetFetchError: not retrieved.
            MarketAssetInvalidError: the retrieved content is not JSON.



        Raises:
        """
        index_url, entry, proxy_prefix = await self._locate(source_id, slug)
        content = await self._fetch(entry_asset_url(index_url, entry.path), INDEX_MAX_BYTES, proxy_prefix)
        try:
            definition = decode_json_payload(content)
        except MarketPayloadNotJsonError as exc:
            raise MarketAssetInvalidError(f"definition {exc}") from exc
        return FetchedDefinition(definition=definition, index_url=index_url, entry=entry)

    async def fetch_icon(self, source_id: int, slug: str) -> MarketIcon:
        """Get an entry's icon: check the in-process cache first; on a miss fetch it and re-check extension, size and format.

        The cache key includes the entry version, so a version bump fetches again.

        Raises:
            MarketEntryNotFoundError: the source, entry or icon does not exist.
            MarketSourceDisabledError: the source is disabled.
            MarketAssetFetchError: not retrieved (including over 64 KB).
            MarketAssetInvalidError: failed the format check.



        Raises:
        """
        index_url, entry, proxy_prefix = await self._locate(source_id, slug)
        if entry.icon is None:
            raise MarketEntryNotFoundError(MissingTarget.ICON)
        key = (index_url, entry.icon, entry.version)
        cached = self._icons.get(key)
        if cached is not None:
            self._icons.move_to_end(key)
            return cached

        icon_format = ICON_FORMATS.get(PurePosixPath(entry.icon).suffix.lower())
        if icon_format is None:
            raise MarketAssetInvalidError(f"icon extension is not one of {', '.join(ICON_FORMATS)}")
        _raster_format, media_type = icon_format
        content = await self._fetch(entry_asset_url(index_url, entry.icon), ICON_MAX_BYTES, proxy_prefix)
        issues = inspect_icon(entry.icon, content)
        if issues:
            raise MarketAssetInvalidError(f"icon rejected: {issues[0].code.value}")

        icon = MarketIcon(content=content, media_type=media_type)
        self._icons[key] = icon
        while len(self._icons) > self._icon_cache_size:
            self._icons.popitem(last=False)
        return icon

    async def _locate(self, source_id: int, slug: str) -> tuple[str, MarketIndexEntry, str]:
        async with self._session_factory() as session:
            source = await MarketSourceRepository(session).get(source_id)
            if source is None:
                raise MarketEntryNotFoundError(MissingTarget.SOURCE)
            entry = find_entry(source, slug)
            if entry is None:
                raise MarketEntryNotFoundError(MissingTarget.ENTRY)
            if not source.is_enabled:
                raise MarketSourceDisabledError(source_id)
            proxy_prefix = await SystemSettingRepository(session).get(PROXY_PREFIX_SETTING)
            return source.index_url, entry, proxy_prefix

    async def _fetch(self, url: str, max_bytes: int, proxy_prefix: str) -> bytes:
        try:
            response = await fetch_bytes(self._http_client(), url, max_bytes=max_bytes, proxy_prefix=proxy_prefix)
        except (MarketTransportError, MarketPayloadTooLargeError) as exc:
            raise MarketAssetFetchError(str(exc)) from exc
        if response.status_code == 304:
            raise MarketAssetFetchError("HTTP 304 without If-None-Match")
        return response.content


_service: MarketEntryService | None = None


def get_market_entry_service() -> MarketEntryService:
    """Service instance shared in process: the icon cache depends on a single instance."""
    global _service
    if _service is None:
        from lib.db import async_session_factory

        _service = MarketEntryService(async_session_factory)
    return _service
