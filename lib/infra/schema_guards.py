"""Runtime shape checks for persisted schemas.

Dataclass field annotations describe the **expected** schema; instances are built both by this repo's typed code and
rebuilt from disk JSON by entries like ``from_dict``, so the real shape must still be validated at construction. These
check functions take ``object``, putting the split "annotations express expectation, checks handle reality" into the
types, so construction-time validation doesn't degrade into a tautology on its own annotations.
"""

from collections.abc import Mapping
from math import isfinite

__all__ = [
    "is_bool",
    "is_finite_number",
    "is_int",
    "is_mapping",
    "is_shape",
    "is_str",
]


def is_int(value: object, *, minimum: int | None = None) -> bool:
    """Strict integer check: ``bool`` is a subclass of ``int`` and is treated as non-integer here."""
    if not isinstance(value, int) or isinstance(value, bool):
        return False
    return minimum is None or value >= minimum


def is_finite_number(value: object) -> bool:
    """Finite real number check, also excluding ``bool``."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    return isfinite(value)


def is_bool(value: object) -> bool:
    return isinstance(value, bool)


def is_str(value: object) -> bool:
    return isinstance(value, str)


def is_mapping(value: object) -> bool:
    return isinstance(value, Mapping)


def is_shape(value: object, expected: type | tuple[type, ...]) -> bool:
    """Shape check of any type, for persisted fields without a dedicated predicate."""
    return isinstance(value, expected)
