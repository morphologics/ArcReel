"""Manifest file and data file.

The catalog data repository publishes two files: the manifest file ``manifest.json`` gives the dataset version
and the SHA-256 of the data file, and the data file ``catalog.json`` is the catalog data itself. The instance
first fetches the manifest file, and fetches the data file only when the dataset version is newer than the
local one, then reads the whole thing after verifying that the hash and version agree.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from .model import CatalogData
from .reading import CatalogFormatError, CatalogIssue, CatalogReader

MANIFEST_FILENAME = "manifest.json"
CATALOG_FILENAME = "catalog.json"

_MANIFEST_FIELDS = frozenset({"dataset_version", "sha256"})
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class CatalogManifest:
    dataset_version: str
    sha256: str


def _read_manifest(reader: CatalogReader, raw: object) -> CatalogManifest:
    data = reader.obj(raw, MANIFEST_FILENAME)
    reader.known_fields(data, MANIFEST_FILENAME, _MANIFEST_FIELDS)
    dataset_version = reader.dataset_version(data, MANIFEST_FILENAME)
    sha256 = reader.text(data, "sha256", MANIFEST_FILENAME)
    if sha256 and not _SHA256.fullmatch(sha256):
        reader.reject(f"{MANIFEST_FILENAME}.sha256", "invalid_sha256", "should be 64 lowercase hex characters")
    return CatalogManifest(dataset_version=dataset_version, sha256=sha256)


def parse_manifest(content: bytes) -> CatalogManifest:
    """Instance side reads the manifest file. Raises ``CatalogFormatError`` if it cannot be parsed."""
    reader = CatalogReader()
    manifest = _read_manifest(reader, _decode(reader, content, MANIFEST_FILENAME))
    if reader.fatal:
        raise CatalogFormatError(reader.fatal)
    return manifest


def _decode(reader: CatalogReader, content: bytes, filename: str) -> object:
    try:
        return json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        reader.reject(filename, "invalid_json", f"not valid JSON: {exc}")
        return None


def _read_files(reader: CatalogReader, manifest_content: bytes, catalog_content: bytes) -> CatalogData | None:
    manifest_raw = _decode(reader, manifest_content, MANIFEST_FILENAME)
    catalog_raw = _decode(reader, catalog_content, CATALOG_FILENAME)
    if reader.fatal:
        return None
    manifest = _read_manifest(reader, manifest_raw)
    if manifest.sha256 and hashlib.sha256(catalog_content).hexdigest() != manifest.sha256:
        reader.reject(f"{MANIFEST_FILENAME}.sha256", "sha256_mismatch", "does not match the SHA-256 of the data file")
    data = reader.catalog(catalog_raw)
    if manifest.dataset_version and manifest.dataset_version != data.dataset_version:
        reader.reject(
            f"{MANIFEST_FILENAME}.dataset_version", "dataset_version_mismatch", "does not match the dataset version of the data file"
        )
    return data


def load_catalog(manifest_content: bytes, catalog_content: bytes) -> CatalogData:
    """Instance side reads the raw bytes of a manifest file and data file pair.

    Raises ``CatalogFormatError`` if the hash or dataset version does not match or either file cannot be
    parsed; this dataset is rejected as a whole.
    """
    reader = CatalogReader()
    data = _read_files(reader, manifest_content, catalog_content)
    if reader.fatal or data is None:
        raise CatalogFormatError(reader.fatal)
    return data


def check_catalog_files(manifest_content: bytes, catalog_content: bytes) -> list[CatalogIssue]:
    """Build side validates a manifest file and data file pair and returns all issues; only an empty list may be published."""
    reader = CatalogReader()
    _read_files(reader, manifest_content, catalog_content)
    return reader.issues


def make_manifest(catalog_content: bytes) -> dict[str, str]:
    """Generate the content of the manifest file from the data file. Raises ``CatalogFormatError`` if the data file cannot be parsed."""
    reader = CatalogReader()
    data = reader.catalog(_decode(reader, catalog_content, CATALOG_FILENAME))
    if reader.fatal:
        raise CatalogFormatError(reader.fatal)
    return {"dataset_version": data.dataset_version, "sha256": hashlib.sha256(catalog_content).hexdigest()}
