"""Pure-function layer of cascading asset rename: script/draft reference rewriting, associated-file move planning and
the result report.

Assets use their name as identity (see docs/adr/0057), so a rename is a cascading transaction: the asset bucket
key, name references in all episode scripts and script_plan drafts (reference arrays / speaker / ``@[name]``
mentions), and associated files named after it (invariant "file stem = asset name") must all change at once. This
module holds the **side-effect-free** parts -- reference rewriting (edit dicts in place, return rewrite counts) and
file move planning (return a list of (src, dst)) -- so ProjectManager's orchestration entry point can scan first
(dry-run preview and execution share the same scan) and then write, under the lock. The reference preview before
deleting an asset (:class:`AssetDeletionPreview`) reuses the same scan.

Name references are always compared in comparison coordinates (strip + NFC, see
:func:`lib.project.asset_types.asset_name_comparison_key`): body text and reference arrays may carry surrounding
whitespace or be stored as NFD, and byte comparison would miss references to the same asset. File stems still only
use NFC, to avoid changing path semantics.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from lib.project.asset_types import (
    ASSET_SPECS,
    AssetSpec,
    asset_name_comparison_key,
    normalize_asset_name,
    rekey_equivalent_entries,
)
from lib.references.reference_catalog import renamed_reference, split_derivative_reference
from lib.script.grid.models import ReferenceImage
from lib.script.reference_video.text_parser import rewrite_mentions
from lib.script.script_references import iter_reference_sites


class AssetRenameNotFoundError(KeyError):
    """The old name doesn't exist in the asset bucket. The message includes a recovery hint (the previous rename may
    already have succeeded).
    """


class AssetRenameConflictError(ValueError):
    """The target name conflicts with an existing same-type asset under normalization; rejected as a whole, nothing
    written.
    """

    def __init__(self, conflict_name: str):
        super().__init__(f"Target name conflicts with existing asset {conflict_name!r} (NFC-normalized); "
            "choose another name or resolve that asset first")
        self.conflict_name = conflict_name


class AssetRenameFileCollisionError(ValueError):
    """A move target file is already taken; rejected as a whole, nothing written.

    The occupant is an orphan file without a matching asset (when there is an asset, :class:`AssetRenameConflictError`
    stops it first), and the ``os.replace`` at write time would silently destroy it.
    """

    def __init__(self, destination: Path):
        super().__init__(f"Migration target file already exists: {destination}; remove it or choose another name")
        self.destination = destination


class AssetRenameHistoryCollisionError(ValueError):
    """Retained version history already exists under the new name; rejected as a whole, nothing written.

    Earlier asset deletions only removed the asset bucket key, leaving version records and snapshots in the project:
    moving over them would overwrite that history irrecoverably. Same basis as orphan files -- better to fail loud and
    let the user deal with it first than to destroy silently.
    """

    def __init__(self, resource_id: str):
        super().__init__(f"New name {resource_id!r} already has retained version history; clear it or choose another name")
        self.resource_id = resource_id


@dataclass(frozen=True)
class AssetRenameReport:
    """Impact report of a cascading rename. The dry-run preview and the actual run share the same scan, so the numbers
    always match.
    """

    table: str
    old_name: str
    new_name: str
    episodes: int
    references: int
    files: int
    dry_run: bool


@dataclass(frozen=True)
class AssetEpisodeReferences:
    """Number of references to an asset in one episode."""

    episode: int
    references: int


@dataclass(frozen=True)
class AssetDeletionPreview:
    """Reference preview before deleting an asset: the same scan as rename; after deletion these references dangle.

    ``references`` is the total number of references, matching the rename preview for the same asset; ``episodes``
    lists, by episode number ascending, the part that can be attributed to an episode.
    """

    table: str
    name: str
    references: int
    episodes: tuple[AssetEpisodeReferences, ...]


#: "Name list" reference fields of each asset type in the script/draft skeleton. Only str elements in the list are
#: name references -- drama's top-level ``scenes`` is a list of shot dicts, same key but different shape from the
#: scene-name list in narration shots; element type is enough to tell them apart, no skeleton special case needed.
_LIST_FIELDS_BY_TYPE: dict[str, frozenset[str]] = {
    asset_type: frozenset(spec.reference_list_fields) for asset_type, spec in ASSET_SPECS.items()
}


def rewrite_payload_references(payload: dict, asset_type: str, old_name: str, new_name: str) -> int:
    """Rewrite name references to *old_name* in a script/draft payload to *new_name* in place; return the rewrite count.

    The set of locations is defined by :func:`lib.script.script_references.iter_reference_sites` (reference arrays,
    the ``speaker`` field, ``@[name]`` marks in unit body text and shot visual descriptions); ``character`` additionally
    has the top-level ``characters`` mirror dict embedded in legacy scripts, which needs re-keying + syncing path
    fields.

    by :func:`lib.references.reference_catalog.renamed_reference` -- a base look rename also rewrites all derivative
    references under it, a derivative rename touches only that character's set. ``speaker`` carries only base names,
    so a derivative rename naturally doesn't match it.

    Only recognizes the skeleton structure, doesn't validate semantics: structural validation is backstopped by the
    "no worse" guard of the unified write entry point.
    """
    list_fields = _LIST_FIELDS_BY_TYPE[asset_type]
    count = 0

    if asset_type == "character" and not split_derivative_reference(asset_name_comparison_key(old_name))[1]:
        # Legacy scripts embed a mirror of the character table in the top-level characters dict (the update_character_sheet
        # write path); re-key it and sync its sheet path field so the old name doesn't linger as a mirror. A derivative
        # rename doesn't touch the base look's key.
        embedded = payload.get("characters")
        if isinstance(embedded, dict):
            # Absorb unconditionally: when the winning key is already the new name (a rename that only changes encoding form),
            # the other equivalent key still carries the old path, so it can't be skipped just because the winning key looks
            # unchanged. The count looks at whether the key really changed.
            keys_before = list(embedded)
            entry = rekey_equivalent_entries(embedded, old_name, new_name)
            if entry is not None:
                if list(embedded) != keys_before:
                    count += 1
                if isinstance(entry, dict):
                    count += rewrite_entry_paths(entry, ASSET_SPECS[asset_type], old_name, new_name)

    for kind, value, write in iter_reference_sites(payload, list_fields, with_speaker=asset_type == "character"):
        if kind in ("text", "scene"):
            rewritten, changes = rewrite_mentions(value, old_name, new_name)
            if changes:
                write(rewritten)
                count += changes
            continue
        renamed = renamed_reference(value, old_name, new_name)
        if renamed is not None and renamed != value:
            write(renamed)
            count += 1
    return count


def rewrite_grid_reference_images(
    references: list[ReferenceImage],
    asset_type: str,
    old_name: str,
    new_name: str,
    path_rewrites: Mapping[str, str],
) -> int:
    """Rewrite entries pointing to *old_name* in the reference images frozen in grid records to *new_name* in place;
    return the rewrite count.

    A grid record freezes the reference images actually sent at generation time (path, name, type), and the basis of
    the grid and its grid-split shots is replayed from it; if a rename moves the sheet without updating the record,
    replay can't read the image and the grid is wrongly judged stale. Names are matched by :func:`renamed_reference`
    (base look renames include derivatives); paths are rewritten only when they hit *path_rewrites* (files actually
    moved by this rename, keys and values both project-relative paths) -- files not named after the asset aren't moved,
    so their original paths stay valid.
    """
    count = 0
    for reference in references:
        if reference.ref_type != asset_type:
            continue
        renamed = renamed_reference(reference.name, old_name, new_name)
        if renamed is None:
            continue
        path = path_rewrites.get(unicodedata.normalize("NFC", reference.path), reference.path)
        if renamed != reference.name or path != reference.path:
            reference.name = renamed
            reference.path = path
            count += 1
    return count


def renamed_file_stem(stem: str, old_name: str, new_name: str, *, allow_sequence: bool = False) -> str | None:
    """Derive the renamed stem from the "file stem = asset name" invariant; return None when unrelated to the old name.

    By default only accepts a stem that, after normalization, **exactly equals** the old name (sheet / reference image
    / reference audio). ``allow_sequence`` means all files at that location are mechanically named ``name_{seq}``
    (product multi-image sequences, see the sequenced naming in server/routers/files.py); then it **only** accepts
    ``oldname_{seq}``, no longer files whose stem exactly equals the old name: asset names themselves may contain an
    underscore plus digits (``validate_asset_name`` doesn't forbid it), so when products ``Cup_1`` and ``Cup`` coexist,
    the stem of ``Cup``'s first original image ``Cup_1.png`` exactly equals ``Cup_1``, and exact matching would treat
    it as ``Cup_1``'s own file. Don't enable ``allow_sequence`` for ordinary directories, otherwise a sibling asset
    "oldname_2"'s files would be swept along and its path fields left dangling.

    Comparison and joining are both done in normalized coordinates -- file names stored on macOS may be NFD.
    """
    normalized = normalize_asset_name(stem)
    target = normalize_asset_name(old_name)
    if not allow_sequence:
        return new_name if normalized == target else None
    prefix = f"{target}_"
    if normalized.startswith(prefix) and normalized[len(prefix) :].isdigit():
        return f"{new_name}_{normalized[len(prefix) :]}"
    return None


def renamed_relpath(rel: str, old_name: str, new_name: str, *, allow_sequence: bool = False) -> str | None:
    """Change the file stem in a path field value from the old name to the new name; return None when the stem is
    unrelated to the old name.
    """
    path = PurePosixPath(rel.replace("\\", "/"))
    new_stem = renamed_file_stem(path.stem, old_name, new_name, allow_sequence=allow_sequence)
    if new_stem is None:
        return None
    return str(path.with_name(new_stem + path.suffix))


def rewrite_entry_paths(entry: dict, spec: AssetSpec, old_name: str, new_name: str) -> int:
    """Sync the name-based path fields in an asset entry in place (sheet / reference image / reference audio / multi-image
    sequence); return the rewrite count.

    The rewrite scope is aligned dimension by dimension with the move scope of :func:`plan_asset_file_renames`, both
    using the same predicate: only touch values directly in the asset type's directory or its ``refs`` /
    ``refs_audio`` subdirectories whose stem matches the old name; the ``oldname_{seq}`` form is allowed only in the
    ``refs`` subdirectory of multi-image sequence assets, exact name everywhere else. Paths the user manually pointed
    elsewhere (e.g. ``thumbnails/oldname.png``) are not touched -- files there are outside the move scope, and changing
    the field would blank a previously valid reference.
    """
    base = PurePosixPath(spec.subdir)
    migrated_dirs = {base, base / "refs", base / "refs_audio"}
    sequenced_refs = "reference_images" in spec.extra_list_fields

    def rewrite(value: str, *, sequenced_field: bool = False) -> str | None:
        parent = PurePosixPath(value.replace("\\", "/")).parent
        if parent not in migrated_dirs:
            return None
        allow_sequence = sequenced_field and sequenced_refs and parent == base / "refs"
        renamed = renamed_relpath(value, old_name, new_name, allow_sequence=allow_sequence)
        return renamed if renamed != value else None

    count = 0
    for field in (spec.sheet_field, "reference_image", "reference_audio"):
        value = entry.get(field)
        if isinstance(value, str) and value:
            renamed = rewrite(value)
            if renamed is not None:
                entry[field] = renamed
                count += 1
    images = entry.get("reference_images")
    if isinstance(images, list):
        for i, value in enumerate(images):
            if isinstance(value, str) and value:
                renamed = rewrite(value, sequenced_field=True)
                if renamed is not None:
                    images[i] = renamed
                    count += 1
    return count


def _named_file_layout(spec: AssetSpec) -> tuple[tuple[PurePosixPath, bool], ...]:
    """Directories (project-relative) holding name-based asset files, and whether each allows the ``name_{seq}`` form."""
    base = PurePosixPath(spec.subdir)
    sequenced_refs = "reference_images" in spec.extra_list_fields
    return ((base, False), (base / "refs", sequenced_refs), (base / "refs_audio", False))


def _named_file_dirs(project_dir: Path, spec: AssetSpec) -> list[tuple[Path, bool]]:
    candidates = ((project_dir.joinpath(*directory.parts), allow) for directory, allow in _named_file_layout(spec))
    return [(directory, allow_sequence) for directory, allow_sequence in candidates if directory.is_dir()]


#: Path fields in an asset entry registering uploaded originals (reference images, reference audio, multi-image
#: sequences), owned by name.
REFERENCE_FILE_FIELDS = ("reference_image", "reference_audio", "reference_images")


def named_file_fields(spec: AssetSpec) -> tuple[str, ...]:
    """Name-owned file fields in entries of this type: the sheet field, plus the reference file fields registered for this
    type.
    """
    return (
        spec.sheet_field,
        *(
            field
            for field in REFERENCE_FILE_FIELDS
            if field in spec.extra_string_fields or field in spec.extra_list_fields
        ),
    )


def owns_named_file(spec: AssetSpec, name: str, rel: str) -> bool:
    """Project-relative path *rel* is a file under *name*; same criterion as :func:`asset_files_named`.

    Sheets, reference images and reference audio are owned by name and not shared across assets: rename only moves,
    delete only takes, and restore only adds back files under the asset's own name, so fields pointing elsewhere may
    dangle after these operations; writes therefore only accept paths under the asset's own name.
    """
    path = PurePosixPath(rel.replace("\\", "/"))
    for directory, allow_sequence in _named_file_layout(spec):
        if path.parent == directory:
            return renamed_file_stem(path.stem, name, name, allow_sequence=allow_sequence) is not None
    return False


def asset_files_named(project_dir: Path, spec: AssetSpec, name: str) -> list[Path]:
    """Files named *name* in this asset type's storage directory (sheet, original image, reference audio); same scope as
    the rename move.
    """
    return [
        file
        for directory, allow_sequence in _named_file_dirs(project_dir, spec)
        for file in sorted(directory.iterdir())
        if file.is_file() and renamed_file_stem(file.stem, name, name, allow_sequence=allow_sequence) is not None
    ]


def plan_asset_file_renames(
    project_dir: Path, spec: AssetSpec, old_name: str, new_name: str
) -> list[tuple[Path, Path]]:
    """Scan this asset type's storage directory, plan moves for files whose stem matches the old name, and return a list
    of ``(src, dst)``.

    Covers the sheet directory itself and its upload subdirectories (``refs`` / ``refs_audio``); version snapshots are
    moved separately by VersionManager. Scans by directory rather than trusting only the entry's path fields:
    generation intermediates may already be on disk under the old name with the field not yet written, and old-name
    files shouldn't linger.

    Hidden files are not excluded by file-name prefix: matching is decided only by whether the stem equals the asset
    name, which already excludes clutter (``.DS_Store``'s stem is ``.DS_Store``, atomic-write temp files look like
    ``tmpXXXX.tmp``), while a leading dot is a valid asset name; skipping them wholesale would leave stale path fields

    The ``oldname_{seq}`` form is allowed only in the ``refs`` subdirectory of multi-image sequence assets (entry has
    ``reference_images``) -- file names there are generated mechanically by sequence number on upload and can't be
    another asset's name; all other directories require an exact name, otherwise a sibling asset "oldname_2"'s sheet
    would be swept along.

    Raises :class:`AssetRenameFileCollisionError` when a target is taken: planning precedes any write, so it rejects as
    a whole with nothing written. Occupancy has two sources, both must be stopped: orphan files already on disk, and two
    source files in the same batch (e.g. same-named files in NFC / NFD encodings) hitting the same target -- if the
    latter were allowed, the second ``os.replace`` would eat the result of the first.

    On case-insensitive or normalization-insensitive file systems (APFS / NTFS), a rename changing only case or only
    encoding form makes the target resolve back to the source file itself; that isn't occupancy and is exempted via
    ``samefile``.

    This doesn't affect "rerun after mid-way failure converges" -- a completed move's ``src`` no longer exists, so the
    scan won't plan it again.

    Raises:
        AssetRenameFileCollisionError: a move target path is already taken by someone else or by another move in the
            same batch.








    Raises:
    """
    moves: list[tuple[Path, Path]] = []
    planned: set[Path] = set()
    for directory, allow_sequence in _named_file_dirs(project_dir, spec):
        for file in sorted(directory.iterdir()):
            if not file.is_file():
                continue
            new_stem = renamed_file_stem(file.stem, old_name, new_name, allow_sequence=allow_sequence)
            if new_stem is not None and file.stem != new_stem:
                destination = file.with_name(new_stem + file.suffix)
                if destination in planned:
                    raise AssetRenameFileCollisionError(destination)
                if destination.exists() and not destination.samefile(file):
                    raise AssetRenameFileCollisionError(destination)
                planned.add(destination)
                moves.append((file, destination))
    return moves


def foreign_named_file_field(
    spec: AssetSpec, name: str, entry: Mapping[str, object], values: Mapping[str, object]
) -> str | None:
    """If any path newly written into *values*' name-owned file fields is not under *name*, return the first such field;
    ``None`` if all are.

    Only looks at newly written values: values already in the entry committed unchanged don't count as new writes.
    """
    for field in named_file_fields(spec):
        value, current = values.get(field), entry.get(field)
        written = value if isinstance(value, list) else [value]
        kept = current if isinstance(current, list) else [current]
        if any(
            isinstance(item, str) and item and item not in kept and not owns_named_file(spec, name, item)
            for item in written
        ):
            return field
    return None


__all__ = [
    "REFERENCE_FILE_FIELDS",
    "AssetRenameConflictError",
    "AssetRenameFileCollisionError",
    "AssetRenameHistoryCollisionError",
    "AssetRenameNotFoundError",
    "AssetRenameReport",
    "asset_files_named",
    "foreign_named_file_field",
    "named_file_fields",
    "owns_named_file",
    "plan_asset_file_renames",
    "renamed_file_stem",
    "renamed_relpath",
    "rewrite_entry_paths",
    "rewrite_grid_reference_images",
    "rewrite_payload_references",
]
