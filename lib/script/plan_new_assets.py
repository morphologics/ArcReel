"""New assets of this episode in the script plan: parsing of handling decisions, an overlay view for plan validation, and
reference rewriting and registration at confirmation.

References in plan entries always use the new item's ``name`` (its label), and are rewritten uniformly by handling decision at
confirmation (see ``docs/adr/0092``):

- A new item whose label equals (after normalization) an already registered asset of the same type is always folded into that
  asset regardless of the decision, without changing its description.
- ``register``: register as a new asset and rewrite references to the registered name; if the registered name equals an
  already registered asset of the same type, it is folded into that asset; new items of this episode with the same type and
  name are merged into one.
- ``merge``: fold into ``target`` (an already registered asset of the same type, or the final destination of another new item of
  this episode), recording the label as an alias. When ``target`` names another new item, either its label or its registered
  name works; the same goes for the base of a derivative.
- ``derivative``: register as a derivative of the ``target`` character; visual references become ``base/derivative``, dialogue
  speakers (drama ``utterances`` and the ``dialogue`` of ad shot video prompts) become the base.
- ``skip``: not registered. Removed from reference arrays; drama dialogue speakers keep the original name; in reference-to-video
  bodies, ``@[name]`` in visual positions falls back to plain text, while speaker positions stay as they are.

Planning never changes the description of a registered asset: registration only adds entries, derivatives and aliases. The
program merges by name only; aliases do not take part in matching.

After rewriting, names left in reference arrays and in visual positions of reference-to-video bodies must be registered assets,
new assets registered in this episode, or their derivatives (:func:`unregistered_references`); speakers are exempt and may name
unregistered extras.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import ValidationError

from lib.project.asset_derivatives import derivative_table, ensure_derivative_table, find_derivative_name
from lib.project.asset_types import (
    ASSET_SPECS,
    asset_name_comparison_key,
    asset_name_namespace_key,
    build_asset_entry,
    ensure_project_asset_name_available,
    record_asset_aliases,
    resolve_asset_key,
    validate_asset_name,
)
from lib.references.reference_catalog import build_reference_catalog, derivative_reference
from lib.script.draft_violation import DraftViolation
from lib.script.reference_video.text_parser import extract_mentions, remap_mentions
from lib.script.script_models import NEW_ASSETS_FIELD, NewAssetType, PlanNewAsset

_TYPES: tuple[NewAssetType, ...] = ("character", "scene", "prop")


@dataclass(frozen=True)
class NewAssetProblem:
    """Why a new asset cannot be landed per its handling decision; ``index`` is its index in ``new_assets``."""

    code: str
    message: str
    index: int
    params: dict[str, object] = field(default_factory=dict)


class NewAssetsError(ValueError):
    """The handling decisions of new assets cannot be resolved: confirmation is rejected as a whole; neither the project nor the final script changes."""

    def __init__(self, problems: Sequence[NewAssetProblem]):
        super().__init__("; ".join(problem.message for problem in problems))
        self.problems = list(problems)


@dataclass(frozen=True)
class UnregisteredReference:
    """A name referenced by a plan entry that is neither registered nor a new asset registered in this episode."""

    item_id: str
    names: tuple[str, ...]


class UnregisteredReferencesError(ValueError):
    """After rewriting, some references still don't land on an asset: confirmation is rejected as a whole; neither the project nor the final script changes."""

    def __init__(self, references: Sequence[UnregisteredReference]):
        self.references = list(references)
        super().__init__("; ".join(f"{ref.item_id}: {', '.join(ref.names)}" for ref in self.references))


@dataclass(frozen=True)
class _Outcome:
    kind: Literal["asset", "derivative", "skip"]
    #: ``asset`` is the asset name, ``derivative`` the base character name, ``skip`` the label itself.
    name: str
    derivative: str = ""

    @property
    def visual(self) -> str | None:
        if self.kind == "asset":
            return self.name
        if self.kind == "derivative":
            return derivative_reference(self.name, self.derivative)
        return None

    @property
    def speaker(self) -> str | None:
        return None if self.kind == "skip" else self.name


@dataclass
class _Registration:
    description: str
    aliases: list[str] = field(default_factory=list)


@dataclass
class NewAssetResolution:
    """Result of resolving the handling decisions: how references change, which entries are added to the project, derivatives and aliases."""

    outcomes: dict[tuple[str, str], _Outcome]
    registrations: dict[str, dict[str, _Registration]]
    derivatives: list[tuple[str, str, str]]
    aliases: list[tuple[str, str, str]]
    #: New items sharing a name with an already registered asset of the same type, folded automatically at confirmation: ``(type, label, asset name)``.
    auto_merged: list[tuple[str, str, str]]

    def rewrite_entries(self, entries: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Return a copy of the plan entries with references rewritten."""
        by_name = {key: outcome for (_type, key), outcome in self.outcomes.items()}
        return [self._rewrite_entry(dict(copy.deepcopy(entry)), by_name) for entry in entries]

    def _rewrite_entry(self, entry: dict[str, Any], by_name: Mapping[str, _Outcome]) -> dict[str, Any]:
        for asset_type in _TYPES:
            for list_field in ASSET_SPECS[asset_type].reference_list_fields:
                values = entry.get(list_field)
                if isinstance(values, list):
                    entry[list_field] = self._rewrite_names(asset_type, values)
        video_prompt = entry.get("video_prompt")
        for speeches in (
            entry.get("utterances"),
            video_prompt.get("dialogue") if isinstance(video_prompt, dict) else None,
        ):
            if not isinstance(speeches, list):
                continue
            for speech in speeches:
                if isinstance(speech, dict) and isinstance(speech.get("speaker"), str):
                    outcome = self.outcomes.get(("character", asset_name_comparison_key(speech["speaker"])))
                    if outcome is not None and outcome.speaker is not None:
                        speech["speaker"] = outcome.speaker
        text = entry.get("text")
        if isinstance(text, str):
            entry["text"] = remap_mentions(text, lambda name, speaker: _remap_mention(by_name.get(name), speaker))
        return entry

    def _rewrite_names(self, asset_type: str, values: list[Any]) -> list[Any]:
        result: list[Any] = []
        seen: set[str] = set()
        for value in values:
            if isinstance(value, str):
                outcome = self.outcomes.get((asset_type, asset_name_comparison_key(value)))
                if outcome is not None:
                    value = outcome.visual
                    if value is None:
                        continue
                key = asset_name_comparison_key(value)
                if key in seen:
                    continue
                seen.add(key)
            result.append(value)
        return result

    def registered(self) -> list[dict[str, str]]:
        """Assets and derivatives newly registered this time (``{"type", "name"}``, derivative names as ``base/derivative``), by type and registration order."""
        assets = [
            {"type": asset_type, "name": name}
            for asset_type, registrations in self.registrations.items()
            for name in registrations
        ]
        assets.extend(
            {"type": "character", "name": derivative_reference(base, derivative)}
            for base, derivative, _description in self.derivatives
        )
        return assets

    def apply_to_project(self, project: dict[str, Any]) -> None:
        """Write new assets, derivatives and aliases into the project payload; descriptions of registered assets are left alone."""
        for asset_type, registrations in self.registrations.items():
            spec = ASSET_SPECS[asset_type]
            bucket = project.setdefault(spec.bucket_key, {})
            for name, registration in registrations.items():
                existing = resolve_asset_key(bucket, name)
                if existing is None:
                    ensure_project_asset_name_available(project, name, requested_asset_type=asset_type)
                    bucket[name] = build_asset_entry(asset_type, registration.description)
                    existing = name
                entry = bucket[existing]
                if isinstance(entry, dict):
                    record_asset_aliases(entry, registration.aliases, asset_name=existing)
        for asset_type, name, alias in self.aliases:
            bucket = project.get(ASSET_SPECS[asset_type].bucket_key)
            key = resolve_asset_key(bucket, name) if isinstance(bucket, dict) else None
            entry = bucket.get(key) if isinstance(bucket, dict) and key is not None else None
            if isinstance(entry, dict):
                record_asset_aliases(entry, (alias,), asset_name=key or name)
        characters = project.get(ASSET_SPECS["character"].bucket_key)
        for base, derivative, description in self.derivatives:
            key = resolve_asset_key(characters, base) if isinstance(characters, dict) else None
            entry = characters.get(key) if isinstance(characters, dict) and key is not None else None
            if not isinstance(entry, dict):
                raise ValueError(f'base character "{base}" of derivative "{derivative}" does not exist')
            table = ensure_derivative_table(entry)
            existing = find_derivative_name(table, derivative)
            if existing is None:
                table[derivative] = {"description": description, ASSET_SPECS["character"].sheet_field: ""}
            elif asset_name_comparison_key(existing) != asset_name_comparison_key(derivative):
                raise ValueError(f'derivative name "{derivative}" clashes with the existing derivative "{existing}" of "{base}"')


def _remap_mention(outcome: _Outcome | None, speaker: bool) -> str | None:
    if outcome is None:
        return None
    if outcome.kind == "skip":
        return None if speaker else outcome.name
    return f"@[{outcome.visual}]"


def _parse_items(raw_items: object) -> tuple[list[PlanNewAsset | None], list[NewAssetProblem]]:
    if raw_items is None:
        return [], []
    if not isinstance(raw_items, list):
        return [], [NewAssetProblem("new_asset_invalid", "new_assets must be an array", -1, {"label": "new_assets"})]
    items: list[PlanNewAsset | None] = []
    problems: list[NewAssetProblem] = []
    for index, raw in enumerate(raw_items):
        try:
            items.append(PlanNewAsset.model_validate(raw))
        except ValidationError as exc:
            items.append(None)
            problems.append(
                NewAssetProblem(
                    "new_asset_invalid",
                    f"new_assets[{index}] has an invalid structure: {exc}",
                    index,
                    {"label": f"new_assets[{index}]"},
                )
            )
    return items, problems


def _registered_names(project: Mapping[str, Any]) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """``(per-type equality key -> registered name, equality key -> type occupying it)``; the namespace spans the four asset types."""
    registered: dict[str, dict[str, str]] = {asset_type: {} for asset_type in _TYPES}
    owners: dict[str, str] = {}
    for asset_type, spec in ASSET_SPECS.items():
        bucket = project.get(spec.bucket_key)
        if not isinstance(bucket, Mapping):
            continue
        for name in bucket:
            key = asset_name_comparison_key(str(name))
            owners.setdefault(key, asset_type)
            if asset_type in registered:
                registered[asset_type].setdefault(key, str(name))
    return registered, owners


def _namespace_names(project: Mapping[str, Any]) -> dict[str, tuple[str, str]]:
    """``duplicate key -> (type, registered name)``: a newly registered name that differs from an existing asset only by case also
    counts as a clash, same basis as :func:`ensure_project_asset_name_available`.
    """
    names: dict[str, tuple[str, str]] = {}
    for asset_type, spec in ASSET_SPECS.items():
        bucket = project.get(spec.bucket_key)
        if not isinstance(bucket, Mapping):
            continue
        for name in bucket:
            names.setdefault(asset_name_namespace_key(str(name)), (asset_type, str(name)))
    return names


def _derivatives_of(project: Mapping[str, Any], base: str) -> dict[str, Any]:
    characters = project.get(ASSET_SPECS["character"].bucket_key)
    key = resolve_asset_key(characters, base) if isinstance(characters, dict) else None
    return derivative_table(characters.get(key) if isinstance(characters, dict) and key is not None else None)


class _Resolver:
    def __init__(self, project: Mapping[str, Any], raw_items: object):
        self.project = project
        parsed, self.problems = _parse_items(raw_items)
        self.registered, self.owners = _registered_names(project)
        self.namespace = _namespace_names(project)
        #: Duplicate key -> (type, registered name) already registered this time; when two new items' registered names differ only by case, the later one cannot land.
        self.claimed: dict[str, tuple[str, str]] = {}
        #: (type, label equality key) -> (index, new item); for the same type and name only the first is kept.
        self.items: dict[tuple[str, str], tuple[int, PlanNewAsset]] = {}
        item_types: dict[str, str] = {}
        for index, item in enumerate(parsed):
            if item is None:
                continue
            key = asset_name_comparison_key(item.name)
            if not self._valid_name(item.name, index, "name"):
                continue
            if (item.type, key) in self.items:
                continue
            owner = self.owners.get(key, item_types.get(key))
            if owner is not None and owner != item.type:
                self._problem(
                    "new_asset_name_taken",
                    index,
                    f"'{item.name}' is already the name of a {_label(owner)}",
                    name=item.name,
                    existing=item.name,
                    asset_type=owner,
                )
                continue
            if item.decision == "derivative" and item.type != "character":
                self._problem("new_asset_derivative_not_character", index, "only characters can register variants")
                continue
            if item.asset_name and not self._valid_name(item.asset_name, index, "asset_name"):
                continue
            item_types[key] = item.type
            self.items[(item.type, key)] = (index, item)
        #: (type, registered-name equality key) -> label equality key: ``target`` may name another new item's changed registered name.
        self.registration_keys: dict[tuple[str, str], str] = {}
        for (asset_type, key), (_index, item) in self.items.items():
            if item.decision == "register" and item.asset_name:
                self.registration_keys.setdefault((asset_type, asset_name_comparison_key(item.asset_name)), key)
        self.registrations: dict[str, dict[str, _Registration]] = {asset_type: {} for asset_type in _TYPES}
        self.aliases: list[tuple[str, str, str]] = []
        self.derivatives: list[tuple[str, str, str]] = []
        #: Base -> derivative names newly registered this time (values unused); when two new derivatives under the same base differ only by case, the later one cannot land.
        self.claimed_derivatives: dict[str, dict[str, None]] = {}
        self.auto_merged: list[tuple[str, str, str]] = []
        self.outcomes: dict[tuple[str, str], _Outcome] = {}
        self._assets: dict[tuple[str, str], str | None] = {}

    def _problem(self, code: str, index: int, message: str, **params: object) -> None:
        self.problems.append(
            NewAssetProblem(code, f"new_assets[{index}]: {message}", index, {"label": f"new_assets[{index}]", **params})
        )

    def _valid_name(self, name: str, index: int, field_name: str) -> bool:
        try:
            validate_asset_name(name)
        except ValueError as exc:
            self._problem("new_asset_name_invalid", index, f"{field_name} {exc}", field=field_name, name=name)
            return False
        return True

    def resolve(self) -> NewAssetResolution:
        for (asset_type, key), (index, item) in self.items.items():
            registered = self.registered[asset_type].get(key)
            if registered is not None:
                self._auto_merge(asset_type, item, registered)
                self.outcomes[(asset_type, key)] = _Outcome("asset", registered)
            elif item.decision == "skip":
                self.outcomes[(asset_type, key)] = _Outcome("skip", asset_name_comparison_key(item.name))
            elif item.decision == "derivative":
                self._resolve_derivative(key, index, item)
            else:
                asset = self._asset(asset_type, key, ())
                if asset is not None:
                    self.outcomes[(asset_type, key)] = _Outcome("asset", asset)
        if self.problems:
            raise NewAssetsError(self.problems)
        return NewAssetResolution(
            outcomes=self.outcomes,
            registrations={asset_type: regs for asset_type, regs in self.registrations.items() if regs},
            derivatives=self.derivatives,
            aliases=self.aliases,
            auto_merged=self.auto_merged,
        )

    def _asset(self, asset_type: str, key: str, chain: tuple[str, ...]) -> str | None:
        """Resolve a name to the asset name it finally belongs to; None when it is not an asset (derivative / skip / unknown / resolution failure)."""
        if (asset_type, key) in self._assets:
            return self._assets[(asset_type, key)]
        registered = self.registered[asset_type].get(key)
        found = self.items.get((asset_type, key))
        if found is None or registered is not None:
            return registered
        index, item = found
        if key in chain:
            self._problem(
                "new_asset_merge_cycle",
                index,
                f"merge chain forms a cycle: {' → '.join((*chain, key))}",
                chain=" → ".join((*chain, key)),
            )
            return None
        result: str | None = None
        if item.decision == "register":
            result = self._register(asset_type, key, index, item)
        elif item.decision == "merge":
            target_key = self._target_key(asset_type, item.target)
            target = self._asset(asset_type, target_key, (*chain, key)) if target_key else None
            if target is None:
                self._problem(
                    "new_asset_target_unresolved",
                    index,
                    f"merge target '{item.target}' is neither a registered {_label(asset_type)} nor a new item registered in this episode",
                    target=item.target,
                    asset_type=asset_type,
                )
            else:
                result = target
                self._record_alias(asset_type, target, item.name)
        self._assets[(asset_type, key)] = result
        return result

    def _register(self, asset_type: str, key: str, index: int, item: PlanNewAsset) -> str | None:
        final = validate_asset_name(item.asset_name or item.name)
        final_key = asset_name_comparison_key(final)
        registered = self.registered[asset_type].get(final_key)
        if registered is not None:
            self._auto_merge(asset_type, item, registered)
            return registered
        namespace_key = asset_name_namespace_key(final)
        taken = self.namespace.get(namespace_key)
        if taken is not None:
            owner, existing = taken
            self._problem(
                "new_asset_name_taken",
                index,
                f"registered name '{final}' clashes with existing {_label(owner)} '{existing}'",
                name=final,
                existing=existing,
                asset_type=owner,
            )
            return None
        claimed = self.claimed.setdefault(namespace_key, (asset_type, final))
        if claimed != (asset_type, final):
            owner, existing = claimed
            self._problem(
                "new_asset_name_taken",
                index,
                f"registered name '{final}' clashes with {_label(owner)} '{existing}' added in this episode",
                name=final,
                existing=existing,
                asset_type=owner,
            )
            return None
        registrations = self.registrations[asset_type]
        registration = registrations.get(final)
        if registration is None:
            registrations[final] = registration = _Registration(item.description)
        registration.aliases.extend((item.name, *item.aliases))
        return final

    def _auto_merge(self, asset_type: str, item: PlanNewAsset, registered: str) -> None:
        self.auto_merged.append((asset_type, item.name, registered))
        for alias in (item.name, *item.aliases):
            self.aliases.append((asset_type, registered, alias))

    def _target_key(self, asset_type: str, target: str) -> str:
        """Equality key of ``target``: a registered name or a new item's label is taken as is; otherwise the label is recovered from the new item's registered name."""
        key = asset_name_comparison_key(target)
        if not key or key in self.registered[asset_type] or (asset_type, key) in self.items:
            return key
        return self.registration_keys.get((asset_type, key), key)

    def _record_alias(self, asset_type: str, target: str, alias: str) -> None:
        registration = self.registrations[asset_type].get(target)
        if registration is not None:
            registration.aliases.append(alias)
        else:
            self.aliases.append((asset_type, target, alias))

    def _resolve_derivative(self, key: str, index: int, item: PlanNewAsset) -> None:
        target_key = self._target_key("character", item.target)
        base = self._asset("character", target_key, (key,)) if target_key else None
        if base is None:
            self._problem(
                "new_asset_base_unresolved",
                index,
                f"variant base '{item.target}' is neither a registered character nor a new character registered in this episode",
                target=item.target,
            )
            return
        derivative = validate_asset_name(item.asset_name or item.name)
        existing = find_derivative_name(_derivatives_of(self.project, base), derivative)
        owner = "existing"
        if existing is None:
            owner = "newly added"
            claimed = self.claimed_derivatives.setdefault(base, {})
            existing = find_derivative_name(claimed, derivative)
            if existing is None:
                claimed[derivative] = None
                self.derivatives.append((base, derivative, item.description))
        if existing is not None and asset_name_comparison_key(existing) != asset_name_comparison_key(derivative):
            self._problem(
                "new_asset_name_taken",
                index,
                f"variant name '{derivative}' clashes with {owner} variant '{existing}' of '{base}'",
                name=derivative,
                existing=f"{base}/{existing}",
                asset_type="character",
            )
            return
        self.outcomes[("character", key)] = _Outcome("derivative", base, existing or derivative)


def _label(asset_type: str) -> str:
    # User-facing violation text is English: the asset type key itself (character / scene / prop / product) is the label.
    return asset_type


def resolve_new_assets(project: Mapping[str, Any], raw_items: object) -> NewAssetResolution:
    """Resolve the plan's new assets against the current project; raise :class:`NewAssetsError` when some item cannot land."""
    return _Resolver(project, raw_items).resolve()


def new_asset_violations(project: Mapping[str, Any], raw_items: object) -> list[DraftViolation]:
    """Plan validation: each new asset whose handling decision cannot be resolved becomes an episode-level violation."""
    try:
        resolve_new_assets(project, raw_items)
    except NewAssetsError as exc:
        return [
            DraftViolation(
                f"{problem.message}; fix this item's decision / target, or use register / skip instead",
                code=problem.code,
                label=f"new_assets[{problem.index}]" if problem.index >= 0 else "new_assets",
                params=problem.params,
            )
            for problem in exc.problems
        ]
    return []


def unregistered_references(
    project: Mapping[str, Any], entries: Sequence[Mapping[str, Any]], *, id_field: str
) -> list[UnregisteredReference]:
    """Using ``project`` (with this episode's new assets registered), list references in each entry that don't land on an asset, names in their order within the entry.

    Checks reference arrays and ``@[name]`` in visual positions of reference-to-video bodies; dialogue speakers are not checked.
    """
    catalog = build_reference_catalog(dict(project))
    visual = set().union(*(catalog.reference_names(asset_type) for asset_type in ASSET_SPECS))
    result: list[UnregisteredReference] = []
    for index, entry in enumerate(entries):
        bad: list[str] = []
        for asset_type in _TYPES:
            known = catalog.reference_names(asset_type)
            for list_field in ASSET_SPECS[asset_type].reference_list_fields:
                values = entry.get(list_field)
                if isinstance(values, list):
                    bad.extend(
                        value
                        for value in values
                        if isinstance(value, str) and asset_name_comparison_key(value) not in known
                    )
        text = entry.get("text")
        if isinstance(text, str):
            bad.extend(name for name in extract_mentions(text) if asset_name_comparison_key(name) not in visual)
        if bad:
            item_id = entry.get(id_field)
            result.append(
                UnregisteredReference(
                    item_id=item_id if isinstance(item_id, str) and item_id else f"#{index + 1}",
                    names=tuple(dict.fromkeys(bad)),
                )
            )
    return result


def dedupe_new_assets(raw_items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Keep only the first of new items with the same type and name (after normalization)."""
    seen: set[tuple[object, str]] = set()
    result: list[dict[str, Any]] = []
    for item in raw_items:
        name = item.get("name")
        marker = (item.get("type"), asset_name_comparison_key(name) if isinstance(name, str) else "")
        if marker in seen:
            continue
        seen.add(marker)
        result.append(dict(item))
    return result


def with_new_assets(content: Mapping[str, Any], raw_items: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Put the de-duplicated new items of this episode into the plan content. With no new items the key is not written, so the content has the same shape as a plan without new items."""
    result = {key: value for key, value in content.items() if key != NEW_ASSETS_FIELD}
    items = dedupe_new_assets(raw_items)
    if items:
        result[NEW_ASSETS_FIELD] = items
    return result


def planning_project(project: Mapping[str, Any], raw_items: object) -> dict[str, Any]:
    """Project view for plan validation: this episode's new items are overlaid on the same-type asset tables by label, so referencing them counts as registered.

    Only read by validation, never written to disk. New items clashing with a name of another type are not overlaid (that is already reported by the handling decision check).
    """
    overlay = dict(project)
    items, _problems = _parse_items(raw_items)
    _registered, owners = _registered_names(project)
    for item in items:
        if item is None:
            continue
        key = asset_name_comparison_key(item.name)
        owner = owners.get(key)
        if owner is not None:
            continue
        spec = ASSET_SPECS[item.type]
        bucket = overlay.get(spec.bucket_key)
        bucket = dict(bucket) if isinstance(bucket, Mapping) else {}
        bucket[key] = {"description": item.description}
        overlay[spec.bucket_key] = bucket
        owners[key] = item.type
    return overlay
