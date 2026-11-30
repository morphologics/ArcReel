"""Preset table for inferring selectable durations from the model name.

Data source: lmarena video model leaderboard Top 20 (2026-05 snapshot) + common aggregator naming.
Matched in PRESETS order, returning on first hit; if no family matches → DEFAULT_FALLBACK (``[4, 8]``).

Presets have only two uses (docs/adr/0104, 0105): prefilling selectable durations when creating a model entry, and the runtime
fallback for provider models that match no entry (:mod:`lib.custom_provider.model_facts`). The fallback result is not written
to any field: provider models are not prefilled at save time, otherwise inferred values would pose as capability overrides the user set.

Ambiguity note: the same model_id (e.g. sora-2-pro) may allow different seconds on OpenAI first-party versus third-party
aggregator sites. Presets are only heuristics; channel limits are written by the user into capability overrides.
"""

from __future__ import annotations

import re

from lib.backends.dashscope_model_names import classify_wan_model

DEFAULT_FALLBACK: list[int] = [4, 8]

# Wan 3.0 (any 2-30). Source: supported_durations of wan3.0-video in lib/config/registry.py.
_WAN3_DURATIONS: list[int] = list(range(2, 31))
# Wan 2.7 (any 2-15). Source: supported_durations of wan2.7-{t2v,i2v,r2v} in lib/config/registry.py.
_WAN27_DURATIONS: list[int] = list(range(2, 16))
_HAPPYHORSE_DURATIONS: list[int] = list(range(3, 16))


# Ordered from most to least specific; returns on the first hit. Ranges are fully expanded into discrete sets.
PRESETS: list[tuple[re.Pattern[str], list[int]]] = [
    # OpenAI Sora first-party (strict regex: optional -pro, optional -YYYY-MM-DD date suffix)
    (re.compile(r"^sora-2(-pro)?(-\d{4}-\d{2}-\d{2})?$", re.I), [4, 8, 12]),
    (re.compile(r"sora.*pro", re.I), [6, 10, 12, 16, 20]),
    (re.compile(r"veo-?\d", re.I), [4, 6, 8]),
    (re.compile(r"kling[-.]?(o1|v?[123](\.\d+)?)", re.I), [5, 10]),
    (re.compile(r"^(runway[-.]?)?gen-?\d", re.I), [5, 8, 10]),
    # Luma Ray / Dream Machine
    (re.compile(r"\bray-?\d", re.I), [5, 10]),
    (re.compile(r"dreamina|seedance", re.I), list(range(4, 16))),
    (re.compile(r"jimeng", re.I), list(range(4, 16))),
    (re.compile(r"grok[-.]?imagine", re.I), list(range(1, 16))),
    (re.compile(r"vidu", re.I), list(range(1, 17))),
    (re.compile(r"pixverse|^v[56](\.\d+)?$", re.I), list(range(1, 16))),
    # MiniMax H3 (any 4-15; no token overlap with the hailuo entry below, placed next to it as part of the MiniMax family).
    # Source: supported_durations of MiniMax-H3 in lib/config/registry.py.
    (re.compile(r"minimax-h3", re.I), list(range(4, 16))),
    (re.compile(r"hailuo", re.I), [6]),
    # Wan (remaining series classify_wan_model does not classify as wan3/wan2.7, incl. Wan 2.x minor versions other than 2.7).
    # Separators accept hyphen and underscore, no identifier boundaries: this entry is a fallback heuristic; third-party model names
    # containing a wan substring like "swan3"/"wan20" landing here is closer to common values than landing on DEFAULT_FALLBACK, and
    # presets already require the user to review them in the input box. wan3/wan2.7/happyhorse are classified and returned first
    # by classify_wan_model in infer_supported_durations and never reach this entry.
    (re.compile(r"wan[-_]?\d", re.I), [4, 5]),
    # Pika
    (re.compile(r"pika", re.I), [3, 5, 10]),
]


def infer_supported_durations(model_id: str) -> list[int]:
    """Heuristically derive supported_durations from model_id.

    The return value is always a non-empty, ascending, deduplicated list of positive integers, and an independent list (the caller may safely modify it).
    """
    classification = classify_wan_model(model_id)
    if classification.family == "wan3":
        return list(_WAN3_DURATIONS)
    # wan2.7 modalities whose request construction is not implemented (videoedit / s2v / v2v, etc., see the note at
    # has_known_modality in classify_wan_model) have different duration limits from t2v/i2v/r2v; the family tier is not applied and they fall to the generic presets below.
    if classification.family == "wan2.7" and classification.has_known_modality:
        return list(_WAN27_DURATIONS)
    if classification.family == "happyhorse":
        return list(_HAPPYHORSE_DURATIONS)
    for pattern, durations in PRESETS:
        if pattern.search(model_id):
            return list(durations)
    return list(DEFAULT_FALLBACK)
