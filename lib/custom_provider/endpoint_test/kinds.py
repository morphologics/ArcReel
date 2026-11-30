"""Implementation of each definition ``kind`` in endpoint testing: how to render the preview, how to assemble test connection, which credentials it needs.

Division of labour with :mod:`.modes`: that one is a pure roster of "supported or not" (no runtime imports, the
three HTTP entry points share one support matrix), this one is "how to do the supported ones". The two tables are
aligned by kind, and ``test_the_support_matrix_and_the_implementations_cover_the_same_kinds`` keeps them from diverging.

The router therefore knows no kind: it takes this implementation by the ``kind`` in the definition, and the rest of
the flow is identical for both kinds -- credential normalisation, material saving, accounting, disk writes and
cancellation should not be written once per endpoint kind.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from arcreel_market_core.endpoint_definition import COMFYUI_KIND, DECLARATIVE_KIND
from lib.custom_provider.endpoints import declarative_requires_api_key, declarative_requires_base_url
from lib.custom_provider.path_overrides import NO_PATH_OVERRIDES, PathOverrides

from .comfyui import comfyui_credential_needs, comfyui_target, preview_comfyui_request
from .inputs import EndpointTestAssets, EndpointTestCredentials, EndpointTestParameters
from .preview import RequestPreview, preview_request
from .trial_run import TrialRunTarget, declarative_target


class PreviewFn(Protocol):
    """Render one preview request."""

    def __call__(
        self,
        definition: Mapping[str, Any],
        parameters: EndpointTestParameters,
        *,
        credentials: EndpointTestCredentials | None = None,
        assets: EndpointTestAssets | None = None,
        placeholder_missing_assets: bool = True,
        path_overrides: PathOverrides = NO_PATH_OVERRIDES,
    ) -> RequestPreview: ...


class TrialTargetFn(Protocol):
    """Assemble the test connection target from an inline definition and credentials."""

    def __call__(
        self,
        definition: Mapping[str, Any],
        credentials: EndpointTestCredentials,
        parameters: EndpointTestParameters,
        *,
        provider: str | None = None,
    ) -> TrialRunTarget: ...


@dataclass(frozen=True)
class KindTestSupport:
    """Endpoint test implementation of one kind."""

    preview: PreviewFn
    #: Does this definition need ``base_url`` / ``api_key``. A definition needing neither can be called without credentials.
    credential_needs: Callable[[Mapping[str, Any]], tuple[bool, bool]]
    trial_target: TrialTargetFn
    #: Whether the test connection result contains a rendered submit request (which also serves as the pre-submit render gate).
    #: ComfyUI does not: the seed and material reference names of the workflow actually sent are only fixed at the moment of submission.
    trial_run_request_preview: bool


def _declarative_credential_needs(definition: Mapping[str, Any]) -> tuple[bool, bool]:
    return declarative_requires_base_url(definition), declarative_requires_api_key(definition)


_SUPPORT_BY_KIND: Mapping[str, KindTestSupport] = {
    DECLARATIVE_KIND: KindTestSupport(
        preview=preview_request,
        credential_needs=_declarative_credential_needs,
        trial_target=declarative_target,
        trial_run_request_preview=True,
    ),
    COMFYUI_KIND: KindTestSupport(
        preview=preview_comfyui_request,
        credential_needs=comfyui_credential_needs,
        trial_target=comfyui_target,
        trial_run_request_preview=False,
    ),
}


#: All kinds that have an endpoint test implementation. Consistent with :data:`.modes.TESTABLE_KINDS`.
SUPPORTED_KINDS = frozenset(_SUPPORT_BY_KIND)


def support_for_kind(kind: str) -> KindTestSupport:
    """The endpoint test implementation of this ``kind``.

    Raises:
        KeyError: a kind outside the roster. Callers first pass the structured rejection of
            :func:`~.modes.supports_test_mode`, so any kind reaching here must have an implementation.


    Raises:
    """
    return _SUPPORT_BY_KIND[kind]
