"""Full-permutation reorder validation: used by the reorder endpoint of market sources.

Returns an error discriminator instead of raising an HTTP exception directly: each caller maps it to its own
domain's i18n text, and the validation semantics (equal length, no duplicates, equal sets) are maintained in one
place.
"""

from __future__ import annotations

from collections.abc import Hashable, Sequence
from typing import Literal

PermutationError = Literal["length", "duplicate", "mismatch"]


def full_permutation_error[T: Hashable](
    existing_ids: Sequence[T], proposed_ids: Sequence[T]
) -> PermutationError | None:
    """``proposed_ids`` must be a full permutation of ``existing_ids``; returns None when valid, otherwise the error
    category.
    """
    if len(proposed_ids) != len(existing_ids):
        return "length"
    if len(set(proposed_ids)) != len(proposed_ids):
        return "duplicate"
    if set(proposed_ids) != set(existing_ids):
        return "mismatch"
    return None
