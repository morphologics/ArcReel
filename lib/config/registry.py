from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from lib.backends.agnes_shared import AGNES_BASE_URL
from lib.backends.ark_shared import ARK_BASE_URL
from lib.backends.dashscope_shared import DASHSCOPE_BASE_URL
from lib.backends.minimax_shared import MINIMAX_BASE_URL

# Legal concurrency lane names, aligned with CapacityTable's three capacity channels image/video/audio.
_VALID_LANES = frozenset({"image", "video", "audio"})


@dataclass(frozen=True)
class ProviderMeta:
    """Code facts of one built-in provider: display name, credential shape, default address and factory concurrency per lane.

    The provider's model list, default model, model capabilities and prices are not here; they are read via catalog
    queries (``lib.catalog.query``).
    """

    display_name: str
    required_keys: list[str]
    optional_keys: list[str] = field(default_factory=list)
    secret_keys: list[str] = field(default_factory=list)
    default_base_url: str | None = None
    # Credential "either-or" groups: when non-empty, the credential form validates "any one group satisfied" (all fields in
    # the group filled) instead of the default "all of required_keys ∩ secret_keys filled". Currently only Kling needs it
    # (single api_key / access_key+secret_key pair, either-or); an empty list (default) keeps the original semantics, with
    # the router falling back to [[all secret fields]] as a single required group. Every declared key must be a subset of
    # required_keys ∩ secret_keys, checked in __post_init__, misconfig fails fast.
    credential_groups: list[list[str]] = field(default_factory=list)
    # Factory default concurrency limits declared per lane (image / video / audio); a lane not listed uses the global
    # default. Capacity fallback priority: user-configured value > default declared here > global default. Declaring an
    # unsupported lane is harmless — _lane_limits projects unsupported lanes to 0 by media_types. Key names and limit values
    # are checked in __post_init__.
    default_concurrency: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # default_concurrency is a static registry declaration: a misspelled lane key would be silently ignored and that lane
        # drift back to the global default (concurrency limit lost), and a non-positive limit becomes capacity<=0 after
        # projection, misjudging a supported lane as unsupported. Both are author typos that should fail fast at import time,
        # not surface only when a worker loads the capacity table.
        for lane, limit in self.default_concurrency.items():
            if lane not in _VALID_LANES:
                raise ValueError(
                    f"{self.display_name} default_concurrency has unknown lane {lane!r};"
                    f" valid values: {sorted(_VALID_LANES)}"
                )
            # The registry is hand-written static data and Python does not enforce annotations at runtime; exact type checks catch author typos.
            # bool is a subclass of int, isinstance(True, int) is true and would silently let True through as concurrency 1; the
            # string "1" and the float 3.0 also violate the declared type. type() is int blocks all of these at import time.
            if type(limit) is not int or limit < 1:
                raise ValueError(f"{self.display_name} default_concurrency[{lane!r}] must be an integer >= 1, got {limit!r}")
        if self.credential_groups:
            allowed = set(self.required_keys) & set(self.secret_keys)
            covered: set[str] = set()
            for group in self.credential_groups:
                # An empty group would be judged legal by unknown=set(), and the frontend's group.every(...) is always true for an empty
                # array, misjudging the group as "satisfied" — likewise an author typo to block at import time.
                if not group:
                    raise ValueError(f"{self.display_name} credential_groups has an empty group")
                unknown = set(group) - allowed
                if unknown:
                    raise ValueError(
                        f"{self.display_name} credential_groups has keys not registered as"
                        f" required∩secret: {sorted(unknown)}"
                    )
                covered |= set(group)
            # A key not covered by any group is bound neither by the old "all required" rule nor by any group —
            # if groups are declared but a key is left unregistered, the frontend would misjudge that key as optional.
            if covered != allowed:
                raise ValueError(f"{self.display_name} credential_groups does not cover {sorted(allowed - covered)}")

    def fully_covered_credential_groups(self, values: Mapping[str, str | None]) -> list[list[str]]:
        """Return the credential groups fully covered by ``values`` (every key in the group non-empty).

        Drives the group-switch decision of the credential create/update endpoints: for providers that declare no
        credential_groups (the vast majority) this list is always empty, and callers keep the original "no group switching"
        semantics accordingly.
        """
        return [group for group in self.credential_groups if all(values.get(k) for k in group)]


PROVIDER_REGISTRY: dict[str, ProviderMeta] = {
    "gemini-aistudio": ProviderMeta(
        display_name="AI Studio",
        required_keys=["api_key"],
        optional_keys=[
            "base_url",
            "image_rpm",
            "video_rpm",
            "request_gap",
            "image_max_workers",
            "video_max_workers",
            "audio_max_workers",
        ],
        secret_keys=["api_key"],
    ),
    "gemini-vertex": ProviderMeta(
        display_name="Vertex AI",
        required_keys=["credentials_path"],
        optional_keys=[
            "gcs_bucket",
            "image_rpm",
            "video_rpm",
            "request_gap",
            "image_max_workers",
            "video_max_workers",
            "audio_max_workers",
        ],
        secret_keys=[],
    ),
    "ark": ProviderMeta(
        display_name="Volcengine Ark",
        required_keys=["api_key"],
        optional_keys=["base_url", "image_max_workers", "video_max_workers"],
        secret_keys=["api_key"],
        default_base_url=ARK_BASE_URL,
    ),
    "ark-agent-plan": ProviderMeta(
        display_name="Volcengine Ark Agent Plan",
        required_keys=["api_key"],
        optional_keys=["video_max_workers", "image_max_workers", "audio_max_workers"],
        secret_keys=["api_key"],
        default_base_url="https://ark.cn-beijing.volces.com/api/plan/v3",
    ),
    "grok": ProviderMeta(
        display_name="Grok",
        required_keys=["api_key"],
        optional_keys=["video_max_workers", "image_max_workers", "audio_max_workers"],
        secret_keys=["api_key"],
    ),
    "openai": ProviderMeta(
        display_name="OpenAI",
        required_keys=["api_key"],
        optional_keys=["base_url", "image_max_workers", "video_max_workers"],
        secret_keys=["api_key"],
    ),
    "vidu": ProviderMeta(
        display_name="Vidu",
        required_keys=["api_key"],
        optional_keys=["base_url", "image_max_workers", "video_max_workers"],
        secret_keys=["api_key"],
    ),
    "dashscope": ProviderMeta(
        display_name="Alibaba Model Studio",
        required_keys=["api_key"],
        # wan3_base_url: Wan 3.0 uses a separate maas domain that contains region and workspace,
        # which cannot be derived from the generic base_url, hence a separate key. Only wan3.0-video requests consume it (see
        # lib/backends/video_backends/dashscope.py); if empty, that model falls back to the generic base_url.
        optional_keys=["base_url", "wan3_base_url", "image_max_workers", "video_max_workers", "audio_max_workers"],
        secret_keys=["api_key"],
        default_base_url=DASHSCOPE_BASE_URL,
    ),
    "minimax": ProviderMeta(
        display_name="MiniMax",
        required_keys=["api_key"],
        optional_keys=["base_url", "image_max_workers", "video_max_workers", "audio_max_workers"],
        secret_keys=["api_key"],
        default_base_url=MINIMAX_BASE_URL,
    ),
    "kling": ProviderMeta(
        display_name="Kling",
        # The first built-in provider needing two secret strings (JWT HS256 auth); credentials are stored by registry key name
        # in the typed access_key / secret_key columns of provider_credential (see ADR 0037). api_key reuses the table's
        # existing typed api_key column (where other providers' static Bearer keys go), no new migration needed.
        required_keys=["api_key", "access_key", "secret_key"],
        optional_keys=["base_url", "image_max_workers", "video_max_workers"],
        secret_keys=["api_key", "access_key", "secret_key"],
        # Single api_key / access_key+secret_key pair, either-or (official API Key auth works for all models, AK/SK JWT
        # only for 3.0 and earlier models); when both are filled, backend_assembly dispatches with api_key first.
        credential_groups=[["api_key"], ["access_key", "secret_key"]],
        # The official domestic API domain has moved from api.klingai.com to api-beijing.klingai.com (the old domain still
        # works and has not been forcibly retired); this only affects new users who have not set base_url explicitly, existing explicit configs are unaffected.
        default_base_url="https://api-beijing.klingai.com/v1",
    ),
    "agnes": ProviderMeta(
        display_name="Agnes",
        required_keys=["api_key"],
        optional_keys=["base_url", "image_max_workers", "video_max_workers"],
        secret_keys=["api_key"],
        default_base_url=AGNES_BASE_URL,
        # The Agnes video upstream is sensitive to concurrency; the factory default is serial (default 1) to avoid provoking 503 Service busy;
        # users can override via video_max_workers. Other lanes are not declared and use the global default.
        default_concurrency={"video": 1},
    ),
}
