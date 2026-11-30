"""GeminiAudioBackend — Gemini TTS speech synthesis backend (``generateContent`` + ``response_modalities=["AUDIO"]``).

Built-in Gemini (AI Studio / Vertex) and custom providers' ``gemini-tts`` endpoint share this backend. Audio is returned
in ``candidates[0].content.parts[].inline_data``: non-streaming requests to Gemini 3.8 TTS give a complete WAV by
default, earlier TTS models give headerless 16-bit PCM (``audio/L16;codec=pcm;rate=24000``). The latter is wrapped as
WAV using the sample rate and channels declared in the mime, so artifacts on disk are always directly playable and
editable. The schema follows the official docs listed in docs/api-docs/endpoints/gemini-tts.md.
"""

from __future__ import annotations

import json as json_module
import logging
import wave
from pathlib import Path
from typing import TYPE_CHECKING

from lib.backends.audio_backends.base import (
    AudioCapability,
    AudioSynthesisRequest,
    AudioSynthesisResult,
    VoiceOption,
)
from lib.backends.audio_profiles import AudioProfile, endpoint_profile
from lib.backends.gemini_shared import VERTEX_SCOPES, gemini_http_options, resolve_gemini_api_key, with_retry_async
from lib.backends.providers import is_custom_provider
from lib.backends.transport_layer import TransportLayer
from lib.config.system_config import resolve_vertex_credentials_path
from lib.config.url_utils import normalize_base_url
from lib.infra.async_thread import run_noninterruptible_sync

if TYPE_CHECKING:
    from google.genai.types import GenerateContentResponseUsageMetadata

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-3.8-flash-tts"

_DEFAULT_SAMPLE_RATE = 24000
_PCM_SAMPLE_WIDTH = 2


def _pcm_params(mime_type: str | None) -> tuple[int, int]:
    """Read (sample rate, channel count) from a mime of the form ``audio/L16;codec=pcm;rate=24000``."""
    params: dict[str, str] = {}
    for item in (mime_type or "").split(";")[1:]:
        key, _, value = item.partition("=")
        params[key.strip().lower()] = value.strip()
    rate = int(params.get("rate") or _DEFAULT_SAMPLE_RATE)
    channels = int(params.get("channels") or 1)
    return rate, channels


def _write_audio(data: bytes, mime_type: str | None, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if data[:4] == b"RIFF":
        output_path.write_bytes(data)
        return
    # Only raw PCM can be wrapped as WAV; when a relay returns a compressed format like mp3, forcing a wrapper would only produce noise
    if mime_type and not mime_type.lower().startswith(("audio/l16", "audio/pcm")):
        raise RuntimeError(f"Gemini speech synthesis returned an unsupported audio format: {mime_type}")
    rate, channels = _pcm_params(mime_type)
    with wave.open(str(output_path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(_PCM_SAMPLE_WIDTH)
        wav.setframerate(rate)
        wav.writeframes(data)


class GeminiAudioBackend:
    """Gemini TTS speech synthesis backend, supporting AI Studio and Vertex AI."""

    def __init__(
        self,
        *,
        backend_type: str = "aistudio",
        api_key: str | None = None,
        base_url: str | None = None,
        credentials_path: str | None = None,
        model: str | None = None,
        provider_name: str | None = None,
        transport_layer: TransportLayer | None = None,
    ) -> None:
        from google import genai
        from google.genai import types

        self._types = types
        self._backend_type = backend_type.strip().lower()
        self._model = model or DEFAULT_MODEL
        # When a custom provider connects via gemini-tts, bill with the real provider, consistent with the wrapper's .name
        self._provider_name = provider_name or f"gemini-{self._backend_type}"

        if self._backend_type == "vertex":
            from google.oauth2 import service_account

            credentials_file = Path(credentials_path) if credentials_path else resolve_vertex_credentials_path()
            if credentials_file is None:
                raise ValueError("Vertex AI credentials file not found")
            with open(credentials_file, encoding="utf-8") as f:
                project_id = json_module.load(f).get("project_id")
            credentials = service_account.Credentials.from_service_account_file(
                str(credentials_file), scopes=VERTEX_SCOPES
            )
            self._client = genai.Client(vertexai=True, project=project_id, location="global", credentials=credentials)
        else:
            effective_base_url = normalize_base_url(base_url)
            self._client = genai.Client(
                api_key=resolve_gemini_api_key(api_key),
                http_options=gemini_http_options(effective_base_url, transport_layer),
            )

    @property
    def name(self) -> str:
        return self._provider_name

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[AudioCapability]:
        # Don't declare SPEECH_SPEED: Gemini TTS has no speed parameter; speed can only be written into the style instruction, which can't give a reproducible multiplier.
        return {AudioCapability.TEXT_TO_SPEECH}

    def _profile(self) -> AudioProfile:
        return endpoint_profile("gemini-tts", self._model, custom_provider=is_custom_provider(self.name))

    def list_voices(self) -> list[VoiceOption]:
        return list(self._profile().voices)

    async def synthesize(self, request: AudioSynthesisRequest) -> AudioSynthesisResult:
        self._profile().validate(request.voice, None)
        if request.speed is not None:
            logger.debug("Gemini TTS does not support the speed parameter speed=%s, ignored", request.speed)
        # language_type is not sent: Gemini TTS detects the language from the input text automatically.
        # The billed call is separate from writing to disk: retries only wrap the API call, and a disk write failure never reruns the synthesis request that would bill again.
        data, mime_type, usage = await self._request_speech(request)
        await run_noninterruptible_sync(_write_audio, data, mime_type, request.output_path)

        logger.info("Gemini speech synthesis done: %s", request.output_path)
        return AudioSynthesisResult(
            provider=self._provider_name,
            model=self._model,
            text=request.text,
            output_path=request.output_path,
            input_tokens=usage.prompt_token_count if usage is not None else None,
            audio_output_tokens=usage.candidates_token_count if usage is not None else None,
        )

    @with_retry_async()
    async def _request_speech(
        self, request: AudioSynthesisRequest
    ) -> tuple[bytes, str | None, GenerateContentResponseUsageMetadata | None]:
        """Submit the synthesis request (billed stage), returning the audio bytes, mime and this call's usage."""
        types = self._types
        # prebuilt_voice_config is accepted by both old and new TTS models; voice_config.voice added in 3.8 isn't recognized by old models
        config = types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=request.voice),
                )
            ),
        )
        logger.info(
            "Calling %s speech synthesis API model=%s voice=%s chars=%d",
            self.name,
            self._model,
            request.voice,
            len(request.text),
        )
        response = await self._client.aio.models.generate_content(
            model=self._model, contents=request.text, config=config
        )
        for candidate in response.candidates or []:
            for part in (candidate.content.parts if candidate.content else None) or []:
                if part.inline_data is not None and part.inline_data.data:
                    return part.inline_data.data, part.inline_data.mime_type, response.usage_metadata
        # Synthesis is already billed on the provider side; retrying would bill again, so fail directly and let the task layer handle it
        raise RuntimeError("Gemini speech synthesis returned no audio")
