"""Container kinds of endpoint definitions: every place that dispatches by kind shares the same set of names.

``kind`` is the top-level field of the definition JSON; it decides which call shape the definition describes, and which implementation every later step uses:
structural and semantic validation, the ``EndpointSpec`` projection, the media type of the mirrored column, and which modes endpoint testing supports. Each dispatch
point has its own "kind -> implementation" table, whose key set is the kinds that layer recognizes; container-level validation lets through only kinds that have a validation implementation.

This module holds constants only and imports no module in the repo -- the dispatch points are scattered across the validator, projection and routing layers, and sharing the same constants
keeps one layer from misspelling a kind name and still running.
"""

from __future__ import annotations

# Declarative definition: the "JSON in/out + submit/poll" school, with request templates and value paths written in the definition (``docs/adr/0067``).
DECLARATIVE_KIND = "declarative"

# ComfyUI definition: an API-format workflow together with its node bindings (``docs/adr/0081``).
COMFYUI_KIND = "comfyui"
