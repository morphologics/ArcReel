"""Contract and save-time checks for ComfyUI endpoint definitions.

The structural contract is in ``schema.json``, semantic checks in :mod:`.validator`, the registry of semantic key names in :mod:`.bindings`,
and the primitives for reading a workflow in :mod:`.workflow` and :mod:`.graph`. The only entry for definition validation is
``arcreel_market_core.endpoint_definition.validate_definition``, which dispatches here by ``kind``;
this package exports no aggregate entry, so that "dispatcher imports implementer" and "implementer imports diagnostics carrier" do not form a cycle at package level.
"""
