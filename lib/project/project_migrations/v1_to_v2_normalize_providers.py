"""v1->v2 migration: normalize legacy provider names + split the legacy image_backend field."""

from __future__ import annotations

from pathlib import Path

from lib.config.registry import PROVIDER_REGISTRY
from lib.infra.json_io import atomic_write_json, load_json

# The **only** legacy alias table in the system (union of the old three mapping tables, no new aliases invented).
# Check: every target must be a canonical id that really exists in PROVIDER_REGISTRY.
_LEGACY_PROVIDER_ALIASES: dict[str, str] = {
    "gemini": "gemini-aistudio",
    "aistudio": "gemini-aistudio",
    "vertex": "gemini-vertex",
    "seedance": "ark",
}

assert all(target in PROVIDER_REGISTRY for target in _LEGACY_PROVIDER_ALIASES.values()), (
    "legacy 别名目标必须是规范 provider id"
)

_PROVIDER_FIELDS: tuple[str, ...] = (
    "video_backend",
    "image_backend",
    "image_provider_t2i",
    "image_provider_i2i",
    "text_backend_script",
    "text_backend_overview",
    "text_backend_style",
)


def _normalize_field(value: str) -> str:
    """Normalize the provider part of a single ``"provider/model"`` or bare ``"provider"`` field.

    Strip before comparing with the alias table: a legacy name with whitespace (e.g. ``" gemini / model "``) would miss
    the comparison without strip and stay unnormalized, defeating the purpose of the one-off "clean break".
    """
    if "/" in value:
        provider, model = value.split("/", 1)
        provider, model = provider.strip(), model.strip()
        canonical = _LEGACY_PROVIDER_ALIASES.get(provider, provider)
        # When model is missing (e.g. "gemini /"), return only the canonical provider, avoiding a non-canonical string with a
        # trailing slash
        return f"{canonical}/{model}" if model else canonical
    stripped = value.strip()
    return _LEGACY_PROVIDER_ALIASES.get(stripped, stripped)


def migrate_project_dict(project: dict) -> dict:
    """Pure function: convert a v1-shaped project dict into the v2 shape. Idempotent.

    Order: (1) when legacy image_backend exists and t2i/i2i are missing, split it into two fields (copying the original
    value); (2) normalize the provider part of the 7 provider fields one by one; (3) delete the legacy image_backend
    key. Doesn't change schema_version (written when the file-level migrate commits).
    """
    data = dict(project)

    # (1) Field split: legacy image_backend -> image_provider_t2i / _i2i (only fills missing slots)
    legacy = data.get("image_backend")
    if isinstance(legacy, str) and legacy:
        data.setdefault("image_provider_t2i", legacy)
        data.setdefault("image_provider_i2i", legacy)

    for key in _PROVIDER_FIELDS:
        value = data.get(key)
        if isinstance(value, str) and value:
            data[key] = _normalize_field(value)

    data.pop("image_backend", None)

    return data


def migrate_v1_to_v2(project_dir: Path) -> None:
    """v1->v2 file-level migration. A single atomic write, naturally crash-retryable (either old value or new value, no
    half state).
    """
    pj = project_dir / "project.json"
    if not pj.exists():
        return
    data = load_json(pj)
    # or 0: explicit null means the same as a missing field (v0); comparing None >= 2 directly would raise TypeError
    if (data.get("schema_version") or 0) >= 2:
        return
    migrated = migrate_project_dict(data)
    migrated["schema_version"] = 2
    atomic_write_json(pj, migrated)
