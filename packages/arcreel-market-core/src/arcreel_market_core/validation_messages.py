"""Structured carrier for validation messages (locale-neutral ``key + params``).

Diagnostics produced by validators flow to several consumption boundaries: web requests render by ``Accept-Language``, Agent tools always render with the
app's default language, and the market source CLI carries no translation catalog. So a message cannot be fixed into a bare string of some language
at the point of production -- produce structure, render at the boundary. This package carries no translation catalog: rendering always takes a translator from the caller; boundaries
without a catalog use :func:`code_translator` to output the ``key`` and the parameters themselves.

Values in ``params`` are substituted directly via ``str.format`` by default; words that must follow the language are wrapped in ``MessageRef``,
and complete nested sentences use ``ValidationMessage``; at render time both are translated into the same language first and then substituted.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

# Pass-through key used by ``ValidationMessage.literal``: the message body is already finished text (Pydantic errors,
# third-party exception text) with no translatable structure, and is output as-is after substitution.
LITERAL_KEY = "val_literal"

type Translator = Callable[..., str]


@dataclass(frozen=True)
class MessageRef:
    """A nested translation key in a parameter slot: at render time it is first translated to the current language, then substituted as a parameter into the outer message."""

    key: str


@dataclass(frozen=True)
class MessageJoin:
    """A sequence of fragments in a parameter slot: literal text mixed with ``MessageRef``, each resolved in turn and joined with the separator.

    For cases where one parameter slot must carry several sub-messages (e.g. compressing multiple Pydantic errors into a one-line summary).
    """

    parts: tuple[MessagePart, ...]
    separator: str = "; "


# Elements allowed in a fragment sequence: literal text, a nested translation key, or a further nested fragment sequence.
type MessagePart = str | MessageRef | MessageJoin


@dataclass(frozen=True)
class ValidationMessage:
    """A locale-neutral validation message."""

    key: str
    params: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def literal(cls, text: str) -> ValidationMessage:
        """Wrap an already-composed string into a message, so sources with no translatable structure (Pydantic errors, etc.) reuse the same channel."""
        return cls(LITERAL_KEY, {"text": text})

    def render(self, translate: Translator) -> str:
        """Render to text via ``translate``; messages and translation keys nested in parameters use the same translator."""
        resolved = {name: _resolve_param(value, translate) for name, value in self.params.items()}
        return translate(self.key, **resolved)


def code_translator(key: str, **params: Any) -> str:
    """A translator without a translation catalog: outputs the ``key`` and the parameters themselves, and literal messages as-is.

    Shaped like ``val_market_slug_invalid(slug=My Slug)``, with parameters sorted by name and values substituted as-is without quotes, so text rendered from nested
    messages is not escaped layer by layer when substituted into the outer one. For boundaries such as the CLI and exception text that have no language context and should not carry a translation
    catalog.
    """
    if key == LITERAL_KEY:
        return str(params.get("text", ""))
    if not params:
        return key
    rendered = ", ".join(f"{name}={value}" for name, value in sorted(params.items()))
    return f"{key}({rendered})"


def _resolve_param(value: Any, translate: Translator) -> Any:
    """Resolve nested translation markers in a parameter value into text in the current language; other values are returned as-is."""
    if isinstance(value, ValidationMessage):
        return value.render(translate)
    if isinstance(value, MessageRef):
        return translate(value.key)
    if isinstance(value, MessageJoin):
        return value.separator.join(str(_resolve_param(part, translate)) for part in value.parts)
    return value
