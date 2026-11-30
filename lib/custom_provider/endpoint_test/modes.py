"""The three endpoint test modes, and which ones each definition ``kind`` supports.

The three modes answer three progressively deeper questions about the same definition, but not every kind can
answer all of them: whether "check response" works depends on whether the kind has user-configurable value paths to
check -- without configurable paths it would only check a piece of fixed code and give no information
(``docs/adr/0081``). Unsupported is not an invalid definition, so it does not go through definition diagnostics; the
caller turns it into a structured rejection.

This module only has the roster and one pure predicate, with no runtime imports -- the three HTTP entry points and
the service layer share one support matrix, so no entry point can let something through only to discover midway
that this kind has no implementation at all.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum

from arcreel_market_core.endpoint_definition import COMFYUI_KIND, DECLARATIVE_KIND


class EndpointTestMode(StrEnum):
    """端点测试的三种模式：预览请求、验证响应、测试连接。取值只作模式标识，不外发。"""

    PREVIEW_REQUEST = "preview-request"
    CHECK_RESPONSE = "check-response"
    TRIAL_RUN = "trial-run"


_MODES_BY_KIND: Mapping[str, frozenset[EndpointTestMode]] = {
    DECLARATIVE_KIND: frozenset(EndpointTestMode),
    # ComfyUI endpoints have no "check response": artifact extraction reads three fixed keys of the node bound to
    # ``output``, there is no user-configurable value path, and it would only check a piece of fixed code (``docs/adr/0081``).
    COMFYUI_KIND: frozenset({EndpointTestMode.PREVIEW_REQUEST, EndpointTestMode.TRIAL_RUN}),
}


#: All kinds endpoint testing knows. Must match :data:`.kinds.SUPPORTED_KINDS` -- a kind in the support matrix without
#: an implementation would let the entry point pass it through, only to discover midway there is nothing to run.
TESTABLE_KINDS = frozenset(_MODES_BY_KIND)


def supports_test_mode(kind: str, mode: EndpointTestMode) -> bool:
    """Whether a definition of this ``kind`` can run this mode."""
    return mode in _MODES_BY_KIND.get(kind, frozenset())
