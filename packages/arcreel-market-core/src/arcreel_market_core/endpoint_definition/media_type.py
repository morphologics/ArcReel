"""Read a definition's media type: shared by the index projection, the endpoint projection and the mirrored column."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .kinds import COMFYUI_KIND, DECLARATIVE_KIND

# Media type when a declarative definition omits ``media_type``. Existing definitions that omit the field and the bundled definitions are all video definitions,
# so the default must be video.
DEFAULT_DECLARATIVE_MEDIA_TYPE = "video"

# ``kind`` -> read the media type from the definition. Both kinds are declared by the definition itself, and ComfyUI definitions must write it.
_MEDIA_TYPE_BY_KIND: Mapping[str, Callable[[Mapping[str, Any]], str]] = {
    DECLARATIVE_KIND: lambda definition: str(definition.get("media_type", DEFAULT_DECLARATIVE_MEDIA_TYPE)),
    COMFYUI_KIND: lambda definition: str(definition["media_type"]),
}


def definition_media_type(definition: Mapping[str, Any]) -> str:
    """Read the media type of a definition that has **already passed validation**, by ``kind``.

    Raises:
        KeyError: The definition lacks ``kind``, or a ComfyUI definition lacks ``media_type``.
        ValueError: The definition's ``kind`` has no way to read a media type.


    Raises:
    """
    kind = str(definition["kind"])
    read = _MEDIA_TYPE_BY_KIND.get(kind)
    if read is None:
        raise ValueError(f"unsupported endpoint definition kind: {kind!r}")
    return read(definition)
