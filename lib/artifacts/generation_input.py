"""生成输入：一个生成环节为一个目标按项目现状备齐的内容输入。

执行器、目标态规划器与最终提示词预览从同一份生成输入取参考图装配与缺口判定（见
``GLOSSARY.md``「生成输入」与 ``docs/adr/0073``「执行期沿用同一口径」）：

- 入口函数总是返回生成输入：已有的输入值加上全部缺口（``docs/adr/0098``）。缺口只拦生成——
  执行器与预览取 :attr:`ImageGenerationInput.refusal`，有缺口时它是 :class:`InputRefused`，执行器
  在服务端经唯一的翻译函数转成错误码；规划器照常取期望依据，缺的项在依据里记为缺席。
- 入口函数按生成环节分：分镜图 :func:`storyboard_image_input`、资产图 :func:`asset_sheet_input`、
  衍生资产图 :func:`derivative_sheet_input`，成立的生成输入同形，各带类型化的 semantics。
- 期望依据只经 ``expected_basis()`` 取得，登记依据只经 ``freeze()`` 取得，两者走同一个私有
  构造器 :func:`_visual_basis`，一致由构造保证（``docs/adr/0062``）。``freeze()`` 只接受没有
  缺口的生成输入，输入完整时期望依据与今天逐字节相同。
- 参考图集按装配序完整记录。超出模型上限时，预览与执行都拒绝该次生成。

本模块只经 :class:`InputObservation` 这一个 seam 读项目现状：不 import 服务端，也不调用
时效解析器——规划器调用它时不会递归回到自己。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol

from lib.artifacts.artifact_manifest import (
    ArtifactBasis,
    ArtifactInputClaim,
    ArtifactKey,
    ArtifactManifestAdapter,
    ArtifactManifestEntry,
    ProjectArtifactManifestAdapter,
)
from lib.artifacts.image_reference_snapshot import FrozenImageReferences, freeze_image_references
from lib.artifacts.input_gap import InputGap
from lib.artifacts.video_visual_provenance import resolve_video_aspect_ratio
from lib.artifacts.visual_artifact_provenance import (
    VisualReference,
    build_asset_sheet_visual_basis,
    build_storyboard_image_visual_basis,
    project_basis_records_asset_names,
)
from lib.project.asset_derivatives import (
    DERIVATIVE_ASSET_TYPE,
    DERIVATIVE_SOURCE_KIND,
    DERIVATIVE_SOURCE_ROLE,
    build_derivative_sheet_basis,
)
from lib.project.asset_types import ASSET_SPECS, DERIVATIVES_FIELD, AssetSpec, asset_name_comparison_key
from lib.prompts.prompt_builders import (
    build_character_derivative_prompt,
    build_character_prompt,
    build_product_prompt,
    build_prop_prompt,
    build_scene_prompt,
    render_storyboard_image_prompt,
)
from lib.prompts.reference_image_numbering import PREVIOUS_STORYBOARD_ROLE, require_reference_image_limit
from lib.references.reference_admission import SHEET_MISSING_CODE, UNREGISTERED_REFERENCE_CODE
from lib.references.reference_catalog import ReferenceCatalog, build_reference_catalog
from lib.script.storyboard_sequence import find_storyboard_item, get_storyboard_items

#: An original image is declared but the file cannot be read. Separate from ``reference_asset_missing``: the fix is
#: to re-upload the original image or clear the original image field, not to generate the asset sheet.
ORIGINAL_MISSING_CODE = "asset_original_missing"

#: The shot's image prompt is pending generation: semantics not ready; reuses the same code as the generation entry.
PROMPT_PENDING_CODE = "script_prompt_pending"

ASSET_DESCRIPTION_REQUIRED_CODE = "asset_description_required"

#: The derivative has no appearance change description yet: the derivative asset sheet's semantics are not ready; reuses the same code as the derivative generation entry.
DERIVATIVE_DESCRIPTION_REQUIRED_CODE = "derivative_description_required"

#: The derivative's base asset sheet is unusable (not declared, file absent, or not registered in the manifest); reuses the same code as the derivative generation entry.
DERIVATIVE_OWNER_SHEET_MISSING_CODE = "derivative_owner_sheet_missing"

ASSET_SHEET_CANVAS_RATIO = "16:9"


@dataclass(frozen=True, slots=True)
class ObservedFile:
    """A project file that is present.

    ``artifact_path`` is the canonical project-relative path (used for registration and claims); ``path`` is the
    absolute path for reading the current bytes; the two may point to different locations while a rename is pending
    commit. ``content_digest`` is provided by observers that need stability evidence; other observers leave it empty and
    it is computed when the basis is built.
    """

    artifact_path: str
    path: Path
    content_digest: str | None = None


class InputObservation(Protocol):
    """The single seam through which generation inputs read the project's current state."""

    def observe(self, artifact_path: str) -> ObservedFile | None:
        """Return the observation when the file is present and its path is safe, otherwise ``None``."""
        ...

    def registered(self, key: ArtifactKey) -> ArtifactManifestEntry | None:
        """The registered entry for this key in the artifact manifest; ``None`` when not registered."""
        ...


class ManifestInputObservation:
    """Observation used by the executor and preview: reads registered entries via the artifact manifest adapter and observes file presence, without computing content digests.

    One instance serves one assembly.
    """

    def __init__(self, project_dir: Path, manifest: ArtifactManifestAdapter) -> None:
        self._project_dir = project_dir
        self._manifest = manifest
        self._entries: Mapping[ArtifactKey, ArtifactManifestEntry] | None = None

    def observe(self, artifact_path: str) -> ObservedFile | None:
        observation = self._manifest.inspect_artifact(artifact_path)
        if observation.blocker is not None or not observation.present:
            return None
        return ObservedFile(
            artifact_path=observation.artifact_path,
            path=self._project_dir.joinpath(*Path(observation.artifact_path).parts),
        )

    def registered(self, key: ArtifactKey) -> ArtifactManifestEntry | None:
        # One assembly reads one manifest snapshot, so availability conclusions for every reference come from the same moment.
        if self._entries is None:
            self._entries = self._manifest.snapshot_entries()
        return self._entries.get(key)


def project_input_observation(project_dir: Path) -> ManifestInputObservation:
    """Observation based on the artifact manifest in the project directory."""

    resolved = Path(project_dir).resolve(strict=True)
    return ManifestInputObservation(resolved, ProjectArtifactManifestAdapter(resolved))


@dataclass(frozen=True, slots=True)
class InputRefused:
    """All gaps of this target: semantic gaps first, reference gaps in assembly order, deduplicated per item."""

    reasons: tuple[InputGap, ...]

    def __post_init__(self) -> None:
        if not self.reasons:
            raise ValueError("a refused generation input must carry at least one gap")

    @property
    def codes(self) -> tuple[str, ...]:
        """Gap codes deduplicated by first occurrence."""

        return tuple(dict.fromkeys(gap.code for gap in self.reasons))


@dataclass(frozen=True, slots=True)
class AssembledReference:
    """One reference image in the assembly order.

    ``visual`` carries the logical identity and the current read path; ``artifact_path`` is the canonical relative
    path; ``claim`` is the candidate input claim produced when it is judged usable; original images are not registered
    artifacts and have no claim.
    """

    visual: VisualReference
    artifact_path: str
    claim: ArtifactInputClaim | None = None


@dataclass(frozen=True, slots=True)
class StoryboardImageSemantics:
    """Semantic inputs of a storyboard image."""

    resource_id: str
    image_prompt: object
    style: str
    style_description: str
    #: Projects with schema < 19 keep the basis rule that records asset names (``project_basis_records_asset_names``).
    asset_names: bool = False


@dataclass(frozen=True, slots=True)
class AssetSheetSemantics:
    """Semantic inputs of an asset sheet: the description is taken only from the entry stored in the project. ``name`` is in the comparison coordinate system."""

    asset_type: str
    name: str
    description: str
    style: str
    style_description: str


@dataclass(frozen=True, slots=True)
class DerivativeSheetSemantics:
    """Semantic inputs of a derivative asset sheet: only the appearance change description relative to the base look; style is carried by the base asset sheet."""

    owner: str
    derivative: str
    description: str


type GenerationSemantics = StoryboardImageSemantics | AssetSheetSemantics | DerivativeSheetSemantics


@dataclass(frozen=True, slots=True)
class RenderedInput:
    """按完整参考图集渲染的提示词。``warnings`` 与任务结果的 ``{key, params}`` 同形。"""

    prompt: str
    warnings: tuple[dict[str, Any], ...] = ()


#: After freezing, rebind candidate claims by content digest: the inputs are the candidate claims and "canonical relative path → frozen byte digest".
ClaimBinder = Callable[[Sequence[ArtifactInputClaim], Mapping[str, str]], Sequence[ArtifactInputClaim]]


class FrozenGenerationInput:
    """Frozen generation input: reference images actually sent, the rendered prompt, the registered basis and the bound claims.

    Used as a context manager; on exit it cleans up the task-private reference image snapshot.
    """

    __slots__ = ("basis", "claims", "prompt", "references", "warnings")

    def __init__(
        self,
        *,
        prompt: str,
        references: FrozenImageReferences,
        basis: ArtifactBasis,
        claims: tuple[ArtifactInputClaim, ...],
        warnings: tuple[dict[str, Any], ...],
    ) -> None:
        self.prompt = prompt
        #: The first N reference images sent to the provider with the request (view trimmed to the provider limit).
        self.references = references
        self.basis = basis
        self.claims = claims
        self.warnings = warnings

    def __enter__(self) -> FrozenGenerationInput:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.references.cleanup()


def _refusal(gaps: tuple[InputGap, ...]) -> InputRefused | None:
    return InputRefused(reasons=gaps) if gaps else None


@dataclass(frozen=True)
class ImageGenerationInput[S: GenerationSemantics]:
    """Generation input: semantics, canvas aspect ratio, the complete reference image set in assembly order, and all gaps.

    With gaps, missing semantic values stay empty and the reference set lacks the missing images; it can only project
    the expected basis, not render or freeze.
    """

    semantics: S
    canvas_ratio: str
    references: tuple[AssembledReference, ...]
    gaps: tuple[InputGap, ...] = ()

    @property
    def refusal(self) -> InputRefused | None:
        """All gaps that refuse generation; ``None`` when the input is valid."""

        return _refusal(self.gaps)

    def expected_basis(self) -> ArtifactBasis:
        """Expected basis projected from the project's current state, for the target-state planner's currency checks; missing items are recorded as absences."""

        return _visual_basis(
            self.semantics,
            self.canvas_ratio,
            [reference.visual for reference in self.references],
            absent=self.gaps,
        )

    def render(self, *, max_reference_images: int | None, model: str) -> RenderedInput:
        """校验上限后按装配序渲染预览，编号与 :meth:`freeze` 一致。"""

        self._require_complete()
        visuals = [reference.visual for reference in self.references]
        require_reference_image_limit(visuals, max_reference_images, model=model)
        return RenderedInput(prompt=_render_prompt(self.semantics, visuals))

    def freeze(
        self, *, max_reference_images: int | None, model: str, bind_claims: ClaimBinder
    ) -> FrozenGenerationInput:
        """校验上限，冻结完整参考图集，再绑定 claim、渲染提示词并构造登记依据。"""

        self._require_complete()
        return _freeze(
            self.semantics,
            self.canvas_ratio,
            self.references,
            max_reference_images=max_reference_images,
            model=model,
            bind_claims=bind_claims,
        )

    def _require_complete(self) -> None:
        if self.gaps:
            raise ValueError("generation input has gaps; it can only project an expected basis")


class StoryboardImageInput(ImageGenerationInput[StoryboardImageSemantics]):
    """Valid generation input for one regular storyboard image."""


class AssetSheetInput(ImageGenerationInput[AssetSheetSemantics]):
    """Valid generation input for one asset sheet (character, scene, prop, product)."""


class DerivativeSheetInput(ImageGenerationInput[DerivativeSheetSemantics]):
    """Valid generation input for one derivative asset sheet: the only reference image is the base asset sheet."""


def storyboard_image_input(
    project: Mapping[str, Any],
    script: dict[str, Any],
    *,
    episode: int,
    resource_id: str,
    observation: InputObservation,
    item_index: int | None = None,
    catalog: ReferenceCatalog | None = None,
) -> StoryboardImageInput:
    """Gather the generation input for one storyboard image from the project's current state.

    Assembly order: products (each asset sheet first, then original images; products without an asset sheet use only
    original images) → character, scene, prop asset sheets (in field order) → previous storyboard image (when the index
    is greater than 0 and it is not a ``segment_break``); the whole list is deduplicated by path, keeping the first
    occurrence.

    Gaps: reference not registered; character, scene or prop without an asset sheet or with an unusable one; product
    declares an asset sheet that is unusable; original image declared but unreadable; prompt pending generation.
    Omitted: unusable previous storyboard image. A product with neither asset sheet nor original image uses text only
    and is not a gap.

    Raises ``ValueError`` when the entry does not exist or its field structure is broken.
    """

    items, id_field, char_field, scene_field, prop_field = get_storyboard_items(script)
    resolved = (
        find_storyboard_item(items, id_field, resource_id) if item_index is None else (items[item_index], item_index)
    )
    if resolved is None:
        raise ValueError(f"scene/segment not found: {resource_id}")
    item, index = resolved

    style = project.get("style", "")
    style_description = project.get("style_description", "")
    if not isinstance(style, str) or not isinstance(style_description, str):
        raise ValueError("storyboard style and style description must be strings")
    canvas_ratio = resolve_video_aspect_ratio(project, "storyboards")

    if catalog is None:
        catalog = build_reference_catalog(project)
    assembly = _Assembly(observation)
    image_prompt = item.get("image_prompt")
    if image_prompt is None:
        assembly.gap(InputGap(PROMPT_PENDING_CODE, name=resource_id))

    for name in _reference_names(item, "products_in_shot"):
        assembly.add_product(catalog, name)
    for asset_type, field in (("character", char_field), ("scene", scene_field), ("prop", prop_field)):
        for name in _reference_names(item, field):
            assembly.add_sheet(catalog, asset_type, name)

    if index > 0 and not item.get("segment_break"):
        assembly.add_previous_storyboard(items[index - 1], id_field=id_field, episode=episode)

    return StoryboardImageInput(
        semantics=StoryboardImageSemantics(
            resource_id=resource_id,
            image_prompt=image_prompt,
            style=style,
            style_description=style_description,
            asset_names=project_basis_records_asset_names(project),
        ),
        canvas_ratio=canvas_ratio,
        references=tuple(assembly.references),
        gaps=tuple(assembly.gaps),
    )


@dataclass(frozen=True, slots=True)
class GridReferences:
    """Reference image set and gaps of one grid. The grid's composite basis is built by the grid executor from the frozen reference images."""

    references: tuple[AssembledReference, ...]
    gaps: tuple[InputGap, ...] = ()

    @property
    def refusal(self) -> InputRefused | None:
        """All gaps that refuse generation; ``None`` when the reference set is valid."""

        return _refusal(self.gaps)


def grid_references(
    project: Mapping[str, Any],
    script: dict[str, Any],
    *,
    member_ids: Sequence[str],
    observation: InputObservation,
) -> GridReferences:
    """Gather the reference image set for one grid from the project's current state.

    Assembly order: in ``member_ids`` order, take each member shot's character, scene and prop asset sheets (in field
    order), union them and deduplicate by path, keeping the first occurrence; no products and no previous storyboard image.

    Gaps: reference not registered; character, scene or prop without an asset sheet or with an unusable one.

    Raises ``ValueError`` when a member does not exist or its field structure is broken.
    """

    items, id_field, char_field, scene_field, prop_field = get_storyboard_items(script)
    catalog = build_reference_catalog(project)
    assembly = _Assembly(observation)
    for member_id in member_ids:
        resolved = find_storyboard_item(items, id_field, member_id)
        if resolved is None:
            raise ValueError(f"scene/segment not found: {member_id}")
        item, _index = resolved
        for asset_type, field in (("character", char_field), ("scene", scene_field), ("prop", prop_field)):
            for name in _reference_names(item, field):
                assembly.add_sheet(catalog, asset_type, name)

    return GridReferences(references=tuple(assembly.references), gaps=tuple(assembly.gaps))


def asset_sheet_input(
    project: Mapping[str, Any],
    *,
    asset_type: str,
    name: str,
    observation: InputObservation,
) -> AssetSheetInput:
    """Gather the generation input for one asset sheet from the project's current state.

    The description is taken only from the entry stored in the project. Reference images are the original images
    uploaded by the author: characters 0 to 1, props 0 to 1 (reference_image), products all, scenes none; original
    images are not registered artifacts and have no claim.

    Gaps: empty description; original image declared but unreadable.

    Raises ``ValueError`` when the asset does not exist or its field structure is broken.
    """

    spec = ASSET_SPECS[asset_type]
    asset_name, asset = _asset_entry(project.get(spec.bucket_key), name, label=asset_type)
    style = project.get("style", "")
    style_description = project.get("style_description", "")
    if not isinstance(style, str) or not isinstance(style_description, str):
        raise ValueError("asset sheet style and style description must be strings")

    assembly = _Assembly(observation)
    description = _stored_description(asset)
    if not description:
        assembly.gap(InputGap(ASSET_DESCRIPTION_REQUIRED_CODE, asset_type, asset_name))
    for original in _asset_originals(asset, spec):
        assembly.add_original(asset_type, asset_name, original)

    return AssetSheetInput(
        semantics=AssetSheetSemantics(
            asset_type=asset_type,
            name=asset_name,
            description=description,
            style=style,
            style_description=style_description,
        ),
        canvas_ratio=ASSET_SHEET_CANVAS_RATIO,
        references=tuple(assembly.references),
        gaps=tuple(assembly.gaps),
    )


def derivative_sheet_input(
    project: Mapping[str, Any],
    *,
    owner: str,
    derivative: str,
    observation: InputObservation,
) -> DerivativeSheetInput:
    """Gather the generation input for one derivative asset sheet from the project's current state.

    The base asset sheet is the only reference image (see ``docs/adr/0072``); its usability is judged the same way as
    asset sheets referenced by storyboard images.

    Gaps: derivative lacks an appearance change description; base asset sheet not declared or unusable.

    Raises ``ValueError`` when the base look or derivative does not exist or the field structure is broken.
    """

    spec = ASSET_SPECS[DERIVATIVE_ASSET_TYPE]
    owner_name, owner_asset = _asset_entry(project.get(spec.bucket_key), owner, label=DERIVATIVE_ASSET_TYPE)
    derivative_name, derivative_asset = _asset_entry(
        owner_asset.get(DERIVATIVES_FIELD), derivative, label=f"derivative of {owner_name}"
    )

    assembly = _Assembly(observation)
    description = _stored_description(derivative_asset)
    if not description:
        assembly.gap(InputGap(DERIVATIVE_DESCRIPTION_REQUIRED_CODE, DERIVATIVE_ASSET_TYPE, derivative_name))
    assembly.add_owner_sheet(spec, owner_name, owner_asset)

    return DerivativeSheetInput(
        semantics=DerivativeSheetSemantics(owner=owner_name, derivative=derivative_name, description=description),
        canvas_ratio=ASSET_SHEET_CANVAS_RATIO,
        references=tuple(assembly.references),
        gaps=tuple(assembly.gaps),
    )


def _asset_entry(bucket: object, name: str, *, label: str) -> tuple[str, Mapping[str, Any]]:
    """Look up an entry in the asset table by asset identity (stripped of surrounding whitespace, NFC), returning the identity name and the entry.

    Same coordinates as the identity the target-state planner registers asset sheets under: existing keys with
    surrounding whitespace are also addressed by the stripped name. Among several keys of the same identity, the one
    written later wins. Raises ``ValueError`` when it does not exist or the entry is not an object.
    """

    identity = asset_name_comparison_key(name)
    found: object = None
    if isinstance(bucket, Mapping):
        for key, entry in bucket.items():
            if isinstance(key, str) and asset_name_comparison_key(key) == identity:
                found = entry
    if not identity or not isinstance(found, Mapping):
        raise ValueError(f"{label} not found: {name}")
    return identity, found


def _stored_description(asset: Mapping[str, Any]) -> str:
    """Description stored in the entry, stripped of surrounding whitespace; empty string when not filled in, ``ValueError`` when the type is wrong."""

    description = asset.get("description")
    if description is None:
        return ""
    if not isinstance(description, str):
        raise ValueError("asset description must be a string")
    return description.strip()


def _asset_originals(asset: Mapping[str, Any], spec: AssetSpec) -> list[str]:
    """Original image paths registered on the asset, in field declaration order; list fields are read as lists per the schema, others as single values."""

    paths: list[str] = []
    for field in spec.original_image_fields:
        if field in spec.extra_list_fields:
            paths.extend(_declared_originals(asset, field))
        elif (path := _declared_path(asset, field)) is not None:
            paths.append(path)
    return paths


def _reference_names(item: Mapping[str, Any], field: str | None) -> list[str]:
    if field is None:
        return []
    values = item.get(field)
    if values is None:
        return []
    if not isinstance(values, list | tuple) or any(not isinstance(value, str) for value in values):
        raise ValueError(f"storyboard reference field {field} must be a list of names")
    return [value for value in values if value]


class _Assembly:
    """Accumulator for one assembly: reference images deduplicated by path, gaps by content, both order-preserving."""

    def __init__(self, observation: InputObservation) -> None:
        self._observation = observation
        self.references: list[AssembledReference] = []
        self.gaps: list[InputGap] = []
        self._seen_paths: set[str] = set()

    def gap(self, gap: InputGap) -> None:
        if gap not in self.gaps:
            self.gaps.append(gap)

    def _append(self, reference: AssembledReference) -> None:
        if reference.artifact_path in self._seen_paths:
            return
        self._seen_paths.add(reference.artifact_path)
        self.references.append(reference)

    def _available(self, key: ArtifactKey, declared_path: str) -> tuple[ObservedFile, ArtifactInputClaim] | None:
        """The single definition of "usable": registered at this path in the manifest and the file present; when true, also produces a candidate claim."""

        entry = self._observation.registered(key)
        if entry is None:
            return None
        observed = self._observation.observe(declared_path)
        if observed is None or observed.artifact_path != entry.artifact_path:
            return None
        return observed, ArtifactInputClaim(key=key, artifact_path=observed.artifact_path)

    def add_sheet(self, catalog: ReferenceCatalog, asset_type: str, name: str) -> None:
        entry = catalog.lookup(asset_type, name)
        if entry is None:
            self.gap(InputGap(UNREGISTERED_REFERENCE_CODE, asset_type, name))
            return
        name = entry.name
        sheet = _declared_path(entry.asset, entry.spec.sheet_field)
        available = (
            self._available(ArtifactKey.asset_sheet(asset_type, entry.name), sheet) if sheet is not None else None
        )
        if available is None:
            self.gap(InputGap(SHEET_MISSING_CODE, asset_type, name))
            return
        observed, claim = available
        self._append(
            AssembledReference(
                visual=_visual(observed, role="asset_sheet", logical_type=asset_type, logical_id=name, kind="sheet"),
                artifact_path=observed.artifact_path,
                claim=claim,
            )
        )

    def add_product(self, catalog: ReferenceCatalog, name: str) -> None:
        entry = catalog.lookup("product", name)
        if entry is None:
            self.gap(InputGap(UNREGISTERED_REFERENCE_CODE, "product", name))
            return
        name = entry.name
        sheet = _declared_path(entry.asset, entry.spec.sheet_field)
        if sheet is not None:
            available = self._available(ArtifactKey.asset_sheet("product", entry.name), sheet)
            if available is None:
                self.gap(InputGap(SHEET_MISSING_CODE, "product", name))
            else:
                observed, claim = available
                self._append(
                    AssembledReference(
                        visual=_visual(
                            observed, role="asset_sheet", logical_type="product", logical_id=name, kind="sheet"
                        ),
                        artifact_path=observed.artifact_path,
                        claim=claim,
                    )
                )
        for original in _declared_originals(entry.asset, "reference_images"):
            self.add_original("product", name, original)

    def add_original(self, asset_type: str, name: str, original: str) -> None:
        """One original image of an asset sheet: declared but unreadable is a gap."""

        observed = self._observation.observe(original)
        if observed is None:
            self.gap(InputGap(ORIGINAL_MISSING_CODE, asset_type, name))
            return
        self._append(
            AssembledReference(
                visual=_visual(observed, role="source", logical_type=asset_type, logical_id=name, kind="original"),
                artifact_path=observed.artifact_path,
            )
        )

    def add_owner_sheet(self, spec: AssetSpec, owner: str, asset: Mapping[str, Any]) -> None:
        """Source of a derivative asset sheet: base asset sheet not declared or unusable is a gap."""

        sheet = _declared_path(asset, spec.sheet_field)
        available = self._available(ArtifactKey.asset_sheet(spec.asset_type, owner), sheet) if sheet else None
        if available is None:
            self.gap(InputGap(DERIVATIVE_OWNER_SHEET_MISSING_CODE, spec.asset_type, owner))
            return
        observed, claim = available
        self._append(
            AssembledReference(
                visual=_visual(
                    observed,
                    role=DERIVATIVE_SOURCE_ROLE,
                    logical_type=spec.asset_type,
                    logical_id=owner,
                    kind=DERIVATIVE_SOURCE_KIND,
                ),
                artifact_path=observed.artifact_path,
                claim=claim,
            )
        )

    def add_previous_storyboard(self, previous_item: object, *, id_field: str, episode: int) -> None:
        """The previous storyboard image is an optional input derived by the system: when unusable it is just omitted, no gap."""

        if not isinstance(previous_item, Mapping):
            return
        previous_id = str(previous_item.get(id_field) or "").strip()
        assets = previous_item.get("generated_assets")
        if not previous_id or not isinstance(assets, Mapping):
            return
        declared = _declared_path(assets, "storyboard_image")
        if declared is None:
            return
        available = self._available(ArtifactKey.episode_storyboard(episode, previous_id), declared)
        if available is None:
            return
        observed, claim = available
        self._append(
            AssembledReference(
                visual=_visual(
                    observed, role=PREVIOUS_STORYBOARD_ROLE, logical_type="storyboard", logical_id=previous_id
                ),
                artifact_path=observed.artifact_path,
                claim=claim,
            )
        )


def _declared_path(container: object, field: str) -> str | None:
    """Path declared in the entry; ``None`` when not declared (missing field, ``None``, empty string), ``ValueError`` when the type is wrong."""

    if not isinstance(container, Mapping):
        return None
    value = container.get(field)
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a project-relative path")
    return value


def _declared_originals(container: object, field: str) -> list[str]:
    if not isinstance(container, Mapping):
        return []
    values = container.get(field)
    if values is None:
        return []
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError(f"{field} must be a list of project-relative paths")
    return [value for value in values if value]


def _visual(
    observed: ObservedFile,
    *,
    role: str,
    logical_type: str,
    logical_id: str,
    kind: str | None = None,
) -> VisualReference:
    return VisualReference(
        path=observed.path,
        role=role,
        logical_type=logical_type,
        logical_id=logical_id,
        kind=kind,
        content_digest=observed.content_digest,
    )


def _visual_basis(
    semantics: GenerationSemantics,
    canvas_ratio: str,
    references: Sequence[VisualReference],
    *,
    absent: Sequence[InputGap] = (),
) -> ArtifactBasis:
    """Constructor shared by the expected basis and the registered basis, dispatching by semantic type to the matching visual basis constructor.

    ``absent`` comes only from the expected basis: the registered basis comes from freezing, and freezing only accepts
    generation inputs without gaps.
    """

    match semantics:
        case StoryboardImageSemantics():
            return build_storyboard_image_visual_basis(
                resource_id=semantics.resource_id,
                image_prompt=semantics.image_prompt,
                style=semantics.style,
                style_description=semantics.style_description,
                aspect_ratio=canvas_ratio,
                references=references,
                absent=absent,
                asset_names=semantics.asset_names,
            )
        case AssetSheetSemantics():
            return build_asset_sheet_visual_basis(
                asset_type=semantics.asset_type,
                asset_id=semantics.name,
                description=semantics.description,
                style=semantics.style,
                style_description=semantics.style_description,
                aspect_ratio=canvas_ratio,
                references=references,
                absent=absent,
            )
        case DerivativeSheetSemantics():
            [*sources] = references
            if len(sources) > 1:
                raise ValueError("a derivative sheet has at most one source image")
            return build_derivative_sheet_basis(
                owner_name=semantics.owner,
                derivative_name=semantics.derivative,
                description=semantics.description,
                aspect_ratio=canvas_ratio,
                source=sources[0] if sources else None,
                absent=absent,
            )


_ASSET_SHEET_PROMPT_BUILDERS: dict[str, Callable[[str, str, str, str], str]] = {
    "character": build_character_prompt,
    "scene": build_scene_prompt,
    "prop": build_prop_prompt,
    "product": build_product_prompt,
}


def _render_prompt(semantics: GenerationSemantics, sent: Sequence[VisualReference]) -> str:
    match semantics:
        case StoryboardImageSemantics():
            return render_storyboard_image_prompt(
                semantics.image_prompt,
                style=semantics.style,
                style_description=semantics.style_description,
                references=sent,
            )
        case AssetSheetSemantics():
            builder = _ASSET_SHEET_PROMPT_BUILDERS[semantics.asset_type]
            return builder(semantics.name, semantics.description, semantics.style, semantics.style_description)
        case DerivativeSheetSemantics():
            return build_character_derivative_prompt(semantics.description)


def _freeze(
    semantics: GenerationSemantics,
    canvas_ratio: str,
    references: Sequence[AssembledReference],
    *,
    max_reference_images: int | None,
    model: str,
    bind_claims: ClaimBinder,
) -> FrozenGenerationInput:
    visuals = [reference.visual for reference in references]
    require_reference_image_limit(visuals, max_reference_images, model=model)
    frozen = freeze_image_references(
        [{"image": reference.visual.path} for reference in references] or None,
        visuals,
        model=model,
    )
    try:
        content_digests: dict[str, str] = {}
        for reference, frozen_visual in zip(references, frozen.visual_references, strict=True):
            if frozen_visual.content_digest is None:
                raise ValueError("frozen visual reference has no content digest")
            content_digests[reference.artifact_path] = frozen_visual.content_digest
        claims = tuple(
            bind_claims([reference.claim for reference in references if reference.claim is not None], content_digests)
        )
        basis = _visual_basis(semantics, canvas_ratio, frozen.visual_references)
        prompt = _render_prompt(semantics, frozen.visual_references)
    except BaseException:
        frozen.cleanup()
        raise
    return FrozenGenerationInput(
        prompt=prompt,
        references=frozen,
        basis=basis,
        claims=claims,
        warnings=(),
    )


__all__ = [
    "ASSET_DESCRIPTION_REQUIRED_CODE",
    "ASSET_SHEET_CANVAS_RATIO",
    "DERIVATIVE_DESCRIPTION_REQUIRED_CODE",
    "DERIVATIVE_OWNER_SHEET_MISSING_CODE",
    "ORIGINAL_MISSING_CODE",
    "PROMPT_PENDING_CODE",
    "AssembledReference",
    "AssetSheetInput",
    "AssetSheetSemantics",
    "ClaimBinder",
    "DerivativeSheetInput",
    "DerivativeSheetSemantics",
    "FrozenGenerationInput",
    "GenerationSemantics",
    "GridReferences",
    "ImageGenerationInput",
    "InputGap",
    "InputObservation",
    "InputRefused",
    "ManifestInputObservation",
    "ObservedFile",
    "RenderedInput",
    "StoryboardImageInput",
    "StoryboardImageSemantics",
    "asset_sheet_input",
    "derivative_sheet_input",
    "grid_references",
    "project_input_observation",
    "storyboard_image_input",
]
