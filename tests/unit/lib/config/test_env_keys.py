"""Set invariant tests for the env_keys module."""

from __future__ import annotations

from lib.config.env_keys import (
    ANTHROPIC_ENV_KEYS,
    OTHER_PROVIDER_ENV_KEYS,
    PROVIDER_SECRET_KEYS,
    is_provider_env_key,
)


def test_provider_secret_keys_is_subset_of_all_provider_keys():
    """The secret key set must be within the union of the "other provider env" sets (guards against omissions)."""
    for k in PROVIDER_SECRET_KEYS:
        if k == "ANTHROPIC_API_KEY":
            assert k in ANTHROPIC_ENV_KEYS
        else:
            assert k in OTHER_PROVIDER_ENV_KEYS, f"密钥 {k} 必须出现在 OTHER_PROVIDER_ENV_KEYS 中"


def test_openai_api_key_in_secret_lists():
    """OpenAI is a built-in provider whose SDK falls back to reading OPENAI_API_KEY when api_key is not given,
    so this key must be on the fail-fast list. OPENAI_API_KEY is pinned explicitly as a regression guard:
    if it is accidentally removed from PROVIDER_SECRET_KEYS this assertion fails directly, whereas the parametrized startup assertion
    test would only silently shrink its coverage. Its presence in OTHER_PROVIDER_ENV_KEYS is guaranteed by the subset invariant above.
    """
    assert "OPENAI_API_KEY" in PROVIDER_SECRET_KEYS


def test_openai_nonsecret_env_fallbacks_in_override_list():
    """Non-secret env knobs the OpenAI SDK falls back to reading when the client is not given a value explicitly (base_url /
    org / project / custom headers) are not on the fail-fast secret list, but must be included as a whole group in the
    SDK subprocess env override list: they are not named like secrets, _SECRET_ENV_NAME_PATTERNS cannot catch them,
    so only the static list can strip them.
    """
    for key in ("OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "OPENAI_CUSTOM_HEADERS"):
        assert key in OTHER_PROVIDER_ENV_KEYS, f"{key} 必须出现在 OTHER_PROVIDER_ENV_KEYS 中"
        assert key not in PROVIDER_SECRET_KEYS, f"{key} 非密钥，不应进 fail-fast 名单"


def test_anthropic_keys_complete():
    """ANTHROPIC_ENV_KEYS must cover all ANTHROPIC_* + CLAUDE_CODE_* read by the SDK subprocess."""
    required = {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "CLAUDE_CODE_SUBAGENT_MODEL",
    }
    assert required <= set(ANTHROPIC_ENV_KEYS)


def test_claude_auth_tokens_are_isolated_with_correct_secret_scope():
    """Claude bypass auth tokens must be isolated; only the Anthropic token triggers startup rejection."""
    for key in ("ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        assert key in OTHER_PROVIDER_ENV_KEYS
        assert is_provider_env_key(key)

    assert "ANTHROPIC_AUTH_TOKEN" in PROVIDER_SECRET_KEYS
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in PROVIDER_SECRET_KEYS
