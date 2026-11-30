"""Mode support matrix for endpoint tests: which definition kind can run which modes, and whether supported
modes are implemented.
"""

from __future__ import annotations

import pytest

from arcreel_market_core.endpoint_definition import COMFYUI_KIND, DECLARATIVE_KIND
from lib.custom_provider.endpoint_test import SUPPORTED_KINDS, TESTABLE_KINDS, EndpointTestMode, supports_test_mode


@pytest.mark.parametrize("mode", list(EndpointTestMode))
def test_declarative_supports_every_mode(mode: EndpointTestMode):
    assert supports_test_mode(DECLARATIVE_KIND, mode)


@pytest.mark.parametrize("mode", [EndpointTestMode.PREVIEW_REQUEST, EndpointTestMode.TRIAL_RUN])
def test_comfyui_supports_previewing_and_trial_running(mode: EndpointTestMode):
    assert supports_test_mode(COMFYUI_KIND, mode)


def test_comfyui_does_not_support_checking_a_response():
    """Artifact extraction reads three fixed keys, with no user-configurable value path to verify (ADR
    0081).
    """
    assert not supports_test_mode(COMFYUI_KIND, EndpointTestMode.CHECK_RESPONSE)


@pytest.mark.parametrize("mode", list(EndpointTestMode))
def test_a_kind_without_an_implementation_supports_nothing(mode: EndpointTestMode):
    """A kind outside the catalog supports no mode at all: callers refuse it in a structured way instead of
    finding out halfway through that there is no implementation.
    """
    assert not supports_test_mode("not-a-kind", mode)


def test_modes_are_the_three_documented_ones():
    assert {mode.value for mode in EndpointTestMode} == {"preview-request", "check-response", "trial-run"}


def test_the_support_matrix_and_the_implementations_cover_the_same_kinds():
    """The two per-kind tables must not diverge: a kind the matrix allows must have an implementation, and a
    kind with an implementation must be in the matrix.
    """
    assert TESTABLE_KINDS == SUPPORTED_KINDS
