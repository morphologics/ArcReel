"""ArcReel Agent per-session configuration, capability evaluation and resolution of new-session defaults.

Session metadata persists ``credential_id``, the main-conversation ``model`` and a single ``reasoning_effort``.
The model's reasoning-effort capability is evaluated from the catalog's three-state facts, via the existing credential
entry binding and ADR 0105 name matching:
``None`` / an unrecognised model counts as unknown (all 6 levels shown, nothing sent by default, no local blocking),
an empty set counts as explicitly unsupported (selector hidden), a non-empty set is shown as declared.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, cast

from sqlalchemy.ext.asyncio import AsyncSession

from arcreel_catalog_core import REASONING_EFFORTS, ReasoningEffort, TextFacts
from lib.agent.credential_tiers import agent_pricing, tier_models
from lib.catalog import query as catalog
from lib.config.repository import SystemSettingRepository
from lib.db.models.agent_credential import AgentAnthropicCredential
from lib.db.repositories.agent_credential_repo import AgentCredentialRepository

DEFAULT_CREDENTIAL_SETTING_KEY = "agent_default_credential_id"
DEFAULT_MODEL_SETTING_KEY = "agent_default_model"
DEFAULT_REASONING_EFFORT_SETTING_KEY = "agent_default_reasoning_effort"

AgentEffortArg = Literal["low", "medium", "high", "xhigh", "max"]


class MissingAgentCredentialError(RuntimeError):
    """The Agent credential the session refers to has been deleted; the session cannot be assembled or send."""

    def __init__(self, credential_id: int) -> None:
        self.credential_id = credential_id
        super().__init__(f"agent credential {credential_id} not found")


class InvalidAgentCredentialSelectionError(ValueError):
    """An attempt to unbind the session's credential while Agent credentials exist."""


class InvalidAgentReasoningEffortError(ValueError):
    """The reasoning-effort value is not one of the canonical levels."""

    def __init__(self, value: str) -> None:
        self.value = value
        super().__init__(f"invalid reasoning effort: {value!r}")


class UnsupportedAgentReasoningEffortError(ValueError):
    """A known model does not support the requested explicit reasoning effort."""

    def __init__(self, *, effort: str, model: str, allowed: tuple[ReasoningEffort, ...]) -> None:
        self.effort = effort
        self.model = model
        self.allowed = allowed
        super().__init__(f"model {model!r} does not support reasoning effort {effort!r}")


@dataclass(frozen=True)
class AgentModelCapability:
    """Result of evaluating the reasoning-effort capability of the Agent's main-conversation model."""

    effective_model: str | None
    entry_display_name: str | None
    reasoning_efforts_known: bool
    allowed_reasoning_efforts: tuple[ReasoningEffort, ...]

    @property
    def hide_reasoning_effort(self) -> bool:
        return self.reasoning_efforts_known and len(self.allowed_reasoning_efforts) == 0


@dataclass(frozen=True)
class AgentSessionConfig:
    """The runtime configuration triple of one Agent session."""

    credential_id: int | None = None
    model: str | None = None
    reasoning_effort: ReasoningEffort | None = None

    @property
    def is_uninitialized(self) -> bool:
        return self.credential_id is None and self.model is None and self.reasoning_effort is None


@dataclass(frozen=True)
class ResolvedAgentSwitch:
    """The target configuration of one configuration switch, after validation and normalisation."""

    config: AgentSessionConfig
    capability: AgentModelCapability
    credential: AgentAnthropicCredential | None
    reasoning_effort_reset: bool = False
    reasoning_effort_reset_from: ReasoningEffort | None = None


def normalize_agent_reasoning_effort(raw: str | None) -> ReasoningEffort | None:
    """Normalise an input reasoning effort to ``None`` (default, nothing sent) or one of the 6 levels; invalid values raise."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned not in REASONING_EFFORTS:
        raise InvalidAgentReasoningEffortError(cleaned)
    return cast(ReasoningEffort, cleaned)


def sdk_reasoning_options(
    effort: ReasoningEffort | None,
) -> tuple[dict[str, str] | None, AgentEffortArg | None]:
    """Map a canonical reasoning effort to ``ClaudeAgentOptions`` ``(thinking, effort)``.

    - ``None``: default (nothing sent), both are ``None``, no ``--thinking`` / ``--effort`` set on the SDK
    - ``"off"``: ``thinking={"type": "disabled"}``, ``effort=None``
    - the other 5 levels: ``thinking=None``, ``effort=<value>``
    """
    if effort is None:
        return None, None
    if effort == "off":
        return {"type": "disabled"}, None
    return None, cast(AgentEffortArg, effort)


def effective_main_model(
    credential: AgentAnthropicCredential | None,
    model: str | None,
    settings: Mapping[str, str],
) -> str | None:
    """Resolve the effective main-conversation model name: the session's explicit model first, then the credential's default model, finally the system setting."""
    explicit = (model or "").strip()
    if explicit:
        return explicit
    if credential is not None:
        return tier_models(credential, settings)["model"] or None
    return settings.get("anthropic_model", "").strip() or None


def evaluate_agent_model_capability(
    credential: AgentAnthropicCredential | None,
    model: str | None,
    settings: Mapping[str, str],
) -> AgentModelCapability:
    """Evaluate the reasoning-effort capability of the Agent's main-conversation model via credential entry binding and ADR 0105 name matching."""
    effective = effective_main_model(credential, model, settings)
    if not effective:
        return AgentModelCapability(
            effective_model=None,
            entry_display_name=None,
            reasoning_efforts_known=False,
            allowed_reasoning_efforts=REASONING_EFFORTS,
        )

    binding_ref = agent_pricing(credential, settings).entry_binding_for(effective) if credential is not None else None
    entry = catalog.find_entry(
        effective,
        media_type="text",
        binding=catalog.binding_key(binding_ref, "text") if binding_ref else None,
    )
    if entry is None or not isinstance(entry.facts, TextFacts) or entry.facts.reasoning_efforts is None:
        return AgentModelCapability(
            effective_model=effective,
            entry_display_name=entry.display_name if entry is not None else None,
            reasoning_efforts_known=False,
            allowed_reasoning_efforts=REASONING_EFFORTS,
        )
    allowed = cast(
        tuple[ReasoningEffort, ...],
        tuple(level for level in entry.facts.reasoning_efforts if level in REASONING_EFFORTS),
    )
    return AgentModelCapability(
        effective_model=effective,
        entry_display_name=entry.display_name,
        reasoning_efforts_known=True,
        allowed_reasoning_efforts=allowed,
    )


def _parse_int_setting(raw: str) -> int | None:
    text = raw.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _safe_reasoning_effort(raw: str) -> ReasoningEffort | None:
    text = raw.strip()
    if text in REASONING_EFFORTS:
        return cast(ReasoningEffort, text)
    return None


async def resolve_agent_session_defaults(
    session: AsyncSession,
) -> tuple[AgentSessionConfig, AgentModelCapability, AgentAnthropicCredential | None]:
    """Resolve the new-session default configuration: the default from the last successful explicit switch first, else the current active credential."""
    settings = await SystemSettingRepository(session).get_all()
    cred_repo = AgentCredentialRepository(session)

    saved_cred_id = _parse_int_setting(settings.get(DEFAULT_CREDENTIAL_SETTING_KEY, ""))
    saved_model = settings.get(DEFAULT_MODEL_SETTING_KEY, "").strip() or None
    saved_effort = _safe_reasoning_effort(settings.get(DEFAULT_REASONING_EFFORT_SETTING_KEY, ""))

    cred: AgentAnthropicCredential | None = None
    model: str | None = None
    effort: ReasoningEffort | None = saved_effort

    if saved_cred_id is not None:
        cred = await cred_repo.get(saved_cred_id)
        if cred is not None:
            model = saved_model or (tier_models(cred, settings)["model"] or None)
        else:
            cred = await cred_repo.get_active()
            model = (tier_models(cred, settings)["model"] or None) if cred is not None else None
    else:
        cred = await cred_repo.get_active()
        if cred is not None:
            model = saved_model or (tier_models(cred, settings)["model"] or None)
        else:
            model = saved_model or (settings.get("anthropic_model", "").strip() or None)

    cap = evaluate_agent_model_capability(cred, model, settings)
    if effort is not None and cap.reasoning_efforts_known and effort not in cap.allowed_reasoning_efforts:
        effort = None

    config = AgentSessionConfig(
        credential_id=cred.id if cred is not None else None,
        model=model,
        reasoning_effort=effort,
    )
    return config, cap, cred


async def save_agent_session_defaults(session: AsyncSession, config: AgentSessionConfig) -> None:
    """Save the default configuration for later new sessions; never changes the instance-level active credential (is_active)."""
    repo = SystemSettingRepository(session)
    await repo.upsert(
        DEFAULT_CREDENTIAL_SETTING_KEY,
        str(config.credential_id) if config.credential_id is not None else "",
    )
    await repo.upsert(DEFAULT_MODEL_SETTING_KEY, (config.model or "").strip())
    await repo.upsert(DEFAULT_REASONING_EFFORT_SETTING_KEY, config.reasoning_effort or "")


async def clear_agent_session_defaults(session: AsyncSession) -> None:
    """Clear the explicitly saved new-session default override, so later new sessions follow the current active credential."""
    repo = SystemSettingRepository(session)
    await repo.upsert(DEFAULT_CREDENTIAL_SETTING_KEY, "")
    await repo.upsert(DEFAULT_MODEL_SETTING_KEY, "")
    await repo.upsert(DEFAULT_REASONING_EFFORT_SETTING_KEY, "")


async def resolve_switch_target(
    session: AsyncSession,
    current: AgentSessionConfig,
    *,
    credential_id_provided: bool = False,
    credential_id: int | None = None,
    model_provided: bool = False,
    model: str | None = None,
    reasoning_effort_provided: bool = False,
    reasoning_effort: str | None = None,
) -> ResolvedAgentSwitch:
    """Resolve and validate the target configuration from the current session configuration and the incremental change; known incompatible levels are reset automatically."""
    settings = await SystemSettingRepository(session).get_all()
    cred_repo = AgentCredentialRepository(session)

    if credential_id_provided:
        if credential_id is None:
            if current.credential_id is not None or await cred_repo.get_active() is not None:
                raise InvalidAgentCredentialSelectionError("credential_id cannot be null when agent credentials exist")
            target_cred_id = None
        else:
            target_cred_id = credential_id
    else:
        target_cred_id = current.credential_id
        if target_cred_id is None:
            active = await cred_repo.get_active()
            if active is not None:
                target_cred_id = active.id
    cred: AgentAnthropicCredential | None = None
    if target_cred_id is not None:
        cred = await cred_repo.get(target_cred_id)
        if cred is None:
            raise MissingAgentCredentialError(target_cred_id)

    cred_changed = target_cred_id != current.credential_id

    if model_provided:
        cleaned_model = (model or "").strip() or None
        if cleaned_model is None and cred is not None:
            target_model = tier_models(cred, settings)["model"] or None
        else:
            target_model = cleaned_model
    elif cred_changed and (credential_id_provided or current.model is None):
        target_model = (tier_models(cred, settings)["model"] or None) if cred is not None else None
    else:
        target_model = current.model

    model_changed = target_model != current.model

    if reasoning_effort_provided:
        target_effort = normalize_agent_reasoning_effort(reasoning_effort)
    else:
        target_effort = current.reasoning_effort

    cap = evaluate_agent_model_capability(cred, target_model, settings)
    reset = False
    reset_from: ReasoningEffort | None = None

    if target_effort is not None and cap.reasoning_efforts_known and target_effort not in cap.allowed_reasoning_efforts:
        if cred_changed or model_changed or not reasoning_effort_provided:
            reset = True
            reset_from = target_effort
            target_effort = None
        else:
            raise UnsupportedAgentReasoningEffortError(
                effort=target_effort,
                model=cap.effective_model or "",
                allowed=cap.allowed_reasoning_efforts,
            )

    return ResolvedAgentSwitch(
        config=AgentSessionConfig(
            credential_id=target_cred_id,
            model=target_model,
            reasoning_effort=target_effort,
        ),
        capability=cap,
        credential=cred,
        reasoning_effort_reset=reset,
        reasoning_effort_reset_from=reset_from,
    )
