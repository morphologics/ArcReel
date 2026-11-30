"""Registry of model discovery protocols (``discovery_format``), and their attachment pairing rule with endpoint definition ``kind``.

``discovery_format`` declares which interface "model discovery" and "connectivity check" use; it does not decide the call
protocol of any model: the call form is written on the call endpoint the model row attaches to. So the two are usually
unrelated: model rows of the same OpenAI-protocol provider can attach any declarative endpoint.

``comfyui`` is the only exception, and it is two-way: a ComfyUI workflow can only be submitted to a ComfyUI server, and a
ComfyUI server only accepts workflow submission. Mispairing the two shows no sign at save time and only surfaces at the
transport layer when a generation starts, so the pairing rule sits on the write side (``docs/adr/0081``).

This module has only constants and pure predicates and imports nothing that would pull up the runtime: write validation,
capacity loading and the frontend catalog all read it.
"""

from __future__ import annotations

from arcreel_market_core.endpoint_definition import COMFYUI_KIND

#: ComfyUI protocol: the connectivity check hits ``/system_stats`` bare; model discovery does not apply.
COMFYUI_DISCOVERY_FORMAT = "comfyui"


def is_comfyui_protocol(discovery_format: str) -> bool:
    """Whether this provider declares the ComfyUI protocol."""
    return discovery_format == COMFYUI_DISCOVERY_FORMAT


def endpoint_attachment_holds(*, endpoint_kind: str, discovery_format: str) -> bool:
    """Whether a model row's "endpoint × provider protocol" attachment holds.

    ComfyUI endpoints and ComfyUI-protocol providers are each other's only counterpart; all other combinations pass: the two
    answers to "is it ComfyUI" must agree, written as one equality rather than two ifs, so the two directions can't drift apart.
    """
    return (endpoint_kind == COMFYUI_KIND) == is_comfyui_protocol(discovery_format)
