"""ArcReel market source tools and the endpoint definition validator.

Market source side (``market``): address resolution, index schema and projection, entry validation, index
generation, icon checks, and directory validation. Endpoint definitions (``endpoint_definition`` and what it depends
on): two-layer structure and semantic validation. Diagnostics are always ``code + params``; this package carries no
translation catalog, and rendering is done by a translator passed in by the caller.
"""
