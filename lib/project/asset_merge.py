"""Pure-function layer of asset merge: repointing references to the kept asset, planning which derivatives stay or go,
and the impact report.

A merge combines two same-type assets that were registered for the same identity into one (see
``docs/adr/0057``, ``docs/adr/0092``): all references to the merged-away asset are repointed to the kept asset,
which itself stays unchanged, only gaining aliases or derivatives. It is not "rename to an existing name"; a rename
that hits an existing name is always refused.

Two ways to merge:

- **Merge as base look**: the merged-away name and its aliases are appended to the kept asset's aliases;
- **Merge as derivative** (characters only): the merged-away asset becomes a derivative of the kept asset, named
  (kept/merged); speakers carry only the base name (see ``docs/adr/0072``) and are repointed to the kept asset.

In both, when a derivative has the same name as an existing derivative of the kept asset (by
:func:`find_derivative_name`, case-only differences count too), it is merged into that existing one and references
are rewritten to its name.

This module holds only the side-effect-free parts (rewriting payloads in place, returning counts and plans), so
:meth:`lib.project.project_manager.ProjectManager.merge_asset` can scan first and then write, under the same set of
locks as rename.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from lib.artifacts.artifact_manifest import ArtifactKey, ArtifactKind, ArtifactManifestError, ArtifactStatus
from lib.project.asset_derivatives import derivative_sheet_relative_path, derivative_table, find_derivative_name
from lib.project.asset_rename import asset_files_named
from lib.project.asset_types import ALIASES_FIELD, ASSET_SPECS, asset_name_comparison_key, resolve_asset_key
from lib.prompts.reference_image_numbering import reference_image_label
from lib.references.reference_catalog import build_reference_catalog, derivative_reference, split_derivative_reference
from lib.script.reference_video.text_parser import extract_mentions, remap_mentions, render_matched_mentions
from lib.script.script_editor import ScriptEditError, resolve_items
from lib.script.script_references import iter_reference_lists, iter_reference_sites
from lib.speech.speech_artifact_provenance import build_video_speech_basis
from lib.speech.speech_composition import admit_script_unit

#: Asset types that can be merged: types with aliases (character, scene, prop). Products have no aliases, so the
#: merged-away name would have nowhere to be recorded.
MERGEABLE_ASSET_TYPES: tuple[str, ...] = tuple(
    asset_type for asset_type, spec in ASSET_SPECS.items() if ALIASES_FIELD in spec.extra_list_fields
)

MergeRejection = Literal["type_not_mergeable", "same_asset", "derivative_needs_character"]


class AssetMergeNotFoundError(KeyError):
    """The merged-away or kept asset doesn't exist in the asset table."""

    def __init__(self, name: str):
        super().__init__(name)
        self.name = name


class AssetMergeRejectedError(ValueError):
    """This merge is invalid (type not mergeable, merging into itself, non-character merged as derivative); rejected as a
    whole, nothing written.
    """

    def __init__(self, reason: MergeRejection, detail: str):
        super().__init__(detail)
        self.reason: MergeRejection = reason


@dataclass(frozen=True, slots=True)
class ReferenceChanges:
    """Number of references rewritten in one payload, by location: reference arrays, speakers, and marks in body text and
    visual descriptions.
    """

    names: int = 0
    speakers: int = 0
    mentions: int = 0

    @property
    def total(self) -> int:
        return self.names + self.speakers + self.mentions


@dataclass(frozen=True, slots=True)
class AssetMergeEpisodeImpact:
    """The merge's impact on one episode: references rewritten per location, and the number of storyboard images and
    videos that will go from current to stale.

    ``script_plan`` / ``script`` / ``draft`` count only reference arrays (split by file); speakers and marks are not
    split by file and are counted in ``speaker`` and ``prompt_text`` respectively; the sum of all items is the
    episode's total reference rewrites.
    """

    episode: int
    script_plan: int = 0
    script: int = 0
    draft: int = 0
    prompt_text: int = 0
    speaker: int = 0
    storyboards: int = 0
    videos: int = 0

    @property
    def references(self) -> int:
        return self.script_plan + self.script + self.draft + self.prompt_text + self.speaker


@dataclass(frozen=True, slots=True)
class AssetMergeReport:
    """Impact report of an asset merge. The dry-run preview and the actual run share the same scan, so the numbers always
    match.
    """

    table: str
    source: str
    target: str
    as_derivative: bool
    aliases_added: tuple[str, ...]
    #: Derivative name created when merging as derivative; when the kept asset already has a derivative of the same name
    #: (case-only differences count), it is merged into that one and this is ``None``.
    derivative_created: str | None
    derivatives_moved: tuple[str, ...]
    #: Derivatives under the merged-away asset with the same name (case-only differences count) as an existing derivative
    #: of the kept asset, merged into that existing one (their descriptions and sheets are not kept).
    derivatives_folded: tuple[str, ...]
    episodes: tuple[AssetMergeEpisodeImpact, ...]
    dry_run: bool

    @property
    def references(self) -> int:
        return sum(item.references for item in self.episodes)


@dataclass(frozen=True, slots=True)
class DerivativeMergePlan:
    """How the merged character's derivatives are handled: created, moved, or merged into the kept asset's existing
    same-name derivative, and the derivative names references are rewritten to accordingly.
    """

    created: str | None = None
    moved: tuple[str, ...] = ()
    folded: tuple[str, ...] = ()
    #: When merging as derivative, the derivative name of the merged-away base look under the kept asset (newly created,
    #: or the existing derivative merged into), in comparison coordinates.
    source_derivative: str | None = None
    #: Merged-away asset's derivative (comparison coordinates) -> its derivative name under the kept asset (comparison
    #: coordinates); the two differ when merged into an existing derivative differing only in case.
    derivative_names: Mapping[str, str] = field(default_factory=dict)

    def kept_derivative(self, derivative: str) -> str:
        """What a derivative under the merged-away asset (comparison coordinates) is called under the kept asset after the
        merge; returned unchanged if it is not a derivative of the merged-away asset.
        """
        return self.derivative_names.get(derivative, derivative)

    def carried_references(self, source: str, target: str) -> dict[str, str]:
        """Derivatives moved under the kept asset: post-merge reference name -> pre-merge reference name (comparison
        coordinates).

        Moved derivatives bring their images along and references just change names; those merged into an existing
        derivative switch to a different image and are not included.
        """
        return {
            derivative_reference(asset_name_comparison_key(target), asset_name_comparison_key(name)): (
                derivative_reference(asset_name_comparison_key(source), asset_name_comparison_key(name))
            )
            for name in self.moved
        }


def merged_reference(
    name: str,
    source: str,
    target: str,
    *,
    as_derivative: bool,
    speaker: bool,
    derivatives: DerivativeMergePlan,
) -> str | None:
    """Rewrite one reference name per a merge; return ``None`` when unrelated to the merged-away asset.

    and is still repointed to the kept asset. Derivative names are rewritten per the *derivatives* plan: when merged
    into an existing derivative differing only in case, the existing derivative's name is used.
    """
    key = asset_name_comparison_key(name)
    source_key = asset_name_comparison_key(source)
    base, derivative = split_derivative_reference(key)
    if derivative:
        return derivative_reference(target, derivatives.kept_derivative(derivative)) if base == source_key else None
    if key != source_key:
        return None
    if as_derivative and not speaker:
        return derivative_reference(target, derivatives.source_derivative or source_key)
    return target


def merge_payload_references(
    payload: dict[str, Any],
    asset_type: str,
    source: str,
    target: str,
    *,
    as_derivative: bool = False,
    derivatives: DerivativeMergePlan,
) -> ReferenceChanges:
    """Repoint references to the merged-away asset in a script / draft payload to the kept asset in place; return rewrite
    counts per location.

    The locations are the same as for rename (:func:`lib.script.script_references.iter_reference_sites`). Unlike
    rename, the kept asset may already be in the same reference array, so after rewriting it is de-duplicated by
    comparison coordinates, keeping only the first occurrence. In legacy scripts the merged-away entry in the embedded
    top-level ``characters`` mirror is deleted outright and counted as a reference-array rewrite.
    """
    spec = ASSET_SPECS[asset_type]
    names = speakers = mentions = 0
    written: set[str] = set()

    def remap_for(kind: str) -> tuple[Callable[[str, bool], str | None], list[int]]:
        hits = [0]

        def remap(name: str, is_speaker: bool) -> str | None:
            merged = merged_reference(
                name,
                source,
                target,
                as_derivative=as_derivative,
                speaker=is_speaker and kind == "text",
                derivatives=derivatives,
            )
            if merged is None:
                return None
            hits[0] += 1
            return f"@[{merged}]"

        return remap, hits

    for kind, value, write in iter_reference_sites(
        payload, frozenset(spec.reference_list_fields), with_speaker=asset_type == "character"
    ):
        if kind in ("text", "scene"):
            remap, hits = remap_for(kind)
            rewritten = remap_mentions(value, remap)
            if hits[0]:
                write(rewritten)
                mentions += hits[0]
            continue
        # The target of the new-asset list, like speakers, only accepts base looks: when merging as derivative, repoint to
        merged = merged_reference(
            value,
            source,
            target,
            as_derivative=as_derivative,
            speaker=kind in ("speaker", "target"),
            derivatives=derivatives,
        )
        if merged is None:
            continue
        write(merged)
        if kind == "speaker":
            speakers += 1
        else:
            names += 1
            written.add(asset_name_comparison_key(merged))

    for items in iter_reference_lists(payload, frozenset(spec.reference_list_fields)):
        seen: set[str] = set()
        kept: list[Any] = []
        for item in items:
            if isinstance(item, str):
                key = asset_name_comparison_key(item)
                if key in written and key in seen:
                    continue
                seen.add(key)
            kept.append(item)
        if len(kept) != len(items):
            items[:] = kept

    if asset_type == "character":
        embedded = payload.get("characters")
        embedded_key = resolve_asset_key(embedded, source) if isinstance(embedded, dict) else None
        if isinstance(embedded, dict) and embedded_key is not None:
            del embedded[embedded_key]
            names += 1

    return ReferenceChanges(names=names, speakers=speakers, mentions=mentions)


def visual_reference_signature(item: Mapping[str, Any], asset_type: str) -> tuple[object, ...]:
    """The references in one entry that determine its visual artifacts: reference arrays, and visual marks in visual
    descriptions and body text (excluding the speaker slot).

    For entries whose signature differs before and after the merge, the registered basis of their storyboard image or
    reference-to-video no longer matches and they go from current to stale. Speakers and the speaker slot of dialogue
    marks don't enter the visual basis; entries where only those change don't count.
    """
    spec = ASSET_SPECS[asset_type]
    lists = tuple(
        tuple(item.get(name) or ()) for name in spec.reference_list_fields if isinstance(item.get(name), list)
    )
    image_prompt = item.get("image_prompt")
    scene = image_prompt.get("scene") if isinstance(image_prompt, Mapping) else image_prompt
    text = item.get("text")
    text_mentions = tuple(extract_mentions(text)) if isinstance(text, str) else ()
    return (lists, scene if isinstance(scene, str) else None, text_mentions)


def storyboard_reference_signature(
    item: Mapping[str, Any], asset_type: str, identities: Mapping[str, str]
) -> tuple[object, ...]:
    """The references in one entry that determine its storyboard image, compared by the images referenced.

    The storyboard image basis records no asset names, only reference image content (``without_asset_names``): names
    of usable reference images are replaced with the content identities in *identities*; missing images still
    distinguish gaps by name. In body text only the reference images actually selected in the reference array are
    replaced.
    """
    remapped = dict(item)
    spec = ASSET_SPECS[asset_type]
    selected: dict[str, str] = {}
    for name in spec.reference_list_fields:
        names = item.get(name)
        if isinstance(names, list):
            selected.update(
                (key, identities[key])
                for value in names
                if isinstance(value, str) and (key := asset_name_comparison_key(value)) in identities
            )
            remapped[name] = [
                identities.get(asset_name_comparison_key(value), value) if isinstance(value, str) else value
                for value in names
            ]
    image_prompt = item.get("image_prompt")
    scene = image_prompt.get("scene") if isinstance(image_prompt, Mapping) else image_prompt
    if isinstance(scene, str):
        remapped["image_prompt"] = remap_mentions(
            scene, lambda name, _speaker: f"@[{selected[name]}]" if name in selected else None
        )
    return visual_reference_signature(remapped, asset_type)


def storyboard_reference_identities(project_dir: Path, project: dict[str, Any], asset_type: str) -> dict[str, str]:
    """Registered and usable asset reference images: reference name -> content identity; references without an image are
    not in the mapping.
    """
    from lib.artifacts.generation_input import project_input_observation
    from lib.artifacts.visual_artifact_provenance import visual_file_digest

    observation = project_input_observation(project_dir)
    catalog = build_reference_catalog(project)
    identities: dict[str, str] = {}
    for name in catalog.reference_names(asset_type):
        reference = catalog.lookup(asset_type, name)
        if reference is None or not isinstance(reference.asset, Mapping):
            continue
        sheet = reference.asset.get(reference.spec.sheet_field)
        registered = observation.registered(ArtifactKey.asset_sheet(asset_type, name))
        if not isinstance(sheet, str) or registered is None or registered.artifact_path != sheet:
            continue
        observed = observation.observe(sheet)
        if observed is not None:
            try:
                identities[name] = f"sha256:{visual_file_digest(observed.path)}"
            except OSError:
                continue
    return identities


#: Asks "is this artifact current right now, and does its basis change with script references":
#: ``(manifest key, artifact path field value) -> bool``.
CurrentArtifactProbe = Callable[[ArtifactKey, object], bool]


def current_artifact_probe(project_dir: Path) -> CurrentArtifactProbe:
    """Probe that judges currency from the artifact manifest; answers "no" for everything when the project has no usable
    manifest (not upgraded, manifest corrupt).

    A selected manually uploaded storyboard image or video is judged by the uploaded bytes; script references, speakers
    and grid reference images are not its inputs, a merge won't make it stale, so it also answers "no". The upload
    basis is decided by the planner (selected version is an upload and its bytes match the formal file); it isn't
    inferred separately here.
    """
    # artifact_currency depends on project_manager via artifact planning; a module-level import would create a cycle.
    from lib.artifacts.artifact_currency import ArtifactCurrencyResolver
    from lib.artifacts.visual_artifact_provenance import (
        UPLOADED_STORYBOARD_BASIS_KIND,
        UPLOADED_VIDEO_BASIS_KIND,
    )

    uploaded_basis_kinds = {
        ArtifactKind.EPISODE_STORYBOARD: UPLOADED_STORYBOARD_BASIS_KIND,
        ArtifactKind.EPISODE_VIDEO: UPLOADED_VIDEO_BASIS_KIND,
    }

    try:
        resolver = ArtifactCurrencyResolver(project_dir)
    except (ArtifactManifestError, OSError, ValueError):
        return lambda _key, _path: False

    def is_current(key: ArtifactKey, artifact_path: object) -> bool:
        if not isinstance(artifact_path, str) or not artifact_path:
            return False
        try:
            if resolver.compare(key, artifact_path=artifact_path).status is not ArtifactStatus.CURRENT:
                return False
            uploaded_kind = uploaded_basis_kinds.get(key.kind)
            if uploaded_kind is not None:
                basis = resolver.resolve_basis(key)
                return basis is None or basis.kind != uploaded_kind
            return True
        except (ArtifactManifestError, OSError, RuntimeError, TypeError, ValueError):
            return False

    return is_current


def speech_signature(kind: str, item: Mapping[str, Any]) -> str | None:
    """The part of an entry that enters the video audio basis (speaker and text of character dialogue lines); ``None``
    when it can't enter speech synthesis.

    Excludes voice settings: a merge only changes speakers, and when the speaker doesn't change, neither side's voice
    settings enter this entry's basis.
    """
    try:
        admission = admit_script_unit(kind, item)
        if not admission.allowed:
            return None
        return build_video_speech_basis(admission.preparation).digest
    except (TypeError, ValueError):
        return None


def grid_merge_references(
    project_dir: Path, asset_type: str, source: str, folded_derivatives: Sequence[str]
) -> tuple[set[str], dict[str, tuple[str, ...]]]:
    """IDs of grids that would lose a shared reference image, and the currently usable frozen reference image names of
    each grid.
    """
    from lib.artifacts.artifact_planner import TargetStatePlanner

    removed = [
        *asset_files_named(project_dir, ASSET_SPECS[asset_type], source),
        *(project_dir / derivative_sheet_relative_path(source, name) for name in folded_derivatives),
    ]
    removed_paths = {
        unicodedata.normalize("NFC", path.relative_to(project_dir).as_posix())
        for path in removed
        if path.is_file() and not path.is_symlink()
    }
    try:
        grids = TargetStatePlanner(project_dir).load_grid_records()
    except (ArtifactManifestError, OSError, ValueError):
        # Same as current_artifact_probe: artifacts whose basis can't be read are not counted as going from current to stale.
        return set(), {}
    outdated = {
        grid.id
        for grid in grids
        if any(
            unicodedata.normalize("NFC", reference.path) in removed_paths for reference in grid.reference_images or []
        )
    }
    names = {
        grid.id: tuple(
            reference.name for reference in grid.reference_images or [] if (project_dir / reference.path).is_file()
        )
        for grid in grids
    }
    return outdated, names


def grid_storyboard_reference_signature(item: Mapping[str, Any], reference_names: Sequence[str]) -> str | None:
    """A merge only rewrites mentions in this cell's visual prompt; numbering follows the grid's whole set of frozen
    reference images, not this cell's reference array.
    """
    image_prompt = item.get("image_prompt")
    scene = image_prompt.get("scene") if isinstance(image_prompt, Mapping) else image_prompt
    if not isinstance(scene, str):
        return None
    labels: dict[str, str] = {}
    for position, name in enumerate(reference_names):
        labels.setdefault(asset_name_comparison_key(name), reference_image_label(position))
    return render_matched_mentions(scene, labels.get)


def count_outdated_artifacts(
    before: dict[str, Any],
    after: dict[str, Any],
    asset_type: str,
    episode: int,
    is_current: CurrentArtifactProbe,
    *,
    storyboard_identities: Mapping[str, str],
    carried_references: Mapping[str, str],
    outdated_grid_ids: Collection[str],
    grid_reference_names: Mapping[str, Sequence[str]],
) -> tuple[int, int]:
    """``(storyboard image count, video count)`` that will go from current to stale after a final script is rewritten by
    the merge.

    Only counts artifacts that are current now and whose basis changes with references (a selected manually uploaded
    storyboard image doesn't count, see :func:`current_artifact_probe`); the criterion is the reference-related part of
    each registered basis:

    - Storyboard image: the referenced images changed (:func:`storyboard_reference_signature`); derivatives moved along
      with their images only changed names and don't count. The basis of grid-split shots is the reference images
      frozen in the grid record; the merge only renames and repaths in the record the derivatives moved with their
      images (*carried_references*, post-merge reference name -> pre-merge reference name); when a shared reference
      image is lost, the whole group of grid-split shots counts.
    - Reference-to-video: the visual references changed, or the speaker of a character dialogue line changed
      (:func:`speech_signature`).
    - Storyboard-to-video: the speaker changed. Its visual input is the storyboard image itself, unaffected by visual
      references until the storyboard image is regenerated.
    """
    try:
        before_items, id_field, kind = resolve_items(before)
        after_items, _id_field, _kind = resolve_items(after)
    except ScriptEditError:
        return 0, 0
    grid_renames = {previous: current for current, previous in carried_references.items()}
    storyboards = videos = 0
    for old, new in zip(before_items, after_items, strict=True):
        if not isinstance(old, dict) or not isinstance(new, dict):
            continue
        resource_id = old.get(id_field)
        if not isinstance(resource_id, str):
            continue
        visual_changed = visual_reference_signature(old, asset_type) != visual_reference_signature(new, asset_type)
        speech_changed = speech_signature(kind, old) != speech_signature(kind, new)
        generated = old.get("generated_assets")
        generated = generated if isinstance(generated, Mapping) else {}
        if generated.get("grid_id") is not None or generated.get("grid_cell_index") is not None:
            grid_id = generated.get("grid_id")
            names = grid_reference_names.get(grid_id, ()) if isinstance(grid_id, str) else ()
            renamed = tuple(grid_renames.get(asset_name_comparison_key(name), name) for name in names)
            storyboard_changed = (
                isinstance(grid_id, str) and grid_id in outdated_grid_ids
            ) or grid_storyboard_reference_signature(old, names) != grid_storyboard_reference_signature(new, renamed)
        else:
            storyboard_changed = storyboard_reference_signature(
                old, asset_type, storyboard_identities
            ) != storyboard_reference_signature(new, asset_type, storyboard_identities)
        if kind != "video_units" and storyboard_changed:
            storyboard_key = ArtifactKey.episode_storyboard(episode, resource_id)
            storyboards += is_current(storyboard_key, generated.get("storyboard_image"))
        if speech_changed or (kind == "video_units" and visual_changed):
            videos += is_current(ArtifactKey.episode_video(episode, resource_id), generated.get("video_clip"))
    return storyboards, videos


def plan_derivative_merge(
    source_entry: Mapping[str, Any] | None,
    target_entry: Mapping[str, Any] | None,
    source: str,
    *,
    as_derivative: bool,
) -> DerivativeMergePlan:
    """Plan what happens to the merged character's derivatives: move them under the kept asset; those with the same name
    as an existing derivative of the kept asset are merged into it.

    Same name is judged by :func:`find_derivative_name`, case-only differences count (derivative images are stored by
    name, both would land on the same file); merged derivatives use the existing derivative's name in references. When
    merging as derivative, first create a derivative named after the merged-away asset; if the kept asset already has a
    derivative of that name, merge into it instead of creating one. Derivatives under the merged-away asset with that
    same name are merged in as well.
    """
    kept: dict[str, None] = dict.fromkeys(derivative_table(target_entry))
    created: str | None = None
    source_derivative: str | None = None
    if as_derivative:
        source_key = asset_name_comparison_key(source)
        existing = find_derivative_name(kept, source_key)
        if existing is None:
            created = existing = source_key
            kept[source_key] = None
        source_derivative = asset_name_comparison_key(existing)
    moved: list[str] = []
    folded: list[str] = []
    names: dict[str, str] = {}
    for name in derivative_table(source_entry):
        existing = find_derivative_name(kept, name)
        if existing is None:
            moved.append(name)
            kept[name] = None
            existing = name
        else:
            folded.append(name)
        names[asset_name_comparison_key(name)] = asset_name_comparison_key(existing)
    return DerivativeMergePlan(
        created=created,
        moved=tuple(moved),
        folded=tuple(folded),
        source_derivative=source_derivative,
        derivative_names=names,
    )


__all__ = [
    "MERGEABLE_ASSET_TYPES",
    "AssetMergeEpisodeImpact",
    "AssetMergeNotFoundError",
    "AssetMergeRejectedError",
    "AssetMergeReport",
    "CurrentArtifactProbe",
    "DerivativeMergePlan",
    "MergeRejection",
    "ReferenceChanges",
    "count_outdated_artifacts",
    "current_artifact_probe",
    "grid_merge_references",
    "grid_storyboard_reference_signature",
    "merge_payload_references",
    "merged_reference",
    "plan_derivative_merge",
    "speech_signature",
    "storyboard_reference_identities",
    "storyboard_reference_signature",
    "visual_reference_signature",
]
