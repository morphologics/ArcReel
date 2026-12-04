"""Core interface definitions of the text generation service layer."""

from __future__ import annotations

import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ValidationError
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaMode, JsonSchemaValue

from arcreel_catalog_core import ReasoningEffort
from lib.billing.metering import RequestTokens as RequestTokens
from lib.capabilities.kernel import CapabilitySnapshot
from lib.infra.retry import NonRetryableError
from lib.infra.text_utils import strip_json_code_fences

_logger = logging.getLogger(__name__)

# Name of the Chat Completions output limit parameter: the official OpenAI endpoint has deprecated max_tokens
# (reasoning models reject it outright) in favor of max_completion_tokens; third-party compatible endpoints vary in
# support for the new parameter, so max_tokens must be kept conservatively. The caller chooses per endpoint.
TokenParam = Literal["max_tokens", "max_completion_tokens"]


def warn_if_truncated(
    finish_reason: str | None,
    *,
    provider: str,
    model: str,
    output_tokens: int | None = None,
    truncation_values: tuple[str, ...] = ("length", "MAX_TOKENS", "max_tokens"),
) -> bool:
    """Detect whether the model response was truncated by the token limit; if so, logger.warning.

    Returns True when truncated (for the caller's further handling). Truncation of free text (no response_schema) only
    warns without raising, and is carried to the caller via the result's ``truncated`` flag; truncation of structured
    output must go through :func:`check_truncation` to be escalated to a hard error.
    """
    if finish_reason is None:
        return False
    if finish_reason in truncation_values:
        _logger.warning(
            "%s/%s output truncated (finish_reason=%s, output_tokens=%s): the model output limit was reached. "
            "Consider switching to a model with a larger output limit, or reducing the request size.",
            provider,
            model,
            finish_reason,
            output_tokens,
        )
        return True
    return False


class TextOutputTruncatedError(NonRetryableError):
    """The text model's output was cut off by the output limit; the result is incomplete and not directly usable.

    Backends only raise it when the request carries response_schema (a structured output intent); free-text truncation
    only warns and marks ``truncated`` on the result (see docs/adr/0044), and when the caller requires complete output
    it is escalated to this exception by :meth:`lib.backends.text_generator.TextGenerator.generate`.

    Inherits NonRetryableError (rather than RuntimeError directly): the output_tokens embedded in the message is an
    arbitrary integer whose decimal text might happen to contain a substring of with_retry_async's transient error
    patterns (such as 429/500/502/503/504); without an explicit non-retryable mark it would be misjudged as transient,
    and each backend's @with_retry_async() wrapper would resend the same request, which would be truncated again.

    ``provider_id`` is the resolver-layer registry provider_id (``custom-<id>`` for custom providers), and
    ``custom_model`` marks that the model comes from a custom provider; both are filled in by
    :class:`lib.backends.text_generator.TextGenerator`, and the UI uses them to offer "register the max output length"
    or "switch to another text model". Both are unset when raised at the backend layer.
    """

    def __init__(
        self,
        *,
        provider: str,
        model: str,
        output_tokens: int | None = None,
        provider_id: str | None = None,
        custom_model: bool = False,
    ):
        self.provider = provider
        self.model = model
        self.output_tokens = output_tokens
        self.provider_id = provider_id
        self.custom_model = custom_model
        detail = f" at output_tokens={output_tokens}" if output_tokens is not None else ""
        super().__init__(
            f"The output of {provider}/{model} was cut off{detail} by the model's output limit and is incomplete. "
            "Use a text model with a larger output capacity."
        )


class StructuredOutputExhaustedError(NonRetryableError):
    """The structured output fallback chain is exhausted and the model still did not produce content satisfying the schema.

    All backends funnel the terminal failure of "insufficient structured output capability" into this exception: when
    Instructor's in-tier validation retries are exhausted or Gemini's prompt injection fallback is exhausted, they raise
    this instead of their own internal exceptions (``InstructorRetryException``, bare ``ValueError``), so the caller can
    give the user an actionable explanation instead of leaking the SDK's internal exception text.

    It inherits NonRetryableError for the same reason as :class:`TextOutputTruncatedError`: the failure reason embedded
    in the message contains model-side dynamic text that might happen to match with_retry_async's transient error
    string patterns. Semantically it also should not be retried: the fallback chain has already tried every tier and
    the in-tier retries.
    """

    def __init__(self, *, provider: str, model: str, reason: str):
        self.provider = provider
        self.model = model
        self.reason = reason
        super().__init__(
            f"{provider}/{model} could not produce valid structured output: {reason}. "
            "Switch to another text model or provider and retry."
        )


_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"


class StreamingBodyCounter:
    """Count answer characters while a leading inline reasoning block arrives in fragments."""

    def __init__(self) -> None:
        self.state = "prefix"
        self.fragment = ""
        self.leading_spaces = 0

    def consume(self, text: str) -> tuple[int, bool]:
        if self.state == "body":
            return len(text), False
        value = self.fragment + text
        self.fragment = ""
        if self.state == "prefix":
            trimmed = value.lstrip()
            self.leading_spaces += len(value) - len(trimmed)
            if len(trimmed) < len(_THINK_OPEN) and _THINK_OPEN.startswith(trimmed):
                self.fragment = trimmed
                return 0, False
            if not trimmed.startswith(_THINK_OPEN):
                self.state = "body"
                return self.leading_spaces + len(trimmed), False
            self.state = "thinking"
            value = trimmed[len(_THINK_OPEN) :]
        if self.state == "thinking":
            end = value.find(_THINK_CLOSE)
            if end < 0:
                self.fragment = value[-(len(_THINK_CLOSE) - 1) :]
                return 0, True
            value = value[end + len(_THINK_CLOSE) :]
            self.state = "after"
        body = value.lstrip()
        if body:
            self.state = "body"
        return len(body), not body


def strip_leading_think_block(text: str) -> str:
    """Strip the leading ``<think>…</think>`` thinking block from the output and return the body after it.

    Thinking models served via OpenAI-compatible APIs (such as MiniMax M2 / M3) write their thinking process directly
    into ``content`` by default, wrapped in ``<think>`` tags, with the actual answer after ``</think>``; JSON for
    structured output also follows it. Only one block at the very start is recognized: when the block is not at the
    start or the closing tag is missing (usually truncated output), the text is returned unchanged, no guessing.
    """
    body = text.lstrip()
    if not body.startswith(_THINK_OPEN):
        return text
    end = body.find(_THINK_CLOSE, len(_THINK_OPEN))
    if end < 0:
        return text
    return body[end + len(_THINK_CLOSE) :].lstrip()


def strip_json_code_fence(text: str) -> str:
    """Strip a Markdown JSON code fence wrapping the whole output and return the JSON text inside the fence.

    Only handles a matching pair of ``json`` / language-less fences at start and end; surrounding whitespace and the
    form without a trailing newline are normalized. Non-fenced content is returned unchanged, to avoid altering plain
    text or truncated JSON.
    """
    stripped = text.strip()
    if not stripped.startswith("```"):
        return text

    lines = stripped.splitlines()
    if len(lines) < 2 or lines[-1].strip() != "```":
        return text

    opening = lines[0].strip().lower()
    if opening not in {"```", "```json"}:
        return text

    return "\n".join(lines[1:-1]).strip()


# Text output limit: a non-binding safety valve only against degenerate model runaway, not a functional budget. The
# normal output size of episode planning, script generation and drama script_plan normalization is naturally bounded
# by their schemas/content and never reaches this high value; it is only hit by pathologically large batches or when
# the user configured a model with low output capacity. All three share this constant; adjust only here (see
# docs/adr/0044).
DEFAULT_MAX_OUTPUT_TOKENS = 64000


def check_truncation(
    finish_reason: str | None,
    *,
    provider: str,
    model: str,
    structured: bool,
    output_tokens: int | None = None,
    truncation_values: tuple[str, ...] = ("length", "MAX_TOKENS", "max_tokens"),
) -> bool:
    """Detect output truncation: truncation of structured output (``structured=True``) is a hard error; free text warns and returns True.

    ``structured`` is passed by the caller according to whether the original request of this ``generate()`` carries
    response_schema: the criterion is "this generation's intent", not "whether this specific wire call really carried
    the schema parameter", so even when an internal fallback path temporarily clears response_schema for its fallback
    strategy (such as writing the schema into the prompt), ``structured=True`` should still be passed down explicitly.

    Truncation raises :class:`TextOutputTruncatedError`, naturally short-circuiting the caller's validation retry loop:
    resending the same request that would be truncated again is pointless (see docs/adr/0044).
    """
    truncated = warn_if_truncated(
        finish_reason,
        provider=provider,
        model=model,
        output_tokens=output_tokens,
        truncation_values=truncation_values,
    )
    if truncated and structured:
        raise TextOutputTruncatedError(provider=provider, model=model, output_tokens=output_tokens)
    return truncated


class TextCapability(StrEnum):
    """文本后端支持的能力枚举。"""

    TEXT_GENERATION = "text_generation"
    STRUCTURED_OUTPUT = "structured_output"
    VISION = "vision"


class TextTaskType(StrEnum):
    """文本生成任务类型。"""

    SCRIPT = "script"
    OVERVIEW = "overview"
    STYLE_ANALYSIS = "style"


class TextTaskTier(StrEnum):
    """文本任务档位。

    调用点在代码里固定归档（见 TEXT_TASK_TIERS），用户只配置「每档用哪个文本 backend」，
    不配置映射本身（docs/adr/0051）。
    """

    SIMPLE = "simple"
    COMPLEX = "complex"


# The single mapping TextTaskType → tier. New task types must be explicitly assigned here;
# a missing tier fails at module import (with an exhaustive test as backup).
TEXT_TASK_TIERS: dict[TextTaskType, TextTaskTier] = {
    TextTaskType.SCRIPT: TextTaskTier.COMPLEX,
    TextTaskType.OVERVIEW: TextTaskTier.SIMPLE,
    TextTaskType.STYLE_ANALYSIS: TextTaskTier.SIMPLE,
}

if _missing := set(TextTaskType) - set(TEXT_TASK_TIERS):
    raise RuntimeError(f"TextTaskType 成员未归档到 TEXT_TASK_TIERS: {sorted(m.value for m in _missing)}")

# Tasks that need image input (vision) capability. If the resolved model does not support vision, raise directly instead of silently switching models.
VISION_REQUIRED_TASKS: frozenset[TextTaskType] = frozenset({TextTaskType.STYLE_ANALYSIS})


@dataclass
class ImageInput:
    """Image input (for vision)."""

    path: Path | None = None
    url: str | None = None


@dataclass(frozen=True)
class TextProgress:
    phase: Literal["waiting", "receiving", "retrying"]
    model: str
    characters: int = 0
    thinking: bool = False
    attempt: int = 1
    max_attempts: int = 3
    error: str | None = None


@dataclass
class TextGenerationRequest:
    """Generic text generation request."""

    prompt: str
    response_schema: dict | type | None = None
    images: list[ImageInput] | None = None
    system_prompt: str | None = None
    max_output_tokens: int | None = None
    reasoning_effort: ReasoningEffort | None = None
    snapshot: CapabilitySnapshot | None = field(default=None, repr=False)
    on_usage: Callable[[RequestTokens], None] | None = field(default=None, repr=False)
    on_progress: Callable[[TextProgress], None] | None = field(default=None, repr=False)
    task_type: str | None = None


@dataclass
class TextGenerationResult:
    """Generic text generation result.

    ``truncated`` marks that free-text output was cut off by the model's output limit (truncation of structured output
    raises :class:`TextOutputTruncatedError` directly and is never returned with this flag).

    Usage is reported per the usage contract (docs/adr/0100): ``input_tokens`` is the total input, including cache reads
    and cache writes; ``cache_read_tokens``, ``cache_write_5m_tokens`` and ``cache_write_1h_tokens`` are the cache read and
    two cache write tiers within it, and uncached input is total input minus these three. Differences in vendor usage
    semantics (whether cache counts as input) are handled by each backend before filling these fields.

    When the result includes several requests along the fallback chain, the counts above are sums, and
    ``billed_requests`` lists per-request counts so billing can assign each one to its context tier; with only one
    request it is empty; use :meth:`request_tokens` to read uniformly.
    """

    text: str
    provider: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    truncated: bool = False
    cache_read_tokens: int | None = None
    cache_write_5m_tokens: int | None = None
    cache_write_1h_tokens: int | None = None
    billed_requests: list[RequestTokens] = field(default_factory=list)

    def request_tokens(self) -> list[RequestTokens]:
        """Counts of each billed request; empty when there are no counts at all (not tracked)."""
        if self.billed_requests:
            return list(self.billed_requests)
        own = RequestTokens(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cache_read_tokens=self.cache_read_tokens,
            cache_write_5m_tokens=self.cache_write_5m_tokens,
            cache_write_1h_tokens=self.cache_write_1h_tokens,
        )
        return [] if own == RequestTokens() else [own]


def merge_billed_tokens(kept: int | None, discarded: int | None) -> int | None:
    """Merge the tokens of the call discarded on the fallback path into the counts of the kept result.

    A call before fallback is billed as soon as it got an HTTP 200; not merging would systematically under-record usage
    and cost. Add only when at least one side has counts; when both are None (not tracked) keep None rather than
    collapsing to a literal 0 tokens: "not tracked" and "zero consumption" are not the same thing for cost accounting.
    """
    if kept is None and discarded is None:
        return None
    return (kept or 0) + (discarded or 0)


def chat_completion_result(
    *, text: str, provider: str, model: str, usage: object | None, truncated: bool = False
) -> TextGenerationResult:
    """Fill the result's counts from Chat Completions-shaped usage.

    ``prompt_tokens`` is the total input, with the cache-hit part in ``prompt_tokens_details.cached_tokens``;
    ``completion_tokens`` includes reasoning tokens. When usage is missing, all counts are ``None``.
    """
    details = getattr(usage, "prompt_tokens_details", None)
    return TextGenerationResult(
        text=text,
        provider=provider,
        model=model,
        input_tokens=getattr(usage, "prompt_tokens", None),
        output_tokens=getattr(usage, "completion_tokens", None),
        truncated=truncated,
        cache_read_tokens=getattr(details, "cached_tokens", None),
    )


def merge_billed_usage(kept: TextGenerationResult, discarded: TextGenerationResult) -> None:
    """Merge all token counts of the call discarded on the fallback path into the kept result (modifies ``kept`` in place).

    Counts are added, and each request's counts are also recorded in ``billed_requests``: context tiers are assigned by
    the input total of a single request, not by the sum.
    """
    kept.billed_requests = [*kept.request_tokens(), *discarded.request_tokens()]
    kept.input_tokens = merge_billed_tokens(kept.input_tokens, discarded.input_tokens)
    kept.output_tokens = merge_billed_tokens(kept.output_tokens, discarded.output_tokens)
    kept.cache_read_tokens = merge_billed_tokens(kept.cache_read_tokens, discarded.cache_read_tokens)
    kept.cache_write_5m_tokens = merge_billed_tokens(kept.cache_write_5m_tokens, discarded.cache_write_5m_tokens)
    kept.cache_write_1h_tokens = merge_billed_tokens(kept.cache_write_1h_tokens, discarded.cache_write_1h_tokens)


class _ModelFacingJsonSchema(GenerateJsonSchema):
    """Generates the schema shown to the model only: class docstrings do not go into ``description``.

    Class docstrings are implementation notes for maintainers (ADR numbers, migration rules etc.); by default Pydantic
    renders them as ``description`` on model, enum and other definitions and sends them with structured output requests;
    only ``description`` written explicitly on fields is meant for the model and is kept as is.

    Pydantic writes the docstring descriptions of enums and RootModel only after each type method returns, so they are
    not intercepted in ``model_schema`` and similar methods; instead the class docstrings encountered are recorded
    during generation, and after generation descriptions with the same text are stripped from the top level and each
    ``$defs`` definition; different descriptions given explicitly via ``json_schema_extra`` etc. are kept.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._class_docstrings: set[str] = set()

    def generate_inner(self, schema: Any) -> JsonSchemaValue:
        cls = schema.get("cls")
        if isinstance(cls, type) and cls.__doc__:
            self._class_docstrings.add(inspect.cleandoc(cls.__doc__))
        return super().generate_inner(schema)

    def handle_ref_overrides(self, json_schema: JsonSchemaValue) -> JsonSchemaValue:
        # Pydantic drops field descriptions that match the text of the referenced definition; the docstring description on the definition is stripped afterwards, so the field description must stay.
        reduced = super().handle_ref_overrides(json_schema)
        if "description" in json_schema and "description" not in reduced:
            reduced = {**reduced, "description": json_schema["description"]}
        return reduced

    def generate(self, schema: Any, mode: JsonSchemaMode = "validation") -> JsonSchemaValue:
        json_schema = super().generate(schema, mode)
        for node in (json_schema, *json_schema.get("$defs", {}).values()):
            if node.get("description") in self._class_docstrings:
                del node["description"]
        return json_schema


def resolve_schema(schema: dict | type[BaseModel]) -> dict:
    """Convert response_schema into a plain JSON Schema dict without $ref to send to the model.

    - BaseModel subclass: generate the schema without class docstring descriptions (see :class:`_ModelFacingJsonSchema`), then inline $ref
    - dict: inline $ref directly (if any)
    """
    if isinstance(schema, type):
        schema_dict: dict = schema.model_json_schema(schema_generator=_ModelFacingJsonSchema)
    else:
        schema_dict = schema

    defs = schema_dict.get("$defs", {})
    if not defs:
        return schema_dict

    def _inline(obj: Any, visited_refs: frozenset[str] = frozenset()) -> Any:
        if isinstance(obj, dict):
            if "$ref" in obj:
                ref_name = obj["$ref"].split("/")[-1]
                if ref_name in visited_refs:
                    raise ValueError(f"Circular reference detected in schema: {ref_name}")
                resolved = _inline(defs[ref_name], visited_refs | {ref_name})
                extra = {k: v for k, v in obj.items() if k != "$ref"}
                return {**resolved, **extra} if extra else resolved
            return {k: _inline(v, visited_refs) for k, v in obj.items()}
        if isinstance(obj, list):
            return [_inline(item, visited_refs) for item in obj]
        return obj

    result: dict = _inline(schema_dict)
    result.pop("$defs", None)
    return result


def is_valid_json(text: str) -> bool:
    """Determine whether the string is valid JSON.

    Some native structured channels (common with OpenAI-compatible proxies and custom providers) silently ignore the
    structured output parameter and return plain text/markdown, which must trigger the fallback.
    """
    if not text or not text.strip():
        return False
    try:
        json.loads(text)
        return True
    except (ValueError, TypeError):
        return False


def _schema_field_names(node: object) -> set[str]:
    names: set[str] = set()
    if isinstance(node, dict):
        properties = node.get("properties")
        if isinstance(properties, dict):
            names.update(properties)
        for child in node.values():
            names.update(_schema_field_names(child))
    elif isinstance(node, list):
        for child in node:
            names.update(_schema_field_names(child))
    return names


def summarize_validation_error(exc: ValidationError, *, model: type[BaseModel] | None = None) -> str:
    """Compress a ValidationError into a short field-location summary.

    Only takes the field paths (loc) and error count, **without the model's raw input values**: those can be large and
    would write model-generated content into logs (leaking via diagnostic log bundles), and it also keeps a single log
    line from bloating to several KB. include_input=False removes input at the source so raw values never enter the
    error dict (defense in depth).
    """
    allowed = _schema_field_names(model.model_json_schema()) if model is not None else None
    locs = []
    for err in exc.errors(include_input=False)[:5]:
        parts = [
            str(part) if allowed is None or isinstance(part, int) or part in allowed else "*"
            for part in err.get("loc", ())
        ]
        locs.append(".".join(parts) or "<root>")
    suffix = "…" if exc.error_count() > 5 else ""
    return f"{exc.error_count()} 处字段不符（{', '.join(locs)}{suffix}）"


def structured_fallback_reason(text: str, response_schema: dict | type | None, *, strict: bool = True) -> str | None:
    """Determine whether the HTTP 200 response of a native structured call needs to fall back to the validated path.

    A pure function independent of provider / client type / native API shape, shared by all text backends. Returns the
    fallback reason (for logging); None means the native output can be used directly. Two trigger scenarios:

    1. Non-JSON response: the provider silently ignored the structured output parameter and emitted plain text/markdown.
    2. Valid JSON that violates the schema: the provider accepts the structured output parameter but does not really
       enforce the schema (common with proxy gateways / non-first-party models), with invalid enum values or missing
       required fields. If such JSON were let through it would only raise a bare ValidationError at downstream
       Pydantic validation or rendering.

    ``strict`` is passed by the caller to match whether each backend's native request declares strict: backends that
    declare strict use strict=True (coercible values that do not match the type strictly, such as "30" for an int
    field, also count as schema not enforced); backends that do not declare strict use strict=False (tolerating
    coercible values, falling back only for output that truly cannot satisfy the schema), to avoid unnecessary billed
    fallback calls for valid responses the provider already accepted.

    Only Pydantic models can be schema-validated; dict schemas have no model, so the existing "only check for valid
    JSON" behavior is kept without tightening. response_schema None (no structured output intent) is treated as no
    fallback needed.
    """
    if response_schema is None:
        # Plain text generation has no structured intent; the native output is used directly and must not be misjudged as "non-JSON" to trigger fallback.
        return None
    if isinstance(response_schema, type) and issubclass(response_schema, BaseModel):
        # A single model_validate_json parse covers both "non-JSON" and "violates the schema".
        try:
            response_schema.model_validate_json(text, strict=strict)
        except ValidationError as exc:
            return f"返回内容不满足 response_schema（供应商可能未强制 schema）：{summarize_validation_error(exc, model=response_schema)}"
        return None
    if not is_valid_json(text):
        return "returned non-JSON content (provider may not support structured output)"
    return None


# Max calls of the prompt injection fallback: the first schema injection + one retry with validation error feedback.
# Each is a billed call; for models/proxy gateways that still fail twice in a row after schema injection, more retries gain next to nothing.
PROMPT_JSON_FALLBACK_MAX_ATTEMPTS = 2


async def prompt_json_fallback(
    request: TextGenerationRequest,
    generate_once: Callable[[TextGenerationRequest], Awaitable[TextGenerationResult]],
    *,
    provider: str,
    model: str,
) -> TextGenerationResult:
    """Prompt injection fallback: write the schema into the prompt and resend as a plain text call, validate after stripping fences, retry with feedback on failure.

    The trigger is a provider rejecting or silently ignoring wire-level structured parameters; then writing the schema
    constraints into the prompt is the only means not relying on wire parameters. ``generate_once`` is the backend's
    single native call (with logging, truncation handling and transient error retries); the request it receives has
    ``response_schema`` cleared; it is still a structured output attempt, so truncation must be handled by the
    structured rule. After validation passes, normalized JSON (model_dump_json) is returned, so downstream parsing always succeeds.
    """
    assert request.response_schema is not None
    schema_dict = resolve_schema(request.response_schema)
    schema_model = request.response_schema if isinstance(request.response_schema, type) else None

    base_prompt = (
        f"{request.prompt}\n\n"
        "仅输出一个符合以下 JSON Schema 的 JSON 对象，"
        "不要输出任何解释、前后缀或 markdown 代码栅栏：\n"
        f"{json.dumps(schema_dict, ensure_ascii=False)}"
    )
    feedback = ""
    billed = TextGenerationResult(text="", provider=provider, model=model)
    last_reason = ""
    for _attempt in range(PROMPT_JSON_FALLBACK_MAX_ATTEMPTS):
        fb_request = replace(request, prompt=base_prompt + feedback, response_schema=None)
        fb_result = await generate_once(fb_request)
        merge_billed_usage(billed, fb_result)

        text = strip_json_code_fences(fb_result.text)
        normalized, last_reason = _validate_fallback_text(text, schema_model)
        if normalized is not None:
            billed.text = normalized
            return billed
        feedback = f"\n\n上次输出不符合要求（{last_reason}），请严格按上述 JSON Schema 重新输出纯 JSON。"
        _logger.warning(
            "prompt 注入降级输出校验未通过（%s），输出长度=%d",
            last_reason,
            len(text),
        )

    raise StructuredOutputExhaustedError(
        provider=provider,
        model=model,
        reason=f"prompt 注入降级 {PROMPT_JSON_FALLBACK_MAX_ATTEMPTS} 次尝试后输出仍不合规（{last_reason}）",
    )


def _validate_fallback_text(text: str, schema_model: type | None) -> tuple[str | None, str]:
    """Validate and normalize fallback output. Returns (normalized JSON text, "") or (None, failure reason).

    Pydantic models go through full schema validation and are normalized with model_dump_json; dict schemas have no
    model and keep the "valid JSON passes" rule (aligned with structured_fallback_reason's behavior for dict schemas).
    """
    if schema_model is not None and issubclass(schema_model, BaseModel):
        try:
            return schema_model.model_validate_json(text).model_dump_json(), ""
        except ValidationError as exc:
            return None, summarize_validation_error(exc, model=schema_model)
    if is_valid_json(text):
        return text, ""
    return None, "output is not valid JSON"


class TextBackend(Protocol):
    """Text generation backend protocol."""

    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    @property
    def capabilities(self) -> set[TextCapability]: ...

    async def generate(self, request: TextGenerationRequest) -> TextGenerationResult: ...
