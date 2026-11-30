"""Comparison of ``schema_version`` and tier determination, plus the threshold check of ``meta.min_app_version``.

A tier is only a hint signal for the user and **not a gate**: a definition of any tier must pass the current schema to be saved, and failing is an
ordinary validation error, unrelated to version. The determination serves two places: confirmation before import (file version vs current version) and the
newer/older relation of duplicate lineages (the existing definition's ``meta.version`` vs the file's).

Version convention: adding optional fields / relaxing constraints is a minor; removing fields / changing semantics is a major.
"""

from __future__ import annotations

import re
from enum import StrEnum

from packaging.version import InvalidVersion, Version

_SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")


class SchemaVersionLevel(StrEnum):
    """Tier of the file's ``schema_version`` relative to the current version."""

    DIRECT = "direct"
    WARNING = "warning"
    # File is newer, or has a lower major: needs user confirmation. The former may contain fields this version does not know, and the latter has changed semantics.
    # Also in this tier when the version is missing or not semver -- if newer/older cannot be determined, it should not be waved through silently.
    CONFIRM = "confirm"


class VersionRelation(StrEnum):
    """Newer/older relation of the existing definition's ``meta.version`` relative to the imported file."""

    NEWER = "newer"
    SAME = "same"
    OLDER = "older"


def parse_semver(value: object) -> tuple[int, int, int] | None:
    """Parse ``"1.2.3"`` into a comparable triple; returns None if it is not a semver string or a component has more digits than the integer conversion limit."""
    if not isinstance(value, str):
        return None
    match = _SEMVER.fullmatch(value)
    if match is None:
        return None
    major, minor, patch = match.groups()
    try:
        return int(major), int(minor), int(patch)
    except ValueError:
        return None


def schema_version_level(file_version: object, current_version: str) -> SchemaVersionLevel:
    """Determine the tier of the file version relative to the current version."""
    file_parsed = parse_semver(file_version)
    current_parsed = parse_semver(current_version)
    if file_parsed is None or current_parsed is None:
        return SchemaVersionLevel.CONFIRM
    if file_parsed == current_parsed:
        return SchemaVersionLevel.DIRECT
    if file_parsed > current_parsed or file_parsed[0] < current_parsed[0]:
        return SchemaVersionLevel.CONFIRM
    return SchemaVersionLevel.WARNING


def version_relation(existing_version: object, file_version: object) -> VersionRelation:
    """Newer/older of the existing definition relative to the imported file. If either side cannot be parsed it is treated as ``same``, and only a duplicate is reported without saying which is newer."""
    existing_parsed = parse_semver(existing_version)
    file_parsed = parse_semver(file_version)
    if existing_parsed is None or file_parsed is None or existing_parsed == file_parsed:
        return VersionRelation.SAME
    return VersionRelation.NEWER if existing_parsed > file_parsed else VersionRelation.OLDER


def meets_min_app_version(required: object, app_version: str) -> bool:
    """Whether the app version reaches the definition's declared ``meta.min_app_version``.

    The threshold accepts strict semver only; the app version is parsed as PEP 440, where a prerelease is lower than the release of the same number. If either side cannot be
    ordered, it counts as not satisfied.
    """
    if parse_semver(required) is None:
        return False
    try:
        return Version(app_version) >= Version(str(required))
    except InvalidVersion:
        return False
