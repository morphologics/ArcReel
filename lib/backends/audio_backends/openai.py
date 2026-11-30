"""OpenAIAudioBackend — OpenAI-compatible speech synthesis backend (synchronous ``/v1/audio/speech``).

The request body carries ``model`` / ``input`` / ``voice`` (required) and optional ``response_format`` / ``speed``; the
response returns the audio bytes directly (no second download step). Schema verified against the official OpenAI API
reference. Mainly serves the custom provider path: any OpenAI-compatible TTS (Fish Audio, self-hosted shims, relays) is
connected via the ``openai-tts`` endpoint wrapped as ``CustomAudioBackend``.
"""

from __future__ import annotations

import logging
from pathlib import Path

from lib.backends.artifact_download_guard import AUDIO_ARTIFACT_MAX_BYTES, read_body_capped
from lib.backends.audio_backends.base import (
    AudioCapability,
    AudioSynthesisRequest,
    AudioSynthesisResult,
    VoiceOption,
)
from lib.backends.audio_profiles import AudioProfile, endpoint_profile
from lib.backends.openai_shared import OPENAI_RETRYABLE_ERRORS, create_openai_client
from lib.backends.providers import PROVIDER_OPENAI
from lib.backends.transport_layer import TransportLayer
from lib.config.url_utils import is_official_openai_base_url
from lib.infra.async_thread import run_noninterruptible_sync
from lib.infra.retry import with_retry_async

logger = logging.getLogger(__name__)

# Output formats supported by /v1/audio/speech (official schema), used to pick response_format by on-disk extension.
_SUPPORTED_RESPONSE_FORMATS = frozenset({"mp3", "opus", "aac", "flac", "wav", "pcm"})
_FALLBACK_RESPONSE_FORMAT = "wav"


def _response_format_for(output_path: Path) -> str:
    """Pick the output format by on-disk extension so file content matches the extension (resource paths use .wav by convention)."""
    suffix = output_path.suffix.lstrip(".").lower()
    return suffix if suffix in _SUPPORTED_RESPONSE_FORMATS else _FALLBACK_RESPONSE_FORMAT


class OpenAIAudioBackend:
    """OpenAI-compatible speech synthesis backend (synchronous ``/v1/audio/speech``)."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        transport_layer: TransportLayer | None = None,
        model: str,
        provider_name: str = PROVIDER_OPENAI,
    ) -> None:
        # Disable the SDK's built-in retries; this layer's synthesize() manages the retry policy uniformly
        self._client = create_openai_client(
            api_key=api_key, base_url=base_url, max_retries=0, transport_layer=transport_layer
        )
        self._official_host = is_official_openai_base_url(base_url)
        self._model = model
        # Providers reusing the OpenAI-compatible protocol (the custom provider wrapper overrides name) must bill with the real provider
        self._provider_name = provider_name

    @property
    def name(self) -> str:
        return self._provider_name

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[AudioCapability]:
        return {AudioCapability.TEXT_TO_SPEECH, AudioCapability.SPEECH_SPEED}

    def _profile(self) -> AudioProfile:
        return endpoint_profile("openai-tts", self._model, official_host=self._official_host)

    def list_voices(self) -> list[VoiceOption]:
        return list(self._profile().voices)

    async def synthesize(self, request: AudioSynthesisRequest) -> AudioSynthesisResult:
        self._profile().validate(request.voice, request.speed)
        # language_type is a DashScope-specific field; /v1/audio/speech has no matching parameter (language follows the input text), so it isn't sent.
        # The billed call is separate from writing to disk: retries only wrap the API call, and a transient disk write failure never reruns the synthesis request that would bill again.
        audio_bytes = await self._request_speech(request)
        await run_noninterruptible_sync(request.output_path.write_bytes, audio_bytes)

        logger.info("OpenAI-compatible speech synthesis done: %s", request.output_path)

        return AudioSynthesisResult(
            provider=self._provider_name,
            model=self._model,
            text=request.text,
            output_path=request.output_path,
        )

    @with_retry_async(retryable_errors=OPENAI_RETRYABLE_ERRORS)
    async def _request_speech(self, request: AudioSynthesisRequest) -> bytes:
        """Submit the synthesis request (billed stage), returning the audio bytes."""
        kwargs: dict = {
            "model": self._model,
            "input": request.text,
            "voice": request.voice,
            "response_format": _response_format_for(request.output_path),
        }
        if request.speed is not None:
            kwargs["speed"] = request.speed

        logger.info(
            "calling %s speech synthesis API model=%s voice=%s format=%s chars=%d",
            self.name,
            self._model,
            request.voice,
            kwargs["response_format"],
            len(request.text),
        )
        async with self._client.audio.speech.with_streaming_response.create(**kwargs) as response:
            content = await read_body_capped(response.http_response, max_bytes=AUDIO_ARTIFACT_MAX_BYTES)
        if not content:
            # A lenient shim may return 200 + empty body; don't write a 0-byte file or count it as success. This synthesis already happened on the provider side,
            # and retrying would bill again, so raise directly and let the task layer fail it (regeneration is cheap).
            raise RuntimeError("OpenAI-compatible speech synthesis returned an empty response body")
        return content
