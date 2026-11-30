"""v11->v12 migration: add an empty derivative table to existing characters; behavior unchanged.

``derivatives`` is a sub-table inside the character entry (derivative name -> change description relative to the
base look + sheet path), present only for types with ``AssetSpec.supports_derivatives`` enabled. Adding an empty
table spares the read side from distinguishing "field absent" from "field present but empty".

Only changes one field in ``project.json``, not scripts, drafts or the artifact manifest: an empty derivative table
doesn't change the identity of any artifact on disk and introduces no new references.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from lib.infra.json_io import atomic_write_json, load_json
from lib.project.asset_types import ASSET_SPECS, DERIVATIVES_FIELD

_TARGET_VERSION = 12


def migrate_project_dict(project: dict[str, Any]) -> dict[str, Any]:
    """Pure function: convert a v11-shaped project dict into the v12 shape. Idempotent.

    Only fills entries lacking the field: those already with a derivative table are kept as-is; buckets, entries or
    derivative tables hand-edited into non-dicts are likewise kept as-is, with their structural errors reported
    separately by DataValidator -- overwriting dirty values in migration would wipe what the user wrote by hand and keep
    that report from ever seeing the original shape. Doesn't change schema_version (written when the file-level migrate
    commits).
    """
    data = copy.deepcopy(project)
    for spec in ASSET_SPECS.values():
        if not spec.supports_derivatives:
            continue
        bucket = data.get(spec.bucket_key)
        if not isinstance(bucket, dict):
            continue
        for entry in bucket.values():
            if isinstance(entry, dict) and DERIVATIVES_FIELD not in entry:
                entry[DERIVATIVES_FIELD] = {}
    return data


def migrate_v11_to_v12(project_dir: Path) -> None:
    """v11->v12 file-level migration. A single atomic write, crash-retryable (either old value or new value, no half
    state).
    """
    pj = project_dir / "project.json"
    if not pj.exists():
        return
    data = load_json(pj)
    if not isinstance(data, dict):
        raise ValueError("project.json 必须是对象")
    # int-normalize the same way as the runner's version read: historical project.json may store a string version number
    if int(data.get("schema_version") or 0) >= _TARGET_VERSION:
        return
    migrated = migrate_project_dict(data)
    migrated["schema_version"] = _TARGET_VERSION
    atomic_write_json(pj, migrated)


__all__ = ["migrate_project_dict", "migrate_v11_to_v12"]
