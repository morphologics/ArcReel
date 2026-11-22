"""Gemini text generation backend. / Gemini 文本生成后端。"""

from __future__ import annotations

import logging
from functools import partial
from pathlib import Path

from google import genai
from PIL import Image

from lib.config.url_utils import normalize_base_url
from lib.infra.logging_utils import format_kwargs_for_log

from ..gemini_shared import VERTEX_SCOPES, gemini_http_options, with_retry_async
from ..providers import PROVIDER_GEMINI
from ..transport_layer import TransportLayer
from .base import (
    TextCapability,
    TextGenerationRequest,
    TextGenerationResult,
    check_truncation,
    merge_billed_usage,
    prompt_json_fallback,
    resolve_schema,
    structured_fallback_reason,
    truncate_for_log,
)

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-3-flash-preview"

# The values of these keywords are "name → sub-schema maps": their keys are property/definition names, not schema keywords.
# When recursing, each value is a sub-schema (a key might happen to be called ``const`` and must not be recognized as the keyword).
# 这些关键字的值是「名字 → 子 schema 的映射」：其 key 是属性名/定义名，不是 schema 关键字。
# 递归进入时，每个值才是子 schema（key 可能恰好叫 ``const``，不可当关键字识别）。
_SUBSCHEMA_MAP_KEYS = frozenset({"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"})
# The values of these keywords are "instance data", not sub-schemas: do not recurse into them (content that happens to be called ``const`` is data).
# 这些关键字的值是「实例数据」而非子 schema：不可递归进去（里面恰好叫 ``const`` 的内容是数据）。
_INSTANCE_KEYWORDS = frozenset({"const", "enum", "default", "examples"})
# Schema keywords not recognized by the Gemini Developer API's ``responseSchema``: stripped when they appear as keywords.
# Gemini Developer API 的 ``responseSchema`` 不认识的 schema 关键字：作为关键字出现时剥除。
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

    归一 schema 为 ``responseSchema`` 通道可表达的形态。

    三步归一（同一次位置感知遍历完成）：
    1. 「值为标量」的 ``const: X`` → ``enum: [X]``（语义等价）。单值 ``Literal`` 在
       ``model_json_schema()`` 里渲染为 ``const``，而 ``types.Schema`` 无 ``const`` 字段。
    2. 含非字符串成员的 ``enum`` → 字符串枚举 + ``type: string``。``types.Schema`` 的
       ``enum`` 仅支持字符串（proto 定义如此），整数时长枚举 ``[4,6,8]`` 转为 ``["4","6","8"]``
       后精确集合的约束解码依然成立；解析侧 ``_duration_literal`` 的机械强转恢复 int。
    3. 剥除 schema 关键字 ``additionalProperties``。严格模型（``extra="forbid"``）的
       ``model_json_schema()`` 在每层对象都带 ``additionalProperties: false``，google-genai 对假值
       原样发出 ``additional_properties``，Gemini Developer API 的 ``responseSchema`` 不认识该字段，
       直接 400 INVALID_ARGUMENT。约束解码本身不会生成 schema 外的属性，剥除不损失约束，
       下游仍按严格 Pydantic 模型复验。

    ``const`` 出现的位置有三种，须区分对待（这是正确性的不可约最小状态机）：
    - **schema 关键字**：归一（仅标量，对齐本仓库唯一的 const 形态——单值时长 Literal）；
      ``additionalProperties`` 同理仅在此位置剥除；
    - **字段名**（``_SUBSCHEMA_MAP_KEYS`` 映射的 key）：当前 dict 的 key 是名字，其值仍是子 schema，
      继续按 schema 递归（里面真正的 const 照常归一；叫 ``additionalProperties`` 的字段保留）；
    - **实例数据**（``_INSTANCE_KEYWORDS`` 的值）：原样保留、不递归。
    """
    if isinstance(node, list):
        return [_const_to_enum(item) for item in node]
    if not isinstance(node, dict):
        return node
    if in_subschema_map:
        # The current dict's keys are property/definition names; each value is a sub-schema / 当前 dict 的 key 是属性名/定义名；每个值才是子 schema
        return {k: _const_to_enum(v) for k, v in node.items()}
    out: dict = {}
    for k, v in node.items():
        if k in _UNSUPPORTED_KEYWORDS:
            continue  # not recognized by Gemini responseSchema, and no effect on constrained decoding / Gemini responseSchema 不认识，且对约束解码无影响
        if k in _INSTANCE_KEYWORDS:
            out[k] = v  # the value is instance data, kept as is / 值是实例数据，原样保留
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

    把 response_schema 统一转成 Gemini ``response_schema``（``types.Schema``）可消费的 dict。

    Gemini 有两条结构化输出通道：``response_schema``（wire 字段 ``responseSchema``，OpenAPI 子集，
    上线已久，代理网关普遍能透传给真实上游执行约束解码）与 ``response_json_schema``（wire 字段
    ``responseJsonSchema``，较新，多数代理网关的请求解析结构体不认识、会静默丢弃——丢弃后上游按
    无 schema 的纯 JSON 模式自由生成，枚举/必填约束全部失效，线上大面积复现）。统一走前者：
    先 ``resolve_schema`` 内联 ``$ref``，再经 ``_const_to_enum`` 把 ``const`` 与非字符串 ``enum``
    归一为 ``types.Schema`` 可表达的字符串枚举，并剥除 ``additionalProperties``。
    """
    normalized = _const_to_enum(resolve_schema(schema))
    assert isinstance(normalized, dict)  # resolve_schema always returns a dict / resolve_schema 必返回 dict
    return normalized


class GeminiTextBackend:
    """Gemini text generation backend, supporting both AI Studio and Vertex AI modes. / Gemini 文本生成后端，支持 AI Studio 和 Vertex AI 两种模式。"""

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

            self._client = genai.Client(
                vertexai=True,
                project=project_id,
                location="global",
                credentials=credentials,
            )
            logger.info("GeminiTextBackend: using the Vertex AI backend (credentials: %s)", credentials_file.name)
        else:
            if not api_key:
                raise ValueError("Gemini API Key not provided (an API Key is required for AI Studio mode).")
            effective_base_url = normalize_base_url(base_url)
            self._client = genai.Client(
                api_key=api_key, http_options=gemini_http_options(effective_base_url, transport_layer)
            )
            if base_url:
                logger.info("GeminiTextBackend: using the AI Studio backend (Base URL: %s)", base_url)
            else:
                logger.info("GeminiTextBackend: using the AI Studio backend")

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
    ) -> genai.types.GenerateContentConfigDict:
        """Build the config dict for generate_content. / 构建 generate_content 的 config 字典。"""
        config: genai.types.GenerateContentConfigDict = {}
        if response_schema:
            config["response_mime_type"] = "application/json"
            config["response_schema"] = _to_response_schema(response_schema)
        if system_prompt:
            config["system_instruction"] = system_prompt
        if max_output_tokens is not None:
            config["max_output_tokens"] = max_output_tokens
        return config

    def _build_contents(self, request: TextGenerationRequest) -> list:
        """Build the contents list (image parts + text prompt). / 构建 contents 列表（图片 parts + 文本 prompt）。"""
        contents: list = []

        if request.images:
            for img_input in request.images:
                if img_input.path is not None:
                    pil_img = Image.open(img_input.path)
                    contents.append(pil_img)
                elif img_input.url is not None:
                    # URL images are passed directly as strings; the SDK handles them internally / URL 型图片直接作为字符串传递，SDK 内部会处理
                    contents.append(img_input.url)

        contents.append(request.prompt)
        return contents

    async def generate(self, request: TextGenerationRequest) -> TextGenerationResult:
        """Generate text asynchronously, supporting structured output and vision.

        This method has no retry decorator: transient error retries happen at the :meth:`_generate_native` layer. If
        re-validation/fallback were also inside the retry scope, a failed fallback attempt would also replay the already
        successful native call (multiplied retries).

        异步生成文本，支持结构化输出和 vision。

        本方法不带重试装饰器：瞬态错误重试在 :meth:`_generate_native` 层完成。若把复验/
        降级也包进重试范围，降级尝试的失败会连带重放已成功的原生调用（重试叠乘）。
        """
        native = await self._generate_native(request, structured=bool(request.response_schema))

        if request.response_schema:
            # Re-validation on the success path: after HTTP 200 check that the response really satisfies the schema. Proxy
            # gateways may silently ignore response_schema and return prose or non-conforming JSON, which if let through would only
            # raise a bare ValidationError at downstream Pydantic validation. Gemini native requests declare no strict, so
            # re-validation uses strict=False, tolerating coercible values, to avoid unnecessary billed fallback calls for valid
            # responses the provider already accepted.
            # 成功路径复验：HTTP 200 后校验返回是否真满足 schema。代理网关可能静默忽略
            # response_schema 返回散文或违例 JSON，直接放行会一路漏到下游 Pydantic
            # 校验才抛裸 ValidationError。Gemini 原生请求无 strict 声明，复验用 strict=False，
            # 容忍可强转值，避免对供应商已接受的合法响应触发多余的计费降级调用。
            fallback_reason = structured_fallback_reason(native.text, request.response_schema, strict=False)
            if fallback_reason:
                logger.warning(
                    "Native response_schema %s, falling back to the prompt-injection path; raw model output: %s",
                    fallback_reason,
                    truncate_for_log(native.text),
                )
                # When a proxy gateway silently ignores responseSchema, every wire-level channel (including the JSON/TOOLS modes of
                # instructor's genai integration) is ignored the same way, leaving only writing the schema into the prompt. Calling
                # _generate_native directly bypasses this re-validation branch, so each fallback attempt only produces retries of its
                # own layer, not multiplied with the outer call.
                # 代理网关静默忽略 responseSchema 时，任何 wire 级通道（含 instructor genai 集成的
                # JSON/TOOLS 模式）都会被同样忽略，只剩把 schema 写进 prompt。直调 _generate_native
                # 不经本复验分支，每次降级尝试只产生自己这一层的重试，不与外层调用叠乘。
                result = await prompt_json_fallback(
                    request,
                    partial(self._generate_native, structured=True),
                    provider=PROVIDER_GEMINI,
                    model=self._model,
                )
                # This native 200 call has already been billed; merge its tokens into the fallback result, otherwise usage is systematically under-recorded.
                # 这次原生 200 调用已被计费，把它的 token 并入降级结果，否则会系统性漏记。
                merge_billed_usage(result, native)
                return result

        return native

    @with_retry_async()
    async def _generate_native(self, request: TextGenerationRequest, *, structured: bool) -> TextGenerationResult:
        """A single native SDK call: build config/contents, send the request, handle truncation and retry transient errors.

        ``structured`` is passed by the caller according to the original intent of this generate() request, decoupled from
        ``request.response_schema`` itself: :func:`.base.prompt_json_fallback` clears ``response_schema`` and still reuses
        this method (the schema having been rewritten into the prompt), but that is still a structured output attempt, so
        truncation must likewise be a hard error, not just a warning.

        单次原生 SDK 调用：构造 config/contents、发请求、截断处理与瞬态错误重试。

        ``structured`` 由调用方按本次 generate() 的原始请求诉求传入，与 ``request.response_schema``
        本身解耦——:func:`.base.prompt_json_fallback` 会把 ``response_schema`` 置空后仍复用本方法
        （schema 已改写进 prompt），但那仍是一次结构化输出尝试，截断同样要硬错误而非仅告警。
        """
        config = self._build_config(
            request.response_schema,
            request.system_prompt,
            request.max_output_tokens,
        )
        contents = self._build_contents(request)

        logger.info(
            "Calling %s text SDK payload=%s",
            self.name,
            format_kwargs_for_log({"model": self._model, "contents": contents, "config": config or None}),
        )
        response = await self._client.aio.models.generate_content(
            model=self._model,
            contents=contents,
            config=config if config else None,
        )

        text = response.text.strip() if response.text else ""

        input_tokens: int | None = None
        output_tokens: int | None = None
        cache_read_tokens: int | None = None
        usage = response.usage_metadata
        if usage is not None:
            # prompt_token_count includes the cache-hit part (cached_content_token_count); thinking tokens are billed as output
            # and are not in candidates_token_count, so they must be added back.
            # prompt_token_count 含缓存命中部分（cached_content_token_count）；思考 token 按输出计费，
            # 不在 candidates_token_count 里，须加回。
            input_tokens = usage.prompt_token_count
            cache_read_tokens = usage.cached_content_token_count
            candidates = usage.candidates_token_count
            thoughts = usage.thoughts_token_count
            output_tokens = None if candidates is None and thoughts is None else (candidates or 0) + (thoughts or 0)

        candidates = getattr(response, "candidates", None) or []
        truncated = False
        if candidates:
            finish_reason = getattr(candidates[0], "finish_reason", None)
            # Gemini finish_reason may be an enum object; convert to str before comparing / Gemini finish_reason 可能是枚举对象，转 str 后再比对
            truncated = check_truncation(
                str(finish_reason).rsplit(".", 1)[-1] if finish_reason is not None else None,
                provider=PROVIDER_GEMINI,
                model=self._model,
                output_tokens=output_tokens,
                structured=structured,
            )

        return TextGenerationResult(
            text=text,
            provider=PROVIDER_GEMINI,
            model=self._model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            truncated=truncated,
            cache_read_tokens=cache_read_tokens,
        )
