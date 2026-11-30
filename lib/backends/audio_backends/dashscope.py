"""DashScopeAudioBackend — 阿里百炼 Qwen3-TTS 语音合成后端（同步）。

走原生 multimodal-generation/generation 同步端点：请求体 ``input`` 直接携带
``text`` / ``voice`` / ``language_type``（区别于图像的 messages 结构），响应在
``output.audio.url`` 给出 wav 文件 URL（24kHz，24h 有效），再 HTTP GET 下载字节落盘。
TTS 同步调用不带 X-DashScope-Async 头（该头仅图像/视频异步两步式使用）。
schema 依据 docs/api-docs/providers/dashscope.md 所列一手官方文档。

百炼的其他同步语音合成端点（如 SpeechSynthesizer，见 ``dashscope_speech_synthesizer``）沿用同一套
「计费 POST 取 URL → 独立重试下载」流程，子类只换请求路径、请求体、音色表与用量解析。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import httpx

from lib.backends.artifact_download_guard import (
    AUDIO_ARTIFACT_MAX_BYTES,
    artifact_http_client,
    buffered_error_response,
    read_body_capped,
)
from lib.backends.audio_backends.base import (
    AudioCapability,
    AudioSynthesisRequest,
    AudioSynthesisResult,
    VoiceOption,
)
from lib.backends.audio_profiles import endpoint_profile
from lib.backends.backend_runtime import (
    should_retry_signed_download,
    should_retry_submit,
    submit_post,
    with_artifact_retry,
)
from lib.backends.dashscope_shared import (
    dashscope_headers,
    dashscope_native_base_url,
    extract_audio_url,
    resolve_dashscope_api_key,
    safe_body_for_log,
)
from lib.backends.providers import PROVIDER_DASHSCOPE
from lib.backends.transport_layer import TransportLayer
from lib.infra.async_thread import run_noninterruptible_sync
from lib.infra.logging_utils import format_kwargs_for_log
from lib.infra.retry import with_retry_async
from lib.speech.wav import normalize_wav_header

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "qwen3-tts-flash"

_TTS_ENDPOINT = "/services/aigc/multimodal-generation/generation"


class _EmptyDownloadError(RuntimeError):
    """200 but empty response body (transient proxy/CDN anomaly), treated as transient to trigger a download retry."""


def _write_audio(output_path: Path, content: bytes) -> None:
    output_path.write_bytes(normalize_wav_header(content))


class DashScopeAudioBackend:
    """Alibaba Bailian speech synthesis backend (synchronous multimodal endpoint)."""

    _endpoint_path = _TTS_ENDPOINT

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        http_timeout: float = 60.0,
        transport_layer: TransportLayer | None = None,
    ) -> None:
        self._api_key = resolve_dashscope_api_key(api_key)
        self._base_url = dashscope_native_base_url(base_url)
        self._model = model or DEFAULT_MODEL
        self._http_timeout = http_timeout
        self._transport_layer = transport_layer

    @property
    def name(self) -> str:
        return PROVIDER_DASHSCOPE

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[AudioCapability]:
        return {AudioCapability.TEXT_TO_SPEECH}

    def list_voices(self) -> list[VoiceOption]:
        return list(endpoint_profile("dashscope-tts", self._model).voices)

    def _synthesis_input(self, request: AudioSynthesisRequest) -> dict[str, Any]:
        """请求体 ``input`` 段。multimodal 端点只收文本、音色与语种。"""
        endpoint_profile("dashscope-tts", self._model).validate(request.voice, None)
        if request.speed is not None:
            # Synchronous qwen3-tts-flash doesn't support speech_rate (only the realtime WebSocket version does); ignored.
            logger.debug("DashScope sync TTS does not support the speed parameter speed=%s, ignored", request.speed)
        return {
            "text": request.text,
            "voice": request.voice,
            "language_type": request.language_type,
        }

    def _usage_tokens(self, response: dict[str, Any]) -> tuple[int | None, int | None]:
        """从合成响应取 (输入 token, 输出音频 token)。qwen3-tts 按字符计价，不报 token。"""
        return None, None

    async def synthesize(self, request: AudioSynthesisRequest) -> AudioSynthesisResult:
        response = await self._request_synthesis(request)
        input_tokens, audio_output_tokens = self._usage_tokens(response)
        await self._download_audio(extract_audio_url(response), request.output_path)

        logger.info("DashScope speech synthesis done: %s", request.output_path)

        return AudioSynthesisResult(
            provider=PROVIDER_DASHSCOPE,
            model=self._model,
            text=request.text,
            output_path=request.output_path,
            input_tokens=input_tokens,
            audio_output_tokens=audio_output_tokens,
        )

    @with_retry_async(retry_if=should_retry_submit)
    async def _request_synthesis(self, request: AudioSynthesisRequest) -> dict[str, Any]:
        """提交合成请求（计费段），返回响应体；响应缺 output.audio.url 时在此抛错。"""
        payload = {"model": self._model, "input": self._synthesis_input(request)}
        # safe_body_for_log only outputs the model + parameters allowlist and doesn't read input.text,
        # so synthesis text never goes into logs (the CodeQL clear-text-logging alert here is a false positive).
        logger.info(
            "calling %s speech synthesis API model=%s voice=%s language=%s chars=%d body=%s",
            self.name,
            self._model,
            request.voice,
            request.language_type,
            len(request.text),
            format_kwargs_for_log(safe_body_for_log(payload)),
        )
        async with artifact_http_client(timeout=self._http_timeout, transport_layer=self._transport_layer) as client:
            # Synthesis is a non-idempotent "billed" POST: submit_post turns ambiguous transport errors (request may have arrived but the response was lost
            # in transit) into a terminal AmbiguousSubmitError to avoid double billing; >=400 logs the body + raises HTTPStatusError
            # (keeping status_code), for should_retry_submit to route by status code -- 4xx fail-fast, 5xx/429 retried.
            resp = await submit_post(
                lambda: client.post(
                    f"{self._base_url}{self._endpoint_path}",
                    json=payload,
                    headers=dashscope_headers(self._api_key),
                ),
                provider=PROVIDER_DASHSCOPE,
                include_provider_reason=False,
            )
            body = resp.json()
            extract_audio_url(body)
            return body

    async def _download_audio(self, url: str, output_path: Path) -> None:
        """Download the synthesized audio (non-billed stage), using the shared artifact download budget.

        The download is an idempotent GET: HTTPStatusError is gated by status_code (``should_retry_signed_download``; 4xx on a
        pre-signed URL are deterministic errors and always fail fast), 5xx/transport/network errors are retried, business
        errors fail fast; 200-with-empty-body (``_EmptyDownloadError``) is transient and retried separately.
        """
        content = await with_artifact_retry(
            lambda: self._fetch_audio(url),
            label="DashScope audio",
            retry_if=lambda e: isinstance(e, _EmptyDownloadError) or should_retry_signed_download(e),
        )
        await run_noninterruptible_sync(_write_audio, output_path, content)

    async def _fetch_audio(self, url: str) -> bytes:
        # Logs and exceptions only carry the URL without query: pre-signed parameters are equivalent to download credentials while valid
        safe_url = url.split("?", 1)[0]
        async with (
            artifact_http_client(timeout=self._http_timeout, transport_layer=self._transport_layer) as client,
            client.stream("GET", url) as resp,
        ):
            if resp.status_code >= 400:
                logger.warning("DashScope audio download returned %s: %s", resp.status_code, safe_url)
                # Don't use raise_for_status: the exception text it produces carries the full pre-signed URL;
                # constructing it manually keeps the exception type and .response.status_code, with the message only carrying the redacted URL.
                raise httpx.HTTPStatusError(
                    f"DashScope audio download returned {resp.status_code}: {safe_url}",
                    request=resp.request,
                    response=await buffered_error_response(resp),
                )
            content = await read_body_capped(resp, max_bytes=AUDIO_ARTIFACT_MAX_BYTES)
        if not content:
            raise _EmptyDownloadError(f"DashScope audio download returned empty content: {safe_url}")
        return content
