"""ComfyUI endpoints: import routing, capability inference, request construction and execution.

An endpoint definition with ``kind: comfyui`` is an API-format workflow plus its node bindings (``docs/adr/0081`` and
``docs/adr/0082``). The definition contract and save-time checks live in ``arcreel_market_core.comfyui``: structural contract
``schema.json``, semantic checks ``validator``, semantic key registry ``bindings``, workflow-reading primitives
``workflow`` and ``graph``. This package is the runtime side: splitting a pasted payload three ways into definition / API
workflow / UI workflow is in :mod:`.import_shapes`, node binding inference in :mod:`.inference`, capabilities in :mod:`.capabilities`.

This package exports no aggregate entry; consumers import the submodules they need directly: the single entry for
definition validation is ``arcreel_market_core.endpoint_definition.validate_definition``, which dispatches by ``kind`` to
``arcreel_market_core.comfyui.validator``.
"""
