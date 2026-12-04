"""Public API of the text generation service layer."""

from lib.backends.text_backends.base import (
    TEXT_TASK_TIERS,
    VISION_REQUIRED_TASKS,
    ImageInput,
    TextBackend,
    TextCapability,
    TextGenerationRequest,
    TextGenerationResult,
    TextTaskTier,
    TextTaskType,
)
from lib.backends.text_backends.reasoning import UnsupportedReasoningEffortError
from lib.backends.text_backends.registry import create_backend, get_registered_backends, register_backend

__all__ = [
    "TEXT_TASK_TIERS",
    "VISION_REQUIRED_TASKS",
    "ImageInput",
    "TextBackend",
    "TextCapability",
    "TextGenerationRequest",
    "TextGenerationResult",
    "TextTaskTier",
    "TextTaskType",
    "UnsupportedReasoningEffortError",
    "create_backend",
    "get_registered_backends",
    "register_backend",
]

# Backend auto-registration
from lib.backends.providers import PROVIDER_GEMINI
from lib.backends.text_backends.gemini import GeminiTextBackend

register_backend(PROVIDER_GEMINI, GeminiTextBackend)

from lib.backends.providers import PROVIDER_GROK
from lib.backends.text_backends.grok import GrokTextBackend

register_backend(PROVIDER_GROK, GrokTextBackend)

from lib.backends.providers import PROVIDER_OPENAI
from lib.backends.text_backends.openai import OpenAITextBackend

register_backend(PROVIDER_OPENAI, OpenAITextBackend)

from lib.backends.text_backends.openai_responses import OpenAIResponsesTextBackend

# Built-in openai text goes through Responses; named by call channel rather than provider, the provider name is still set by the constructor argument.
register_backend("openai-responses", OpenAIResponsesTextBackend)
