"""Catalog composition: compose the model catalog read at runtime from official data and user modifications (docs/adr/0099, 0103).

- Official data: whichever of the factory snapshot and the official sync has the newer dataset version
  (:func:`newest_official`); entries present in the other but not in it are retained (:func:`merge_official`); sync never
  deletes model entries (docs/adr/0103).
- User modifications: a copy of the whole entry. An entry with a copy stops following the official data and only the
  copy is used; discarding the copy resumes following official. Entries created by the user (filled in manually when the
  official data didn't have them) don't follow official from the start; if official data later lists an entry with the
  same identity, it is still user-created, the official values are visible too, and the user can switch to the official data.

This module only does pure computation; storage and loading of copies is in ``lib.catalog.user_entries``, the in-process
cache in ``lib.catalog.query``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from arcreel_catalog_core import CatalogData, CatalogEntry, EntryKey, parse_dataset_version

#: Who maintains the entry: ``official`` follows official data; ``modified`` the user changed an official entry; ``user_created`` created and filled in by the user.
EntrySource = Literal["official", "modified", "user_created"]


def newest_official(candidates: Sequence[CatalogData]) -> CatalogData:
    """The candidate of official data with the newest dataset version; on equal versions the earlier one. ``candidates`` must not be empty."""
    newest = candidates[0]
    for candidate in candidates[1:]:
        if parse_dataset_version(candidate.dataset_version) > parse_dataset_version(newest.dataset_version):
            newest = candidate
    return newest


def retain_entries(newest: CatalogData, older: CatalogData) -> CatalogData:
    """Entries in ``older`` but not in ``newest`` are appended after ``newest``'s entries; the provider list and dataset version still come from ``newest``."""
    keys = {entry.key for entry in newest.entries}
    retained = tuple(entry for entry in older.entries if entry.key not in keys)
    return replace(newest, entries=newest.entries + retained) if retained else newest


def merge_official(snapshot: CatalogData, synced: CatalogData) -> CatalogData:
    """Official data composed from the factory snapshot and the official sync: take the one with the newer dataset version (snapshot on a tie), retaining entries unique to the other."""
    newest = newest_official((snapshot, synced))
    return retain_entries(newest, synced if newest is snapshot else snapshot)


@dataclass(frozen=True)
class ComposedCatalog:
    """The composed catalog. ``data`` is the catalog data read at runtime: entries replaced by user copies; the provider list and dataset version come from official data."""

    official: CatalogData
    data: CatalogData
    _official_by_key: Mapping[EntryKey, CatalogEntry]
    _user_keys: frozenset[EntryKey]
    _created_keys: frozenset[EntryKey]

    def source_of(self, key: EntryKey) -> EntrySource:
        if key not in self._user_keys:
            return "official"
        return "user_created" if key in self._created_keys or key not in self._official_by_key else "modified"

    def official_entry(self, key: EntryKey) -> CatalogEntry | None:
        """The entry with the same identity in official data; user-created entries have none until official data lists them."""
        return self._official_by_key.get(key)


def compose_catalog(
    official: CatalogData, user_entries: Iterable[CatalogEntry], created: Iterable[EntryKey] = ()
) -> ComposedCatalog:
    """User copies replace official entries by identity (keeping the official order); copies not in official data go last. ``created`` are the identities of user-created entries;
    copies not in official data are treated as user-created whether or not they are in it.
    """
    copies: dict[EntryKey, CatalogEntry] = {}
    for entry in user_entries:
        copies.setdefault(entry.key, entry)
    official_by_key: dict[EntryKey, CatalogEntry] = {}
    for entry in official.entries:
        official_by_key.setdefault(entry.key, entry)
    entries = tuple(copies.get(entry.key, entry) for entry in official.entries)
    entries += tuple(entry for key, entry in copies.items() if key not in official_by_key)
    data = replace(official, entries=entries) if copies else official
    return ComposedCatalog(official, data, official_by_key, frozenset(copies), frozenset(created) & copies.keys())
