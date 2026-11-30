"""Central list of provider / AUTH related environment variable keys.

Single source of truth — any code dealing with os.environ name lists imports from here.
"""

from __future__ import annotations

ANTHROPIC_ENV_KEYS: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)

# —— Other provider env keys (overridden with empty values in options.env as a safeguard) ——
OTHER_PROVIDER_ENV_KEYS: tuple[str, ...] = (
    # The Claude CLI / SDK reads these side-channel auth variables first. They are not part of ArcReel's
    # provider credential model, but must be explicitly blanked in Agent sessions to avoid inheriting the host environment.
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ARK_API_KEY",
    "XAI_API_KEY",
    "GEMINI_API_KEY",
    "VIDU_API_KEY",
    "DASHSCOPE_API_KEY",
    "MINIMAX_API_KEY",
    "AGNES_API_KEY",
    "OPENAI_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    # Env knobs the OpenAI SDK falls back to when the client is not given a value explicitly (not named like secrets, so
    # _SECRET_ENV_NAME_PATTERNS substring matching does not catch them). The whole group is put on the override list,
    # to keep them from leaking via fork into SDK / Bash subprocesses.
    "OPENAI_BASE_URL",
    "OPENAI_ORG_ID",
    "OPENAI_PROJECT_ID",
    "OPENAI_CUSTOM_HEADERS",
    "GEMINI_BASE_URL",
    "GEMINI_IMAGE_MODEL",
    "GEMINI_VIDEO_MODEL",
    "GEMINI_IMAGE_BACKEND",
    "GEMINI_VIDEO_BACKEND",
    "VERTEX_GCS_BUCKET",
    "FILE_SERVICE_BASE_URL",
    "DEFAULT_VIDEO_PROVIDER",
)

PROVIDER_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ARK_API_KEY",
        "XAI_API_KEY",
        "GEMINI_API_KEY",
        "VIDU_API_KEY",
        "DASHSCOPE_API_KEY",
        "MINIMAX_API_KEY",
        "AGNES_API_KEY",
        "OPENAI_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
    }
)


def is_provider_env_key(name: str) -> bool:
    """Whether the given env key is provider-related."""
    return name in ANTHROPIC_ENV_KEYS or name in OTHER_PROVIDER_ENV_KEYS
