"""Model name normalization (see docs/adr/0105)."""

from __future__ import annotations


def normalize_model_name(name: str) -> str:
    """Ignore case, strip the last `/` and the namespace before it, and treat dots as hyphens.

        Date suffixes are not stripped, nor are suffixes such as `:free`, `-thinking`, `-preview`: whether a dated snapshot
        belongs to the same model is expressed by the model aliases in the catalog data.
    """
    return name.rpartition("/")[2].lower().replace(".", "-")
