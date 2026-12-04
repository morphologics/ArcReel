from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from arcreel_market_core.video_backend_contract import DEFAULT_VIDEO_POLL_TIMEOUT_SECONDS
from lib.agent.credential_tiers import TIERS, AgentPricing, Tier, agent_pricing, tier_models
from lib.catalog import query as catalog
from lib.catalog.builtin_models import disabled_builtin_models
from lib.config.env_keys import ANTHROPIC_ENV_KEYS
from lib.config.registry import PROVIDER_REGISTRY
from lib.config.repository import ProviderConfigRepository, SystemSettingRepository
from lib.db.repositories.credential_repository import CredentialRepository
from lib.infra.schema_guards import is_int

DEFAULT_TEXT_BACKEND = "gemini-aistudio/gemini-3.8-flash"
DEFAULT_AUDIO_BACKEND = "dashscope/qwen3-tts-flash"
MIN_VIDEO_POLL_TIMEOUT_SECONDS = 60

# Conservative generic request body limits for reference upload copies (an ArcReel-side safety policy constant, not any
# provider's real byte limit; the passive 413 fallback handles self-correction). Can be overridden via per-provider config keys.
# Same values as lib/references/reference_compression.DEFAULT_* (aligned by unit test assertions).
DEFAULT_REFERENCE_TOTAL_MAX_BYTES = 8 * 1024 * 1024
DEFAULT_REFERENCE_SINGLE_MAX_BYTES = 4 * 1024 * 1024

# Capacity keys the write layer validates as positive integers (one to one with CapacityTable's three lanes).
# Other number fields (image_rpm / video_rpm / request_gap) have different semantics (decimals allowed) and are not included.
_MAX_WORKERS_KEYS = frozenset({"image_max_workers", "video_max_workers", "audio_max_workers"})
_MAX_WORKERS_CODE = "max_workers_must_be_positive_integer"


class ProviderConfigValueError(ValueError):
    """Provider config value validation failed.

    Carries an i18n message code + render parameters (keys, not translations); the router layer translates generically
    into user-facing text with ``_t(exc.code, **exc.params)`` without knowing the specific validation rules.
    """

    def __init__(self, provider: str, key: str, value: str, *, code: str) -> None:
        super().__init__(f"invalid value for {provider}.{key}: {value!r} ({code})")
        self.provider = provider
        self.key = key
        self.value = value
        self.code = code
        self.params: dict[str, str] = {"field": key, "value": value}


# DB setting key → environment variable name
_ANTHROPIC_ENV_MAP: dict[str, str] = {
    "anthropic_api_key": "ANTHROPIC_API_KEY",
    "anthropic_base_url": "ANTHROPIC_BASE_URL",
    "anthropic_model": "ANTHROPIC_MODEL",
    "anthropic_default_haiku_model": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "anthropic_default_opus_model": "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "anthropic_default_sonnet_model": "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "claude_code_subagent_model": "CLAUDE_CODE_SUBAGENT_MODEL",
}
assert set(_ANTHROPIC_ENV_MAP.values()) == set(ANTHROPIC_ENV_KEYS), (
    "_ANTHROPIC_ENV_MAP has drifted from lib.config.env_keys.ANTHROPIC_ENV_KEYS"
)


_TIER_ENV_KEYS: dict[Tier, str] = {
    "model": "ANTHROPIC_MODEL",
    "haiku": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "sonnet": "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "opus": "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "subagent": "CLAUDE_CODE_SUBAGENT_MODEL",
}


@dataclass(frozen=True)
class AnthropicEnv:
    """ANTHROPIC_* environment variables injected into the Agent session, plus the pricing basis taken from the same credential row (defaults when there is no effective credential)."""

    env: dict[str, str]
    pricing: AgentPricing


async def build_anthropic_env(
    session: AsyncSession,
    *,
    credential_id: int | None = None,
    main_model: str | None = None,
    allow_active_fallback: bool = True,
) -> AnthropicEnv:
    """Read the given credential (or fall back to the active credential) from the DB and return {ENV_KEY: value} plus a
    pricing basis snapshot, **without writing os.environ**.

    The return value is injected into ClaudeAgentOptions.env by OptionsAssembler's credential injection
    (load_provider_env_overrides). The credential is read only once; environment variables and the pricing basis
    (credential id, multiplier, tier bindings) come from the same row: the session is priced by the credential bound to
    it (docs/adr/0102).

    With ``credential_id`` given, never fall back to the instance-level active credential: if that credential was
    deleted, raise ``MissingAgentCredentialError``. With ``main_model`` given, only the main conversation model
    ``ANTHROPIC_MODEL`` is overridden; the other routing tiers (sub-agents etc.) keep following that credential.
    """
    # Local import to avoid a circular dependency (agent_credential_repo → agent_credential model → base)
    from lib.agent.session_config import MissingAgentCredentialError
    from lib.db.repositories.agent_credential_repo import AgentCredentialRepository

    repo = AgentCredentialRepository(session)
    if credential_id is not None:
        cred = await repo.get(credential_id)
        if cred is None:
            raise MissingAgentCredentialError(credential_id)
    elif allow_active_fallback:
        cred = await repo.get_active()
    else:
        cred = None

    settings = await SystemSettingRepository(session).get_all()
    explicit_main = (main_model or "").strip()

    if cred is not None:
        models = tier_models(cred, settings)
        env = {
            "ANTHROPIC_API_KEY": cred.api_key or "",
            "ANTHROPIC_BASE_URL": cred.base_url or "",
            **{_TIER_ENV_KEYS[tier]: models[tier] for tier in TIERS},
        }
        if explicit_main:
            env["ANTHROPIC_MODEL"] = explicit_main
        return AnthropicEnv(env=env, pricing=agent_pricing(cred, settings))

    env = {env_key: settings.get(db_key, "").strip() for db_key, env_key in _ANTHROPIC_ENV_MAP.items()}
    if explicit_main:
        env["ANTHROPIC_MODEL"] = explicit_main
    return AnthropicEnv(env=env, pricing=AgentPricing())


@dataclass
class ProviderStatus:
    name: str
    display_name: str
    status: Literal["ready", "unconfigured", "error"]
    media_types: list[str]
    capabilities: list[str]
    required_keys: list[str]
    # Number of credentials (called "keys" in the UI), for the settings page secondary column to show "N keys configured".
    credential_count: int
    models: dict[str, dict] | None = None
    # Model keys the user disabled: not shown among default model setting candidates and not auto picked (docs/adr/0099).
    disabled_models: frozenset[str] = frozenset()


class ConfigService:
    def __init__(self, session: AsyncSession) -> None:
        self._provider_repo = ProviderConfigRepository(session)
        self._setting_repo = SystemSettingRepository(session)

    async def get_provider_config(self, provider: str) -> dict[str, str]:
        self._validate_provider(provider)
        return await self._provider_repo.get_all(provider)

    async def set_provider_config(
        self,
        provider: str,
        key: str,
        value: str,
        *,
        flush: bool = True,
    ) -> None:
        self._validate_provider(provider)
        self._validate_value(provider, key, value)
        if key in _MAX_WORKERS_KEYS:
            # Normalize to an ASCII digit string on storage (int() accepts non-canonical forms like " 5 " / "+5" / "1_0" / full-width
            # digits), so every reader gets a value that parses directly and can be echoed in a number input box
            value = str(int(value))
        meta = PROVIDER_REGISTRY[provider]
        is_secret = key in meta.secret_keys
        await self._provider_repo.set(provider, key, value, is_secret=is_secret, flush=flush)

    async def delete_provider_config(
        self,
        provider: str,
        key: str,
        *,
        flush: bool = True,
    ) -> None:
        self._validate_provider(provider)
        await self._provider_repo.delete(provider, key, flush=flush)

    async def get_all_providers_status(self) -> list[ProviderStatus]:
        cred_repo = CredentialRepository(self._provider_repo.session)
        active_creds = await cred_repo.get_active_credentials_bulk()
        credential_counts = await cred_repo.count_by_provider_bulk()
        disabled = await disabled_builtin_models(self._provider_repo.session)
        statuses = []
        for name, meta in PROVIDER_REGISTRY.items():
            status: Literal["ready", "unconfigured", "error"] = "ready" if name in active_creds else "unconfigured"
            # asdict deep-copies list/dict fields, so the return value shares no references with the model catalog and caller modifications do not affect the catalog.
            models_dict = {mid: asdict(mi) for mid, mi in catalog.list_models(name).items()}
            statuses.append(
                ProviderStatus(
                    name=name,
                    display_name=meta.display_name,
                    status=status,
                    media_types=catalog.provider_media_types(name),
                    capabilities=catalog.provider_capabilities(name),
                    required_keys=list(meta.required_keys),
                    credential_count=credential_counts.get(name, 0),
                    models=models_dict,
                    disabled_models=disabled.get(name, frozenset()),
                )
            )
        return statuses

    async def get_all_provider_configs(self) -> dict[str, dict[str, str]]:
        """Get raw config for ALL providers in a single query."""
        return await self._provider_repo.get_all_configs_bulk()

    async def get_provider_config_masked(self, provider: str) -> dict[str, dict]:
        self._validate_provider(provider)
        return await self._provider_repo.get_all_masked(provider)

    async def get_setting(self, key: str, default: str = "") -> str:
        return await self._setting_repo.get(key, default)

    async def get_all_settings(self) -> dict[str, str]:
        """Get all system settings in a single query."""
        return await self._setting_repo.get_all()

    async def set_setting(self, key: str, value: str) -> None:
        await self._setting_repo.set(key, value)

    async def get_video_poll_timeout_seconds(self) -> int:
        raw = await self._setting_repo.get(
            "video_poll_timeout_seconds",
            str(DEFAULT_VIDEO_POLL_TIMEOUT_SECONDS),
        )
        return self.parse_video_poll_timeout_seconds(raw)

    @staticmethod
    def parse_video_poll_timeout_seconds(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError:
            return DEFAULT_VIDEO_POLL_TIMEOUT_SECONDS
        return value if value >= MIN_VIDEO_POLL_TIMEOUT_SECONDS else DEFAULT_VIDEO_POLL_TIMEOUT_SECONDS

    async def set_video_poll_timeout_seconds(self, value: int) -> None:
        if not is_int(value, minimum=MIN_VIDEO_POLL_TIMEOUT_SECONDS):
            raise ValueError(
                f"video poll timeout must be an integer of at least {MIN_VIDEO_POLL_TIMEOUT_SECONDS} seconds"
            )
        await self._setting_repo.set("video_poll_timeout_seconds", str(value))

    async def get_default_text_backend(self) -> tuple[str, str]:
        raw = await self._setting_repo.get("default_text_backend", DEFAULT_TEXT_BACKEND)
        return self._parse_backend(raw, DEFAULT_TEXT_BACKEND)

    async def get_default_audio_backend(self) -> tuple[str, str]:
        raw = await self._setting_repo.get("default_audio_backend", DEFAULT_AUDIO_BACKEND)
        return self._parse_backend(raw, DEFAULT_AUDIO_BACKEND)

    async def get_narration_voice(self) -> str:
        # A blank setting counts as not configured, consistent with the strip semantics of project-level overrides, so an empty voice never enters a TTS request
        raw = await self._setting_repo.get("narration_voice", "")
        return raw.strip()

    async def get_narration_speed(self) -> float | None:
        """Narration speech rate (global setting). Unset/corrupt values return None, handled by each audio backend per its own capabilities."""
        raw = await self._setting_repo.get("narration_speed", "")
        return self.parse_narration_speed(raw)

    @staticmethod
    def parse_narration_speed(raw: str) -> float | None:
        """Parse a stored speech rate string into a valid positive finite number; blank/non-numeric/non-positive/inf/nan all count as unset."""
        text = raw.strip()
        if not text:
            return None
        try:
            speed = float(text)
        except ValueError:
            return None
        if not math.isfinite(speed) or speed <= 0:
            return None
        return speed

    @staticmethod
    def _validate_provider(provider: str) -> None:
        if provider not in PROVIDER_REGISTRY:
            raise ValueError(f"Unknown provider: {provider}")

    @staticmethod
    def _validate_value(provider: str, key: str, value: str) -> None:
        """Capacity key write validation: positive integer (≥1). Leaving it empty means the key is not written (falls back to default) and never gets here.

        0 is not a legal user input — it is only CapacityTable's internal "lane not supported" sentinel, produced in memory by
        lane projection and never written back. Once a bad value is stored, capacity reload can only fall back to defaults key
        by key and the config change silently has no effect, so it is blocked at the write entry.
        """
        if key not in _MAX_WORKERS_KEYS:
            return
        try:
            parsed = int(value)
        except ValueError:
            raise ProviderConfigValueError(provider, key, value, code=_MAX_WORKERS_CODE) from None
        if parsed < 1:
            raise ProviderConfigValueError(provider, key, value, code=_MAX_WORKERS_CODE)

    @staticmethod
    def _parse_backend(raw: str, fallback: str) -> tuple[str, str]:
        if "/" in raw:
            provider_id, model_id = raw.split("/", 1)
            return provider_id, model_id
        parts = fallback.split("/", 1)
        return parts[0], parts[1]


async def read_video_poll_timeout_seconds() -> int:
    """Open its own session to read the global video polling timeout once.

    Worker dispatch and endpoint test-connection share this: both paths read it once at the point of "about to enter a
    real generation", and writing it separately for each would make the timeout meaning diverge. The rule is "read once at
    dispatch", not each poll reading its own.
    """
    from lib.db import safe_session_factory

    async with safe_session_factory() as session:
        return await ConfigService(session).get_video_poll_timeout_seconds()
