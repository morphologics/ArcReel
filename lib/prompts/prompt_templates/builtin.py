"""随核心库分发的生产模版实例。"""

import hashlib
import logging
import os
import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from .engine import PromptTemplates

BUILTIN_DIRECTORY = Path(__file__).parent / "templates"

# YouReel (owner 2026-11-29): a template language switch, to compare the output of the Chinese templates (templates/,
# upstream's) with their English translations (templates_en/, same paths; see TEMPLATES_EN.md beside it). In order: the
# language use_template_language() set for the current request / task (server/prompt_language.py sets it from the
# request: dynamic, for comparisons without a restart), else the ARCREEL_PROMPT_TEMPLATE_LANG environment setting (the
# final switch for normal use, owner 2026-11-29; it also covers queued generation, which runs outside any request), else
# "zh", so unset the studio behaves exactly as upstream. Callers keep importing builtin_templates; it hands every call to
# the registry of the active language and project.
#
# YouReel (owner 2026-11-29, SBI deploy/studio/PROMPT-TEMPLATE-EDITOR.md): template overrides, edited in Director's
# admin and pushed here. Three layers per language, the most specific wins per file: the project's override
# (<project>/prompt_overrides/<lang>/, for A/B trials; travels with the project when it is exported or cloned), the
# common override (<data root>/prompt_overrides/<lang>/, all members), the built-in files. Upstream's templates/ is never
# changed. A set with overrides is loaded from a merged copy under <data root>/runtime/prompt_templates/; sets are built
# at start-up and when an override is saved (server/routers/prompt_overrides.py), never inside a request.
TEMPLATE_DIRECTORIES = {"zh": BUILTIN_DIRECTORY, "en": Path(__file__).parent / "templates_en"}
DEFAULT_TEMPLATE_LANGUAGE = "zh"
TEMPLATE_LANGUAGE_ENV = "ARCREEL_PROMPT_TEMPLATE_LANG"
OVERRIDES_DIRNAME = "prompt_overrides"

logger = logging.getLogger(__name__)

_override: ContextVar[str | None] = ContextVar("prompt_template_language", default=None)
_project: ContextVar[str | None] = ContextVar("prompt_template_project", default=None)
# both built-in registries load at import (process start): loading on first use read the template files inside async
# request code, blocking the event loop (found by the test suite's blocking guard, 2026-11-29)
_base_registries: dict[str, PromptTemplates] = {language: PromptTemplates(path) for language, path in TEMPLATE_DIRECTORIES.items()}
# (language, project or None) → the registry with that layer's overrides; absent = no overrides there
_layered: dict[tuple[str, str | None], PromptTemplates] = {}
_registries_lock = threading.Lock()
_warned_values: set[str] = set()


def checked_template_language(language: str) -> str:
    """`language` normalised ("EN" → "en"); ValueError when it is not a template language."""
    value = language.strip().lower()
    if value not in TEMPLATE_DIRECTORIES:
        raise ValueError(f"unknown prompt template language {language!r}; expected one of {sorted(TEMPLATE_DIRECTORIES)}")
    return value


def template_language() -> str:
    """The active template language: the one use_template_language() set for this request / task, else the
    environment setting, else zh. An unknown environment value falls back to zh with one warning, so a typo cannot stop
    generation."""
    override = _override.get()
    if override is not None:
        return override
    configured = os.environ.get(TEMPLATE_LANGUAGE_ENV, "").strip().lower()
    if not configured:
        return DEFAULT_TEMPLATE_LANGUAGE
    if configured not in TEMPLATE_DIRECTORIES:
        if configured not in _warned_values:
            _warned_values.add(configured)
            logger.warning("%s=%r is not a template language %s; using %s", TEMPLATE_LANGUAGE_ENV, configured,
                           sorted(TEMPLATE_DIRECTORIES), DEFAULT_TEMPLATE_LANGUAGE)
        return DEFAULT_TEMPLATE_LANGUAGE
    return configured


def template_project() -> str | None:
    """The project whose overrides apply: the one set for this request (server/prompt_language.py, from the URL), else
    the project of the running generation task (its project claim), else none."""
    project = _project.get()
    if project:
        return project
    from lib.project.task_project_claim import _current_claim

    claim = _current_claim.get()
    return claim.project_name if claim is not None else None


# ── overrides on disk ──


def _data_root() -> Path:
    from lib.infra.app_data_dir import app_data_dir

    return app_data_dir()


def common_overrides_dir(language: str) -> Path:
    return _data_root() / OVERRIDES_DIRNAME / checked_template_language(language)


def project_overrides_dir(language: str, project: str) -> Path:
    return _data_root() / "projects" / project / OVERRIDES_DIRNAME / checked_template_language(language)


def _files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.rglob("*.md") if p.is_file()) if directory.is_dir() else []


def source_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def build_registry(language: str, project: str | None, *, replace: dict[str, str | None] | None = None) -> PromptTemplates:
    """The registry of `language` with the common overrides and, given `project`, its overrides laid over the
    built-in files. `replace` maps relative paths to new text (None: drop that override) without touching disk, so a
    candidate edit is checked by the studio's own loader (TemplateError when it does not load). Blocking: call it in a
    worker thread or at start-up."""
    language = checked_template_language(language)
    layers = [common_overrides_dir(language)] + ([project_overrides_dir(language, project)] if project else [])
    overlay: dict[str, str] = {}
    for layer in layers:
        for path in _files(layer):
            overlay[path.relative_to(layer).as_posix()] = path.read_text(encoding="utf-8")
    for rel, text in (replace or {}).items():
        if text is None:
            overlay.pop(rel, None)
        else:
            overlay[rel] = text
    if not overlay:
        return _base_registries[language]
    merged = _data_root() / "runtime" / "prompt_templates" / f"{language}-{project or '_common'}-{os.getpid()}-{threading.get_ident()}"
    shutil.rmtree(merged, ignore_errors=True)
    shutil.copytree(TEMPLATE_DIRECTORIES[language], merged)
    for rel, text in overlay.items():
        destination = merged / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text, encoding="utf-8")
    try:
        return PromptTemplates(merged)
    finally:
        shutil.rmtree(merged, ignore_errors=True)


def reload_overrides(language: str, project: str | None = None) -> None:
    """Rebuild the cached registry of one layer after its overrides changed (a common change also rebuilds the
    project layers built on it). Blocking: call it in a worker thread."""
    language = checked_template_language(language)
    keys = [(language, project)] if project else [(language, None)] + [k for k in list(_layered) if k[0] == language and k[1]]
    for lang, proj in keys:
        has_overrides = bool(_files(common_overrides_dir(lang))) or (proj is not None and bool(_files(project_overrides_dir(lang, proj))))
        registry = build_registry(lang, proj) if has_overrides else None
        with _registries_lock:
            if registry is None or registry is _base_registries[lang]:
                _layered.pop((lang, proj), None)
            else:
                _layered[(lang, proj)] = registry


def _load_overrides_at_start() -> None:
    """Build the registries of every layer with overrides: the common one per language, then each project that has
    its own. A failure is logged and that layer falls back to the built-in files, so a bad file cannot stop the studio."""
    try:
        root = _data_root()
    except Exception:  # no data root configured (tooling): built-in files only
        return
    projects_dir = root / "projects"
    projects = sorted(p.parent.name for p in projects_dir.glob(f"*/{OVERRIDES_DIRNAME}")) if projects_dir.is_dir() else []
    for language in TEMPLATE_DIRECTORIES:
        for project in (None, *projects):
            try:
                reload_overrides(language, project)
            except Exception:
                logger.exception("prompt template overrides of %s / %s not loaded; using the built-in files",
                                 language, project or "common")


def templates_for(language: str, project: str | None = None) -> PromptTemplates:
    """The registry of one language: the project's layered set when it has overrides, else the common layered set,
    else the built-in files."""
    language = checked_template_language(language)
    with _registries_lock:
        if project and (language, project) in _layered:
            return _layered[(language, project)]
        return _layered.get((language, None), _base_registries[language])


@contextmanager
def use_template_language(language: str) -> Iterator[None]:
    """Render with `language`'s templates inside the block (this request / task, and what it starts)."""
    token = _override.set(checked_template_language(language))
    try:
        yield
    finally:
        _override.reset(token)


def set_request_template_language(language: str | None) -> None:
    """Set (or, with None, clear) the language for the rest of the current request: for the request middleware
    (server/prompt_language.py), which sets it at the start of every request so nothing carries over from an earlier
    one. Code that renders a block in another language uses use_template_language() instead."""
    _override.set(None if language is None else checked_template_language(language))


def set_request_template_project(project: str | None) -> None:
    """Set (or clear) the project whose template overrides apply for the rest of the current request; the request
    middleware sets it on every request from the URL (/api/v1/projects/<name>/…)."""
    _project.set(project or None)


@contextmanager
def use_template_project(project: str | None) -> Iterator[None]:
    """Render with `project`'s overrides inside the block (a dry run or preview outside a request)."""
    token = _project.set(project or None)
    try:
        yield
    finally:
        _project.reset(token)


class _LanguageSwitchedTemplates:
    """builtin_templates: every attribute is taken from the registry of the active language and project."""

    def __getattr__(self, name: str) -> Any:
        return getattr(templates_for(template_language(), template_project()), name)


builtin_templates: PromptTemplates = _LanguageSwitchedTemplates()  # type: ignore[assignment]

_load_overrides_at_start()
