"""OpenAITextBackend — OpenAI text generation backend. / OpenAITextBackend — OpenAI 文本生成后端。"""

from __future__ import annotations

import asyncio
import logging

from openai import AsyncOpenAI, BadRequestError

from lib.backends.openai_shared import OPENAI_RETRYABLE_ERRORS, create_openai_client
from lib.backends.providers import PROVIDER_DASHSCOPE, PROVIDER_OPENAI
from lib.backends.text_backends.base import (
    TextCapability,
    TextGenerationRequest,
    TextGenerationResult,
    TokenParam,
    chat_completion_result,
    check_truncation,
    merge_billed_usage,
    resolve_schema,
    strip_leading_think_block,
    structured_fallback_reason,
    truncate_for_log,
)
from lib.backends.transport_layer import TransportLayer
from lib.config.url_utils import is_official_openai_base_url
from lib.infra.logging_utils import format_kwargs_for_log
from lib.infra.retry import with_retry_async

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gpt-5.4-mini"


class OpenAITextBackend:
    """OpenAI text generation backend, supporting the Chat Completions API. / OpenAI 文本生成后端，支持 Chat Completions API。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        transport_layer: TransportLayer | None = None,
        provider_name: str = PROVIDER_OPENAI,
    ):
        # Disable the SDK's built-in retries; this layer's generate() manages the retry strategy / 禁用 SDK 内置重试，由本层 generate() 统一管理重试策略
        self._client = create_openai_client(
            api_key=api_key, base_url=base_url, max_retries=0, transport_layer=transport_layer
        )
        self._model = model or DEFAULT_MODEL
        # Providers reusing the OpenAI-compatible protocol (e.g. dashscope) must bill under the real provider,
        # otherwise the billing lookup would hit OpenAI's USD rates instead of their own pricing.
        # 复用 OpenAI 兼容协议的 provider（如 dashscope）须用真实 provider 记账，
        # 否则计费查表会命中 OpenAI 的 USD 费率而非自身定价。
        self._provider_name = provider_name
        # The official endpoint has deprecated max_tokens (reasoning models reject it outright), so use max_completion_tokens;
        # third-party compatible endpoints (custom providers, dashscope etc.) are not guaranteed to support the new parameter, so conservatively keep max_tokens
        # 官方端点已弃用 max_tokens（推理模型直接拒绝），用 max_completion_tokens；
        # 第三方兼容端点（自定义供应商、dashscope 等）不保证支持新参数，保守沿用 max_tokens
        self._max_tokens_param: TokenParam = (
            "max_completion_tokens" if is_official_openai_base_url(base_url) else "max_tokens"
        )
        self._capabilities: set[TextCapability] = self._resolve_capabilities()

    def _resolve_capabilities(self) -> set[TextCapability]:
        """Official OpenAI and custom providers keep fixed capabilities; DashScope is decided by the registry declaration.

        官方 OpenAI 与自定义 provider 保持固定能力；DashScope 按注册表声明判定。"""
        base = {TextCapability.TEXT_GENERATION, TextCapability.VISION}
        if self._provider_name != PROVIDER_DASHSCOPE:
            base.add(TextCapability.STRUCTURED_OUTPUT)
            return base

        from lib.catalog import query as catalog

        model_info = catalog.get_model(self._provider_name, self._model)
        if model_info and TextCapability.STRUCTURED_OUTPUT in model_info.capabilities:
            base.add(TextCapability.STRUCTURED_OUTPUT)
        return base

    @property
    def name(self) -> str:
        return self._provider_name

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[TextCapability]:
        return self._capabilities

    async def generate(self, request: TextGenerationRequest) -> TextGenerationResult:
        """Generate a text reply.

        This method has no retry decorator: transient error retries happen in the :meth:`_generate_native` and
        :func:`_instructor_fallback` layers respectively. If re-validation/fallback were also inside the retry scope, a
        failed fallback attempt would also replay the already successful native call (multiplied retries), and fallback
        exception messages contain model-side dynamic text that could accidentally match the retry check's string patterns.

        生成文本回复。

        本方法不带重试装饰器：瞬态错误重试分别在 :meth:`_generate_native` 与
        :func:`_instructor_fallback` 层完成。若把复验/降级也包进重试范围，降级尝试的
        失败会连带重放已成功的原生调用（重试叠乘），且降级异常消息含模型侧动态文本，
        可能误中重试判定的字符串模式。
        """
        # Requests with images need to read local images and encode data URIs; build them in a thread to avoid blocking the event loop
        # 带图请求要读本地图片编码 data URI，放线程里构建，避免阻塞事件循环
        messages = await asyncio.to_thread(_build_messages, request)
        if request.response_schema and TextCapability.STRUCTURED_OUTPUT not in self._capabilities:
            logger.info(
                "%s/%s declares no native structured output, going straight to Instructor",
                self._provider_name, self._model,
            )
            return await _instructor_fallback(
                self._client,
                self._model,
                request,
                messages,
                provider=self._provider_name,
                token_param=self._max_tokens_param,
            )

        native = await self._generate_native(request, messages)
        if native is None:
            # The native response_format channel is incompatible (schema error); structured output falls back as a whole
            # 原生 response_format 通道不兼容（schema 错误），结构化输出整体降级
            return await _instructor_fallback(
                self._client,
                self._model,
                request,
                messages,
                provider=self._provider_name,
                token_param=self._max_tokens_param,
            )

        if request.response_schema:
            fallback_reason = structured_fallback_reason(native.text, request.response_schema)
            if fallback_reason:
                logger.warning(
                    "Native response_format %s, falling back to the validated Instructor path; raw model output: %s",
                    fallback_reason,
                    truncate_for_log(native.text),
                )
                result = await _instructor_fallback(
                    self._client,
                    self._model,
                    request,
                    messages,
                    provider=self._provider_name,
                    token_param=self._max_tokens_param,
                )
                # This native 200 call has already been billed by the proxy; merge its tokens into the fallback result.
                # 这次原生 200 调用已被代理计费，把它的 token 并入降级结果。
                merge_billed_usage(result, native)
                return result

        return native

    @with_retry_async(max_attempts=4, backoff_seconds=(2, 4, 8), retryable_errors=OPENAI_RETRYABLE_ERRORS)
    async def _generate_native(
        self, request: TextGenerationRequest, messages: list[dict]
    ) -> TextGenerationResult | None:
        """A single native call: build kwargs, send the request, parse and warn on truncation, with transient error retries.

        On schema incompatibility it returns ``None`` (fallback signal) instead of raising: proxies may wrap upstream schema
        errors in status codes such as 429, and as an exception passing through the retry decorator it would be misjudged
        as transient by the string patterns and retried for nothing.

        单次原生调用：构造 kwargs、发请求、解析与截断告警，瞬态错误重试。

        schema 不兼容时返回 ``None``（降级信号）而不抛异常：代理可能把上游 schema 错误
        包装成 429 等状态码，若以异常形式穿过重试装饰器，会被字符串模式误判为瞬态错误
        白白重试。
        """
        kwargs: dict = {"model": self._model, "messages": messages}
        if request.max_output_tokens is not None:
            kwargs[self._max_tokens_param] = request.max_output_tokens

        if request.response_schema:
            schema = resolve_schema(request.response_schema)
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "response",
                    "strict": True,
                    "schema": schema,
                },
            }

        logger.info("Calling %s text SDK kwargs=%s", self.name, format_kwargs_for_log(kwargs))
        try:
            response = await self._client.chat.completions.create(**kwargs)
        except Exception as exc:
            if request.response_schema and _is_schema_error(exc):
                logger.warning(
                    "Native response_format failed (%s), falling back to the Instructor path",
                    exc,
                )
                return None
            raise

        usage = response.usage
        choice = response.choices[0]
        output_tokens = usage.completion_tokens if usage else None
        raw_text = choice.message.content or ""
        # Thinking models embed the thinking block at the start of content by default, with the body (JSON for structured
        # output) after it; re-validation and the return value look only at the body; the thinking block is not in the result.
        # 思考模型默认把思考块内嵌在 content 开头，正文（结构化输出即 JSON）跟在其后；
        # 复验与返回都只看正文，思考块不进结果。
        text = strip_leading_think_block(raw_text)
        if text != raw_text:
            logger.info(
                "%s/%s output starts with a thinking block, stripped (%d characters)",
                self._provider_name,
                self._model,
                len(raw_text) - len(text),
            )

        truncated = check_truncation(
            getattr(choice, "finish_reason", None),
            provider=self._provider_name,
            model=self._model,
            output_tokens=output_tokens,
            structured=bool(request.response_schema),
        )
        return chat_completion_result(
            text=text, provider=self._provider_name, model=self._model, usage=usage, truncated=truncated
        )


def _build_messages(request: TextGenerationRequest) -> list[dict]:
    """Convert a TextGenerationRequest to the OpenAI messages format. / 将 TextGenerationRequest 转为 OpenAI messages 格式。"""
    messages: list[dict] = []

    if request.system_prompt:
        messages.append({"role": "system", "content": request.system_prompt})

    # Build the user message / 构建 user message
    if request.images:
        from lib.backends.image_backends.base import image_to_base64_data_uri

        content: list[dict] = []
        for img in request.images:
            if img.path:
                data_uri = image_to_base64_data_uri(img.path)
                content.append({"type": "image_url", "image_url": {"url": data_uri}})
            elif img.url:
                content.append({"type": "image_url", "image_url": {"url": img.url}})
        content.append({"type": "text", "text": request.prompt})
        messages.append({"role": "user", "content": content})
    else:
        messages.append({"role": "user", "content": request.prompt})

    return messages


_SCHEMA_ERROR_KEYWORDS = (
    "response_schema",
    "json_schema",
    "Unknown name",
    "Cannot find field",
    "Invalid JSON payload",
)


def _is_schema_error(exc: BaseException) -> bool:
    """Determine whether the exception is caused by JSON Schema incompatibility.

    Besides the standard 400 BadRequestError, some OpenAI-compatible proxies (such as the Gemini
    compatible endpoint) wrap upstream schema errors in other status codes (such as 429),
    so the error message is also checked for schema-related keywords.

    判断异常是否为 JSON Schema 不兼容导致的错误。

    除了标准的 400 BadRequestError，一些 OpenAI 兼容代理（如 Gemini
    兼容端点）会将上游 schema 错误包装成其他状态码（如 429），
    因此也检查错误信息中是否包含 schema 相关关键字。
    """
    if isinstance(exc, BadRequestError):
        return True
    # Proxies may wrap upstream schema errors in non-400 status codes / 代理可能把上游 schema 错误包装成非 400 状态码
    error_str = str(exc)
    return any(kw in error_str for kw in _SCHEMA_ERROR_KEYWORDS)


@with_retry_async(max_attempts=4, backoff_seconds=(2, 4, 8), retryable_errors=OPENAI_RETRYABLE_ERRORS)
async def _instructor_fallback(
    client: AsyncOpenAI,
    model: str,
    request: TextGenerationRequest,
    messages: list[dict],
    *,
    provider: str = PROVIDER_OPENAI,
    token_param: TokenParam = "max_tokens",
) -> TextGenerationResult:
    """Instructor fallback: the alternative path when native response_format is unavailable.

    instructor_fallback_async does no transient retries itself, so a retry layer with the same config as the native
    call is added here; it only covers the fallback itself, and a failure does not replay the already successful native call.

    Instructor 降级：当原生 response_format 不可用时的备选路径。

    instructor_fallback_async 自身不做瞬态重试，这里补一层与原生调用同配置的重试；
    范围仅覆盖降级自身，失败不会重放已成功的原生调用。
    """
    from lib.backends.text_backends.instructor_support import instructor_fallback_async

    return await instructor_fallback_async(
        client=client,
        model=model,
        messages=messages,
        response_schema=request.response_schema,
        provider=provider,
        max_tokens=request.max_output_tokens,
        token_param=token_param,
    )
