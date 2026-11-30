"""Derivative sheets move along with renames: the image, version history and artifact-manifest key (see
``docs/adr/0072``).

A derivative sheet's on-disk coordinates are fully determined by the two name segments
rename the image is neither under the new coordinates nor referenced by any registration.

Renaming the base look and renaming a derivative differ only in which segment changes; the disk actions have the
same shape, so they share one plan: the caller gives (old base name -> new base name) and a set of (old
derivative name -> new derivative name); this module computes all actions and hands them back, so the "zero-write
pre-check" and "ordered write to disk" happen under the caller's same lock and the same formal transaction.

Paired with :mod:`lib.project.asset_trash`: there, all three go into the project trash together when the
registration disappears; here, all three move together when the registration is renamed.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from lib.artifacts.artifact_manifest import ArtifactEntryRekeyPlan, ArtifactManifest, ArtifactManifestAdapter
from lib.artifacts.version_manager import VersionManager
from lib.infra.project_write_journal import track_write
from lib.project.asset_derivatives import (
    DERIVATIVE_ASSET_TYPE,
    derivative_artifact_id,
    derivative_artifact_key,
    derivative_sheet_dir,
    derivative_sheet_relative_path,
    derivative_table,
    derivative_version_dir,
)
from lib.project.asset_rename import AssetRenameFileCollisionError
from lib.project.asset_types import ASSET_SPECS, DERIVATIVES_FIELD, normalize_asset_name
from lib.project.resource_paths import CHARACTER_DERIVATIVE_RESOURCE_TYPE

_SHEET_FIELD = ASSET_SPECS[DERIVATIVE_ASSET_TYPE].sheet_field


@dataclass(frozen=True, slots=True)
class DerivativeSheetRelocation:
    """All disk actions a rename must perform on derivative sheets, computed at planning time and executed at write time.

    ``relocate`` moves images and version history, ``commit_manifest`` re-keys the manifest in the caller's formal
    transaction. Both steps are idempotent: a missing source is skipped, and after a mid-way failure rerunning the
    same rename converges.
    """

    moves: tuple[tuple[Path, Path], ...]
    version_renames: tuple[tuple[str, str], ...]
    manifest_plans: tuple[ArtifactEntryRekeyPlan, ...]
    retired_dirs: tuple[Path, ...]
    files: int
    _version_manager: VersionManager

    def relocate(self) -> None:
        """Move images and version snapshots, finally removing the emptied old directories."""
        for source, destination in self.moves:
            if source.exists():
                destination.parent.mkdir(parents=True, exist_ok=True)
                track_write(source, destination)
                os.replace(source, destination)
        for old_id, new_id in self.version_renames:
            self._version_manager.rename_resource(CHARACTER_DERIVATIVE_RESOURCE_TYPE, old_id, new_id)
        for directory in self.retired_dirs:
            # Non-empty, nonexistent or no permission are not errors: the directory is only a container, leaving it affects no
            # registration.
            with contextlib.suppress(OSError):
                directory.rmdir()  # hard-delete: infra -- 衍生图搬走后的空目录

    def commit_manifest(self) -> None:
        """Re-key each derivative's manifest entry to the new id. The plans' keys are disjoint, so committing each by CAS is
        safe.
        """
        for plan in self.manifest_plans:
            plan.commit()


def plan_derivative_sheet_relocation(
    project_dir: Path,
    *,
    manifest_adapter: ArtifactManifestAdapter | None,
    old_owner: str,
    new_owner: str,
    renames: Sequence[tuple[str, str]],
    carry_unlisted: bool = True,
) -> DerivativeSheetRelocation:
    """Plan the relocation of a set of derivative sheets; read-only, writes no bytes.

    ``renames`` is (old derivative name -> new derivative name): when renaming the base look both segments of each
    pair are the same; when renaming a derivative there is only one pair. When renaming the base look, additionally
    move **all** files under the old base directory and remove the old directory -- same reasoning as
    :func:`lib.project.asset_rename.plan_asset_file_renames`: in-progress generation intermediates with incomplete
    fields shouldn't remain under the old name; when the base look isn't renamed, only the renamed derivative is
    touched and sibling images of the same base look are unaffected. With ``carry_unlisted=False`` only the
    derivatives listed in ``renames`` are moved and the old directory is not removed: an asset merge moves only some
    derivatives, and the caller cleans up the rest separately.

    Raises:
        AssetRenameFileCollisionError: a target path of the move is already taken by someone else.
        AssetRenameHistoryCollisionError: the new id already has version history belonging to another derivative.



    Raises:
    """
    owner_moved = normalize_asset_name(old_owner) != normalize_asset_name(new_owner)
    stem_map = {normalize_asset_name(old): new for old, new in renames}

    moves: list[tuple[Path, Path]] = []
    planned: set[Path] = set()
    source_dir = project_dir / derivative_sheet_dir(old_owner)
    destination_dir = project_dir / derivative_sheet_dir(new_owner)
    if source_dir.is_dir():
        for file in sorted(source_dir.iterdir()):
            if not file.is_file():
                continue
            new_stem = stem_map.get(normalize_asset_name(file.stem)) or (
                file.stem if owner_moved and carry_unlisted else None
            )
            if new_stem is None:
                continue
            destination = destination_dir / (new_stem + file.suffix)
            if destination == file:
                continue
            if destination in planned or (destination.exists() and not destination.samefile(file)):
                raise AssetRenameFileCollisionError(destination)
            planned.add(destination)
            moves.append((file, destination))

    version_manager = VersionManager(project_dir)
    manifest = ArtifactManifest(manifest_adapter) if manifest_adapter is not None else None
    version_renames: list[tuple[str, str]] = []
    manifest_plans: list[ArtifactEntryRekeyPlan] = []
    snapshots = 0
    for old_name, new_name in renames:
        old_id = derivative_artifact_id(old_owner, old_name)
        new_id = derivative_artifact_id(new_owner, new_name)
        if old_id == new_id:
            continue
        # dry-run turns "someone else's history already under the new id" into a zero-write stop here, same basis as base
        # look renames.
        snapshots += version_manager.rename_resource(CHARACTER_DERIVATIVE_RESOURCE_TYPE, old_id, new_id, dry_run=True)
        version_renames.append((old_id, new_id))
        if manifest is not None:
            manifest_plans.append(
                manifest.plan_entry_rekey(
                    derivative_artifact_key(old_owner, old_name),
                    derivative_artifact_key(new_owner, new_name),
                    artifact_path_rewrites={
                        derivative_sheet_relative_path(old_owner, old_name): derivative_sheet_relative_path(
                            new_owner, new_name
                        )
                    },
                )
            )

    return DerivativeSheetRelocation(
        moves=tuple(moves),
        version_renames=tuple(version_renames),
        manifest_plans=tuple(manifest_plans),
        # The base look was renamed, so the old base's two container directories are obsolete; derivative renames within
        # the same base look don't touch directories.
        retired_dirs=(
            (source_dir, project_dir / derivative_version_dir(old_owner)) if owner_moved and carry_unlisted else ()
        ),
        files=len(moves) + snapshots,
        _version_manager=version_manager,
    )


def rewrite_derivative_sheet_paths(
    entry: Mapping[str, Any],
    *,
    old_owner: str,
    new_owner: str,
    renames: Sequence[tuple[str, str]],
) -> int:
    """Rewrite sheet paths in derivative entries to the new coordinates in place; return the number rewritten.

    Only touch fields whose value exactly equals the canonical path of the old coordinates -- same rule as
    :func:`lib.project.asset_rename.rewrite_entry_paths`: paths pointing elsewhere are outside the move, and changing
    the field would instead blank a valid reference.
    """
    table = entry.get(DERIVATIVES_FIELD)
    if not isinstance(table, dict):
        return 0
    count = 0
    for old_name, new_name in renames:
        # The entry's key may already have been changed to the new name by the caller, or still be the old name (derivative
        # names don't change when the base look is renamed).
        derivative = table.get(new_name) if new_name in table else table.get(old_name)
        if not isinstance(derivative, dict):
            continue
        value = derivative.get(_SHEET_FIELD)
        renamed = derivative_sheet_relative_path(new_owner, new_name)
        if not isinstance(value, str) or not value or value == renamed:
            continue
        current = PurePosixPath(value.replace("\\", "/")).as_posix()
        if normalize_asset_name(current) != normalize_asset_name(derivative_sheet_relative_path(old_owner, old_name)):
            continue
        derivative[_SHEET_FIELD] = renamed
        count += 1
    return count


def owner_derivative_renames(entry: Mapping[str, Any] | None) -> tuple[tuple[str, str], ...]:
    """Rename pairs when the base look is renamed: each derivative keeps its own name and only moves directory with the
    base look.
    """
    return tuple((name, name) for name in derivative_table(entry))


__all__ = [
    "DerivativeSheetRelocation",
    "owner_derivative_renames",
    "plan_derivative_sheet_relocation",
    "rewrite_derivative_sheet_paths",
]
