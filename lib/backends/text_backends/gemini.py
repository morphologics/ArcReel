"""Gemini text generation backend."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import cast

import httpx
from google import genai
from google.genai import types
from google.genai.errors import ClientError
from PIL import Image

from arcreel_catalog_core import ReasoningEffort
from lib.config.url_utils import normalize_base_url
from lib.infra.async_thread import run_sync_transaction

from ..gemini_shared import VERTEX_SCOPES
from ..providers import PROVIDER_GEMINI
from ..transport_layer import TransportLayer, layer_async_client
from .base import (
    RequestTokens,
    TextCapability,
    TextGenerationRequest,
    TextGenerationResult,
    check_truncation,
    resolve_schema,
)
from .reasoning import encode_gemini_thinking_config, validate_reasoning_effort
from .streaming import CONNECT_TIMEOUT, NativeSchemaRejected, TextDelta, execute_stream, is_native_schema_rejection

DEFAULT_MODEL = "gemini-3.8-flash"

# The values of these keywords are "name → sub-schema maps": their keys are property/definition names, not schema keywords.
# When recursing, each value is a sub-schema (a key might happen to be called ``const`` and must not be recognized as the keyword).
_SUBSCHEMA_MAP_KEYS = frozenset({"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"})
# The values of these keywords are "instance data", not sub-schemas: do not recurse into them (content that happens to be called ``const`` is data).
_INSTANCE_KEYWORDS = frozenset({"const", "enum", "default", "examples"})
# Schema keywords not recognized by the Gemini Developer API's ``responseSchema``: stripped when they appear as keywords.
_UNSUPPORTED_KEYWORDS = frozenset({"additionalProperties"})


def _const_to_enum(node: object, *, in_subschema_map: bool = False) -> object:
    """Normalize the schema into a form the ``responseSchema`` channel can express.

    Three normalization steps (done in the same position-aware traversal):
    1. Scalar-valued ``const: X`` → ``enum: [X]`` (semantically equivalent). Single-value ``Literal`` renders as
       ``const`` in ``model_json_schema()``, while ``types.Schema`` has no ``const`` field.
    2. ``enum`` with non-string members → string enum + ``type: string``. ``types.Schema``'s ``enum`` only supports
       strings (per the proto definition); after the integer duration enum ``[4,6,8]`` becomes ``["4","6","8"]``,
       constrained decoding to the exact set still holds; the mechanical coercion in ``_duration_literal`` on the
       parsing side restores int.
    3. Strip the schema keyword ``additionalProperties``. For strict models (``extra="forbid"``),
       ``model_json_schema()`` puts ``additionalProperties: false`` on every object level; google-genai sends falsy
       values as ``additional_properties`` as is, and the Gemini Developer API's ``responseSchema`` does not recognize
       that field and returns 400 INVALID_ARGUMENT directly. Constrained decoding never generates properties outside the
       schema anyway, so stripping loses no constraint, and downstream still re-validates with the strict Pydantic model.

    ``const`` can appear in three kinds of positions that must be treated differently (the irreducible minimal state
    machine for correctness):
    - **schema keyword**: normalize (scalars only, matching the only const form in this repo, the single-value duration
      Literal); ``additionalProperties`` is likewise stripped only in this position;
    - **field name** (keys of maps under ``_SUBSCHEMA_MAP_KEYS``): the current dict's keys are names and their values are
      still sub-schemas; keep recursing as schema (real consts inside are normalized as usual; fields named
      ``additionalProperties`` are kept);
    - **instance data** (values of ``_INSTANCE_KEYWORDS``): kept as is, not recursed into.
    """
    if isinstance(node, list):
        return [_const_to_enum(item) for item in node]
    if not isinstance(node, dict):
        return node
    if in_subschema_map:
        return {k: _const_to_enum(v) for k, v in node.items()}
    out: dict = {}
    for k, v in node.items():
        if k in _UNSUPPORTED_KEYWORDS:
            continue
        if k in _INSTANCE_KEYWORDS:
            out[k] = v
        else:
            out[k] = _const_to_enum(v, in_subschema_map=k in _SUBSCHEMA_MAP_KEYS)
    if "const" in out and (out["const"] is None or isinstance(out["const"], (str, int, float, bool))):
        out["enum"] = [out.pop("const")]
    if "enum" in out and isinstance(out["enum"], list) and any(not isinstance(x, str) for x in out["enum"]):
        out["enum"] = [str(x) for x in out["enum"]]
        out["type"] = "string"
    return out


def _to_response_schema(schema: dict | type) -> dict:
    """Convert response_schema uniformly into a dict consumable by Gemini ``response_schema`` (``types.Schema``).

    Gemini has two structured output channels: ``response_schema`` (wire field ``responseSchema``, an OpenAPI subset,
    available for a long time, generally passed through by proxy gateways to the real upstream for constrained decoding)
    and ``response_json_schema`` (wire field ``responseJsonSchema``, newer; most proxy gateways' request parsing
    structs do not recognize it and silently drop it; after that the upstream generates freely in schema-less JSON
    mode and all enum/required constraints are lost, reproduced widely in production). Always use the former: first
    ``resolve_schema`` inlines ``$ref``, then ``_const_to_enum`` normalizes ``const`` and non-string ``enum`` into string
    enums that ``types.Schema`` can express, and strips ``additionalProperties``.
    """
    normalized = _const_to_enum(resolve_schema(schema))
    assert isinstance(normalized, dict)
    return normalized


class GeminiTextBackend:
    """Gemini text generation backend, supporting both AI Studio and Vertex AI modes."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        backend: str = "aistudio",
        base_url: str | None = None,
        gcs_bucket: str | None = None,
        credentials_path: str | None = None,
        transport_layer: TransportLayer | None = None,
    ):
        self._model = model or DEFAULT_MODEL
        raw_backend = backend or "aistudio"
        self._backend = str(raw_backend).strip().lower() or "aistudio"

        self._transport_layer = transport_layer
        self._base_url = None
        if self._backend == "vertex":
            import json as json_module

            from google.oauth2 import service_account

            from lib.config.system_config import resolve_vertex_credentials_path

            credentials_file = Path(credentials_path) if credentials_path else resolve_vertex_credentials_path()
            if credentials_file is None:
                raise ValueError("Vertex AI credentials file not found\nPut the service account JSON file in the vertex_keys/ directory")

            with open(credentials_file, encoding="utf-8") as f:
                creds_data = json_module.load(f)
            project_id = creds_data.get("project_id")

            if not project_id:
                raise ValueError(f"project_id not found in credentials file {credentials_file}")

            credentials = service_account.Credentials.from_service_account_file(
                str(credentials_file), scopes=VERTEX_SCOPES
            )

            self._make_client = partial(
                genai.Client,
                vertexai=True,
                project=project_id,
                location="global",
                credentials=credentials,
            )
        else:
            if not api_key:
                raise ValueError("Gemini API Key not provided (an API Key is required for AI Studio mode).")
            self._base_url = normalize_base_url(base_url)
            self._make_client = partial(genai.Client, api_key=api_key)

    @property
    def name(self) -> str:
        return PROVIDER_GEMINI

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[TextCapability]:
        return {
            TextCapability.TEXT_GENERATION,
            TextCapability.STRUCTURED_OUTPUT,
            TextCapability.VISION,
        }

    def _build_config(
        self,
        response_schema: dict | type | None,
        system_prompt: str | None,
        max_output_tokens: int | None = None,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> genai.types.GenerateContentConfigDict:
        """Build the config dict for generate_content."""
        config: genai.types.GenerateContentConfigDict = {}
        if response_schema:
            config["response_mime_type"] = "application/json"
            config["response_schema"] = _to_response_schema(response_schema)
        if system_prompt:
            config["system_instruction"] = system_prompt
        if max_output_tokens is not None:
            config["max_output_tokens"] = max_output_tokens
        if reasoning_effort is not None:
            thinking = encode_gemini_thinking_config(reasoning_effort)
            config["thinking_config"] = (
                types.ThinkingConfigDict(thinking_budget=0)
                if "thinking_budget" in thinking
                else types.ThinkingConfigDict(thinking_level=types.ThinkingLevel(thinking["thinking_level"]))
            )
        return config

    def _build_contents(self, request: TextGenerationRequest) -> types.UserContent:
        parts = []
        with ExitStack() as images:
            for image in request.images or []:
                if image.path is not None:
                    parts.append(images.enter_context(Image.open(image.path)))
                elif image.url is not None:
                    parts.append(image.url)
            parts.append(request.prompt)
            return types.UserContent(parts)

    async def generate(self, request: TextGenerationRequest) -> TextGenerationResult:
        return await execute_stream(
            request, self._stream, provider=self.name, protocol="gemini_generate", model=self.model
        )

    @asynccontextmanager
    async def _session(self) -> AsyncGenerator[genai.client.AsyncClient]:
        timeout = httpx.Timeout(None, connect=CONNECT_TIMEOUT, pool=CONNECT_TIMEOUT)

        async def configure_timeout(wire: httpx.Request) -> None:
            wire.extensions["timeout"] = timeout.as_dict()

        async with AsyncExitStack() as stack:

            async def track_response(response: httpx.Response) -> None:
                stack.push_async_callback(response.aclose)

            def build_http() -> httpx.AsyncClient:
                http = layer_async_client(
                    httpx.AsyncClient(
                        follow_redirects=True,
                        event_hooks={"request": [configure_timeout], "response": [track_response]},
                    ),
                    self._transport_layer,
                )
                stack.push_async_callback(http.aclose)
                return http

            http = await run_sync_transaction(build_http)
            await stack.enter_async_context(http)
            options = types.HttpOptions(
                base_url=self._base_url or None,
                httpx_async_client=http,
                retry_options=types.HttpRetryOptions(attempts=1),
            )

            def open_client() -> genai.Client:
                return stack.enter_context(self._make_client(http_options=options))

            client = await run_sync_transaction(open_client)
            yield await stack.enter_async_context(client.aio)

    async def _stream(self, request: TextGenerationRequest) -> AsyncGenerator[TextDelta | TextGenerationResult]:
        effort = validate_reasoning_effort(
            request.reasoning_effort,
            endpoint="gemini-generate",
            snapshot=request.snapshot,
            provider=self.name,
            model=self.model,
        )
        config = self._build_config(request.response_schema, request.system_prompt, request.max_output_tokens, effort)
        contents = await asyncio.to_thread(self._build_contents, request)
        async with self._session() as aio:
            try:
                chunks = cast(
                    AsyncIterator[types.GenerateContentResponse],
                    await aio.models._generate_content_stream(model=self.model, contents=contents, config=config),
                )
            except ClientError as exc:
                if (
                    request.response_schema is not None
                    and exc.code in (400, 422)
                    and is_native_schema_rejection(exc, has_reasoning_effort=effort is not None)
                ):
                    raise NativeSchemaRejected() from exc
                raise
            yield TextDelta("")
            usage = types.GenerateContentResponseUsageMetadata()
            text = []
            delivered = False
            try:
                async for chunk in chunks:
                    if chunk.usage_metadata is not None:
                        usage = usage.model_copy(update=chunk.usage_metadata.model_dump(exclude_none=True))
                    if not chunk.candidates:
                        continue
                    candidate = chunk.candidates[0]
                    for part in (candidate.content.parts or []) if candidate.content else []:
                        if part.text:
                            if not part.thought:
                                text.append(part.text)
                            yield TextDelta(part.text, thinking=bool(part.thought))
                    if (
                        candidate.finish_reason
                        and candidate.finish_reason != types.FinishReason.FINISH_REASON_UNSPECIFIED
                    ):
                        tokens = _tokens(usage)
                        result = TextGenerationResult(
                            text="".join(text).strip(),
                            provider=self.name,
                            model=self.model,
                            truncated=check_truncation(
                                candidate.finish_reason.value,
                                provider=self.name,
                                model=self.model,
                                structured=False,
                                truncation_values=("MAX_TOKENS", "CONTINUATION"),
                                output_tokens=tokens.output_tokens,
                            ),
                            **asdict(tokens),
                        )
                        delivered = True
                        yield result
                        return
            finally:
                if not delivered and request.on_usage:
                    tokens = _tokens(usage)
                    if tokens != RequestTokens():
                        request.on_usage(tokens)


def _tokens(usage: types.GenerateContentResponseUsageMetadata) -> RequestTokens:
    candidates = usage.candidates_token_count
    thoughts = usage.thoughts_token_count
    return RequestTokens(
        input_tokens=usage.prompt_token_count,
        cache_read_tokens=usage.cached_content_token_count,
        output_tokens=None if candidates is None and thoughts is None else (candidates or 0) + (thoughts or 0),
    )
