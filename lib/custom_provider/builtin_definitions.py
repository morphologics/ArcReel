"""Bundled declarative built-in endpoints: read ``builtin_endpoints/*.json`` into validated definitions and derive endpoint metadata.

Built-in call endpoints have two implementation forms: a Python backend, or a declarative definition shipped with the
release. The latter's definition JSON lives under ``builtin_endpoints/``, **the file name is the built-in key**, and
:mod:`lib.custom_provider.endpoints` reads them into the registry at import time. Definitions are not stored in the DB,
users cannot edit or delete them, and replacing the file on upgrade takes effect.

Loading is fail-fast: if any definition is invalid (JSON parse failure, fails the shared validator, key uses the ``ce-``
prefix, author is not ArcReel) the process does not start, instead of failing only when a user picks that endpoint and
starts a generation. Validation always goes through
:func:`arcreel_market_core.endpoint_definition.validate_definition`: bundled and user definitions are measured by the same rule.

This module only does "file → definition + metadata" and does not build
:class:`~lib.custom_provider.endpoints.EndpointSpec`, so it does not depend on ``endpoints`` (which depends on this module).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from arcreel_market_core.endpoint_definition import DefinitionIssue, validate_definition
from arcreel_market_core.video_backend_contract import VideoCapabilities
from lib.capabilities.kernel import Endpoint
from lib.custom_provider import CUSTOM_ENDPOINT_KEY_PREFIX
from lib.custom_provider.definition_capabilities import decode_definition

BUILTIN_DEFINITIONS_DIR = Path(__file__).parent / "builtin_endpoints"

#: Author credit of bundled definitions. Copies made by "copy as mine" keep it; users may change the name and version as they like.
BUILTIN_DEFINITION_AUTHOR = "ArcReel"


class BuiltinDefinitionError(RuntimeError):
    """A bundled definition is invalid. Raised at import time; the process then fails to start."""


def load_builtin_definitions(directory: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read all ``<key>.json`` in the directory, validate each, and return "built-in key → definition".

    Keys are sorted by file name, so the order shown in the registry does not drift with file system traversal order.
    """
    base = BUILTIN_DEFINITIONS_DIR if directory is None else directory
    if not base.is_dir():
        raise BuiltinDefinitionError(f"Bundled definitions directory does not exist: {base}")
    return {path.stem: load_builtin_definition(path) for path in sorted(base.glob("*.json"))}


@cache
def builtin_definitions() -> Mapping[str, dict[str, Any]]:
    """内置装配与自定义端点注册表共用的随版定义。"""
    return load_builtin_definitions()


def load_builtin_definition(path: Path) -> dict[str, Any]:
    """Read and validate a single bundled definition. Raises :class:`BuiltinDefinitionError` if invalid."""
    key = path.stem
    if key.startswith(CUSTOM_ENDPOINT_KEY_PREFIX):
        raise BuiltinDefinitionError(
            f"Bundled definition {path.name}: built-in key uses the custom endpoint prefix {CUSTOM_ENDPOINT_KEY_PREFIX!r}"
        )
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BuiltinDefinitionError(f"Bundled definition {path.name} is not valid JSON: {exc}") from exc
    diagnostics = validate_definition(document)
    if not diagnostics.valid:
        raise BuiltinDefinitionError(f"Bundled definition {path.name} failed validation: {_format_issues(diagnostics.errors)}")
    author = document["meta"]["author"]
    if author != BUILTIN_DEFINITION_AUTHOR:
        raise BuiltinDefinitionError(
            f"Bundled definition {path.name}: meta.author must be {BUILTIN_DEFINITION_AUTHOR!r}, got {author!r}"
        )
    return document


def _format_issues(issues: Sequence[DefinitionIssue]) -> str:
    """Join the diagnostics into one line readable at import time. There is no request context to take a language from here, so only codes and paths are rendered."""
    return "; ".join(f"{issue.path}: {issue.code.value}" for issue in issues)


def declarative_family(key: str) -> str:
    """The first segment of the built-in key is the family (``newapi-video`` → ``newapi``)."""
    return key.split("-", 1)[0]


def declarative_display_name(definition: Mapping[str, Any]) -> str:
    """The display name is ``meta.name``: endpoint names are provider proper nouns, not translated, and no mapping is kept outside the definition."""
    name: str = definition["meta"]["name"]
    return name


def declarative_request_path(definition: Mapping[str, Any]) -> str:
    """The submit URL template with the ``{{ base_url }}`` prefix removed, for the catalog to show the call path.

    The URL in the definition is a full template, while the catalog's ``request_path_template``, like Python built-ins, shows
    only the path; when the template does not start with base_url but hard-codes a provider domain, scheme / authority are dropped too.
    """
    url: str = definition["submit"]["url"]
    stripped = url.strip()
    for prefix in ("{{base_url}}", "{{ base_url }}"):
        if stripped.startswith(prefix):
            return stripped[len(prefix) :]
    parsed = urlsplit(stripped)
    if parsed.scheme and parsed.netloc:
        return parsed.path + (f"?{parsed.query}" if parsed.query else "") or "/"
    return stripped


@cache
def builtin_video_description(endpoint: str) -> Endpoint:
    return decode_definition(builtin_definitions()[endpoint])


def declarative_video_capabilities(definition: Mapping[str, Any]) -> VideoCapabilities:
    """Public compatibility name for the declarative capability projection; the implementation is centralized in the capability synthesis module."""
    from lib.custom_provider.capabilities import video_capabilities_from_definition

    return video_capabilities_from_definition(definition)
