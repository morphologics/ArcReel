"""User modification layer: reading, writing and loading user copies of model entries (docs/adr/0099).

When the user modifies model info, a copy of the whole entry is stored and the entry stops following official from then
on; restoring official data discards the copy. Copies are stored in the user entry table in the same format as catalog
data. After writing, the caller commits the transaction and then calls :func:`reload_user_entries` to load the copies
into catalog queries; code reading the catalog is all in the app process, so loading takes effect for the facade,
capabilities and pricing at once.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Final, cast

from sqlalchemy.ext.asyncio import AsyncSession

from arcreel_catalog_core import (
    MEDIA_TYPES,
    CatalogEntry,
    CatalogFormatError,
    EntryKey,
    check_entry,
    dump_entry,
    parse_entry,
)
from lib.catalog import query as catalog
from lib.catalog.reload_order import LatestReadWins
from lib.db.repositories.catalog_user_entry_repo import CatalogUserEntryRepository

logger = logging.getLogger(__name__)


class EntryEditRejected(Exception):
    """A modification to a model entry was rejected. ``code`` is the i18n key of the error message; ``not_found`` distinguishes "doesn't exist" from "not allowed"."""

    def __init__(self, code: str, *, not_found: bool = False, **params: object) -> None:
        super().__init__(code)
        self.code = code
        self.not_found = not_found
        self.params = params


@dataclass(frozen=True)
class UserEntries:
    """User copies read out; ``created`` are the identities of user-created entries among them."""

    entries: list[CatalogEntry]
    created: frozenset[EntryKey]


async def load_user_entries(session: AsyncSession) -> UserEntries:
    """Read all user copies; unreadable copies are skipped and logged, and that entry goes back to following official."""
    entries: list[CatalogEntry] = []
    created: set[EntryKey] = set()
    for row in await CatalogUserEntryRepository(session).list_all():
        try:
            entry = parse_entry(row.entry)
        except CatalogFormatError as exc:
            logger.warning("User-modified entry %s/%s (%s) could not be read, skipped: %s", row.maker, row.name, row.media_type, exc)
            continue
        if (entry.maker, entry.name, entry.media_type) != (row.maker, row.name, row.media_type):
            logger.warning("User-modified entry %s/%s (%s) does not match the identity of its row, skipped", row.maker, row.name, row.media_type)
            continue
        entries.append(entry)
        if row.user_created:
            created.add(entry.key)
    return UserEntries(entries, frozenset(created))


_RELOADS = LatestReadWins()


async def reload_user_entries(session: AsyncSession) -> None:
    """Load user copies from the user entry table and hand them to catalog queries. Called at app startup and after each write commits; when concurrent, the one that started reading later wins."""
    await _RELOADS.reload(
        lambda: load_user_entries(session),
        lambda loaded: catalog.install_user_entries(loaded.entries, loaded.created),
    )


class _Unset(Enum):
    UNSET = "unset"


#: Default for ``edited_entry``'s ``price``: don't change the price table. ``None`` is a meaningful value (clear the price table).
UNSET: Final = _Unset.UNSET


def edited_entry(
    current: CatalogEntry,
    *,
    display_name: str | None = None,
    facts: Mapping[str, object] | None = None,
    price: Mapping[str, object] | _Unset | None = UNSET,
) -> CatalogEntry:
    """Change the display name, model facts and price table on the current entry, producing a new whole copy; other fields (aliases, context length, etc.) are carried over as is.

    ``facts`` gives only the keys to change; ``price`` is the whole price table, ``None`` means clear (call cost recorded as
    unpriced), not passed means unchanged. Everything is validated against the catalog data format and media type; raises
    :class:`EntryEditRejected` if invalid.
    """
    raw = dump_entry(current)
    if display_name is not None:
        raw["display_name"] = display_name.strip()
    if facts is not None:
        raw["facts"] = {**cast("dict[str, object]", raw["facts"]), **facts}
    if price is None:
        raw.pop("price", None)
    elif not isinstance(price, _Unset):
        raw["price"] = price
    issues = check_entry(raw)
    if issues:
        raise EntryEditRejected("catalog_entry_invalid", field=issues[0].path)
    return parse_entry(raw)


async def save_user_entry(session: AsyncSession, entry: CatalogEntry) -> None:
    """Store the user copy of the entry; the entry stops following official from then on."""
    await CatalogUserEntryRepository(session).put(entry.key, dump_entry(entry))


def new_entry(
    *,
    maker: str,
    name: str,
    media_type: str,
    display_name: str | None = None,
    facts: Mapping[str, object] | None = None,
    price: Mapping[str, object] | None = None,
) -> CatalogEntry:
    """A new entry filled in manually by the user: fields missing from ``facts`` take the media type's defaults; ``price`` not filled means unpriced.

    When the display name is empty the model name is used. Validated against the catalog data format, raising
    :class:`EntryEditRejected` if invalid; if the catalog already has a model with the same name (official model name and
    model aliases equal after ``docs/adr/0105`` normalization) it raises ``catalog_entry_exists``, asking the user to pick it directly.
    """
    maker, name = maker.strip(), name.strip()
    if media_type not in MEDIA_TYPES:
        raise EntryEditRejected("catalog_entry_invalid", field="media_type")
    if not maker:
        raise EntryEditRejected("catalog_entry_invalid", field="maker")
    if not name:
        raise EntryEditRejected("catalog_entry_invalid", field="name")
    raw: dict[str, object] = {
        "maker": maker,
        "name": name,
        "media_type": media_type,
        "display_name": (display_name or "").strip() or name,
        "facts": dict(facts or {}),
    }
    if price is not None:
        raw["price"] = dict(price)
    if issues := check_entry(raw):
        raise EntryEditRejected("catalog_entry_invalid", field=issues[0].path)
    entry = parse_entry(raw)
    if catalog.find_entry(name, media_type=media_type) is not None or catalog.get_entry(entry.key) is not None:
        raise EntryEditRejected("catalog_entry_exists", name=name)
    return entry


async def create_user_entry(session: AsyncSession, entry: CatalogEntry) -> None:
    """Store a user-created entry; the entry doesn't follow official. The caller validates with :func:`new_entry` first."""
    await CatalogUserEntryRepository(session).put(entry.key, dump_entry(entry), user_created=True)


async def discard_user_entry(session: AsyncSession, key: EntryKey) -> None:
    """Restore official data: discard the user copy. Rejected when the entry isn't in official data (user-created); does nothing when there's no copy."""
    if catalog.official_entry(key) is None:
        raise EntryEditRejected("catalog_entry_no_official", not_found=catalog.get_entry(key) is None)
    await CatalogUserEntryRepository(session).delete(key)
