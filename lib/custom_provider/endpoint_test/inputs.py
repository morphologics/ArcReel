"""Input value objects shared by the three endpoint test modes: call parameters, credentials, materials.

The parameter set has the same names as ``VideoGenerationRequest``, except there is no seed -- the product UI has
nowhere to set it, and always null in a trial run would only make the template delete the key, leaving a branch that
is never reached. Materials do not go into the asset library or the project: the caller reads them into memory and
hands them here, discarded after use.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from arcreel_market_core.endpoint_definition import AssetData

#: Mapping from material source name (enum of ``inputs.*.source``) to "is list-type"; the multipart field name is the source name.
ASSET_SOURCES: Mapping[str, bool] = {
    "start_image": False,
    "end_image": False,
    "reference_images": True,
    "reference_audio_files": True,
}


@dataclass(frozen=True)
class EndpointTestParameters:
    """Call parameters of one endpoint test."""

    model: str
    prompt: str
    duration_seconds: int = 5
    aspect_ratio: str = "9:16"
    resolution: str | None = None
    generate_audio: bool = True


@dataclass(frozen=True)
class EndpointTestCredentials:
    """Inline credentials. The entry point that reads from the DB by ``provider_id`` converts to the same value object at the service boundary."""

    base_url: str
    api_key: str


@dataclass(frozen=True)
class EndpointTestAssets:
    """按来源归拢素材内容与试跑诊断用的原文件名。"""

    by_source: Mapping[str, AssetData | Sequence[AssetData] | None] = field(default_factory=dict)
    filenames: Mapping[str, Sequence[str]] = field(default_factory=dict)

    def get(self, source: str) -> AssetData | Sequence[AssetData] | None:
        return self.by_source.get(source)

    def items(self, source: str) -> list[AssetData]:
        """Materials of a list-type source; empty list when absent or for single-value sources."""
        value = self.by_source.get(source)
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            return list(value)
        return []

    def single(self, source: str) -> AssetData | None:
        """Material of a single-value source; ``None`` when absent."""
        value = self.by_source.get(source)
        return value if isinstance(value, AssetData) else None
