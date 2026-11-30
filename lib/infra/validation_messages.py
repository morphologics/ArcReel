"""Validation results and default-language rendering.

The message carriers (``ValidationMessage`` / ``MessageRef`` / ``MessageJoin``) live in
``arcreel_market_core.validation_messages``, which carries no translation catalog; this module connects them to the
app's ``lib.i18n``: :func:`default_translate` is the default-language (Chinese) translator used by the Agent, CLI and
internal comparisons without request context; the Web boundary instead renders in the request language via
``server.i18n.get_translator``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from arcreel_market_core.validation_messages import ValidationMessage
from lib.i18n import DEFAULT_LOCALE, _


def default_translate(key: str, **kwargs: Any) -> str:
    """Translator for the default language (Chinese)."""
    return _(key, locale=DEFAULT_LOCALE, **kwargs)


@dataclass
class ValidationResult:
    """Validation result.

    ``error_messages`` / ``warning_messages`` are the structured truth; ``errors`` / ``warnings`` are read-only views of
    them rendered in the default language, for the Agent, CLI and internal comparisons without request context. The Web
    boundary instead uses ``render_errors`` / ``render_warnings`` with a translator for the request language.
    """

    valid: bool
    error_messages: list[ValidationMessage] = field(default_factory=list)
    warning_messages: list[ValidationMessage] = field(default_factory=list)

    @property
    def errors(self) -> list[str]:
        return self.render_errors()

    @property
    def warnings(self) -> list[str]:
        return self.render_warnings()

    def render_errors(self, translate: Callable[..., str] | None = None) -> list[str]:
        return [message.render(translate or default_translate) for message in self.error_messages]

    def render_warnings(self, translate: Callable[..., str] | None = None) -> list[str]:
        return [message.render(translate or default_translate) for message in self.warning_messages]

    def __str__(self) -> str:
        errors = self.errors
        warnings = self.warnings
        if self.valid:
            msg = "Validation passed"
            if warnings:
                msg += f"\nWarnings ({len(warnings)}):\n" + "\n".join(f"  - {warning}" for warning in warnings)
            return msg

        msg = f"Validation failed ({len(errors)} errors)"
        msg += "\nErrors:\n" + "\n".join(f"  - {error}" for error in errors)
        if warnings:
            msg += f"\nWarnings ({len(warnings)}):\n" + "\n".join(f"  - {warning}" for warning in warnings)
        return msg
