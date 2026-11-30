"""String-oriented text preprocessing utilities."""

from __future__ import annotations

import re

# Opening fence: ``` may be followed by whitespace, an optional json language tag (case-insensitive), optional whitespace and a newline.
# Compatible with spaced variants like ```json / ```JSON / ``` json / ```  JSON.
_OPENING_FENCE = re.compile(r"^```[ \t]*(?:json)?[ \t]*\n?", re.IGNORECASE)
_CLOSING_FENCE = re.compile(r"\n?```$")


def normalize_newlines(text: str) -> str:
    """Unify ``\\r\\n`` and lone ``\\r`` to ``\\n``, same as ``Path.read_text``'s universal newline translation."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def strip_json_code_fences(text: str) -> str:
    """Strip the outermost markdown code fence from LLM output and return plain text for json.loads.

    After stripping whitespace at both ends: strip the opening ``` fence (may carry whitespace and an optional json
    language tag, case-insensitive, compatible with variants like ```JSON / ```Json / ``` json / ```  JSON), then strip
    the trailing ``` closing fence; finally strip whitespace and return. Bare JSON without fences only gets a strip at both ends.
    """
    text = text.strip()
    text = _OPENING_FENCE.sub("", text)
    text = _CLOSING_FENCE.sub("", text)
    return text.strip()
