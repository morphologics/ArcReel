"""随核心库分发的生产模版实例。"""

import logging
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from .engine import PromptTemplates

BUILTIN_DIRECTORY = Path(__file__).parent / "templates"

# YouReel (owner 2026-11-29): a template language switch, to compare the output of the Chinese templates (templates/,
# upstream's) with their English translations (templates_en/, same paths; see TEMPLATES_EN.md beside it). The language comes from
# use_template_language() when a caller sets one (a comparison run renders both in one process), else from the
# ARCREEL_PROMPT_TEMPLATE_LANG environment setting, else "zh": unset, the studio behaves exactly as upstream. The
# English registry is loaded on first use only. Callers keep importing builtin_templates; it hands every call to the
# registry of the active language.
TEMPLATE_DIRECTORIES = {"zh": BUILTIN_DIRECTORY, "en": Path(__file__).parent / "templates_en"}
DEFAULT_TEMPLATE_LANGUAGE = "zh"
TEMPLATE_LANGUAGE_ENV = "ARCREEL_PROMPT_TEMPLATE_LANG"

logger = logging.getLogger(__name__)

_override: ContextVar[str | None] = ContextVar("prompt_template_language", default=None)
_registries: dict[str, PromptTemplates] = {DEFAULT_TEMPLATE_LANGUAGE: PromptTemplates(BUILTIN_DIRECTORY)}
_registries_lock = threading.Lock()
_warned_values: set[str] = set()


def _checked(language: str) -> str:
    value = language.strip().lower()
    if value not in TEMPLATE_DIRECTORIES:
        raise ValueError(f"unknown prompt template language {language!r}; expected one of {sorted(TEMPLATE_DIRECTORIES)}")
    return value


def template_language() -> str:
    """The active template language: the caller's use_template_language(), else the environment setting, else zh.

    An unknown environment value falls back to zh with one warning, so a typo cannot stop generation."""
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


def templates_for(language: str) -> PromptTemplates:
    """The template registry of one language, loaded on first use."""
    language = _checked(language)
    registry = _registries.get(language)
    if registry is None:
        with _registries_lock:
            registry = _registries.get(language)
            if registry is None:
                registry = PromptTemplates(TEMPLATE_DIRECTORIES[language])
                _registries[language] = registry
    return registry


@contextmanager
def use_template_language(language: str) -> Iterator[None]:
    """Render with `language`'s templates inside the block (this thread / task and what it starts), whatever the
    environment setting says."""
    token = _override.set(_checked(language))
    try:
        yield
    finally:
        _override.reset(token)


class _LanguageSwitchedTemplates:
    """builtin_templates: every attribute is taken from the registry of the active language."""

    def __getattr__(self, name: str) -> Any:
        return getattr(templates_for(template_language()), name)


builtin_templates: PromptTemplates = _LanguageSwitchedTemplates()  # type: ignore[assignment]
