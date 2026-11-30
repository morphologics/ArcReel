"""Registry consistency: the resource registry is derived from a single source of truth.

`lib.project.resource_paths` is the single source of truth for "resource type -> path/extension";
VersionManager's `RESOURCE_TYPES` / `EXTENSIONS` are both derived from it. This test asserts the
derivation has not come apart: if someone changes VersionManager back to a hand-written copy that drifts
from the source of truth, it goes red immediately.
"""

from __future__ import annotations

from lib.artifacts.version_manager import VersionManager
from lib.project.resource_paths import RESOURCE_TYPES, resource_extension


def test_version_manager_derives_from_resource_paths() -> None:
    assert set(VersionManager.RESOURCE_TYPES) == set(RESOURCE_TYPES)
    assert {rt: resource_extension(rt) for rt in RESOURCE_TYPES} == VersionManager.EXTENSIONS
