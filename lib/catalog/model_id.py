"""Path segment validation for provider model IDs.

Model IDs appear as part of a URL path (``/models/{model_id:path}``); WHATWG URL normalizes away ``.``, ``..`` and their
percent-encodings as dot segments, so ``a/../b`` resolves to ``b``. Rejection must therefore be decided server-side after
splitting on ``/``; frontend encoding alone can't stop it.
"""

from __future__ import annotations


def has_dot_segment(model_id: str) -> bool:
    """Whether any segment of the model ID split on ``/`` equals ``.`` or ``..``. ``a.b``, ``gpt-4.1``, ``x/y`` are unaffected."""
    return any(segment in (".", "..") for segment in model_id.split("/"))
