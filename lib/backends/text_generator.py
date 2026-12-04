"""TextGenerator — text generation + ledger wrapper.

Like MediaGenerator, it combines TextBackend + Ledger,
so callers don't need to care about accounting details.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from arcreel_catalog_core import ReasoningEffort
from lib.backends.providers import CallPurpose, require_provider_pair
from lib.backends.text_backends.base import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    RequestTokens,
    TextGenerationRequest,
    TextGenerationResult,
    TextOutputTruncatedError,
    TextTaskType,
)
from lib.backends.text_backends.streaming import current_text_task
from lib.billing.ledger import Ledger
from lib.db.base import DEFAULT_USER_ID
from lib.video_runtime.text import resolve_and_assemble_text

if TYPE_CHECKING:
    from lib.backends.text_backends.base import TextBackend

logger = logging.getLogger(__name__)


def effective_max_output_tokens(registered: int | None) -> int | None:
    """文本请求实际生效的输出上限：取 min(模型登记的最大输出长度, 64000)，未登记时交由协议处理。"""
    if registered is None or registered <= 0:
        return None
    return min(registered, DEFAULT_MAX_OUTPUT_TOKENS)


class TextGenerator:
    """Combines TextBackend + Ledger, wrapping text generation + accounting uniformly.

    The output limit of each request is bounded by :func:`effective_max_output_tokens`: values passed by the caller can
    only be lower, never exceeding the common cap of the model's registered max output length and 64000.
    """

    def __init__(
        self,
        backend: TextBackend,
        ledger: Ledger,
        provider_id: str,
        *,
        purpose: CallPurpose,
        user_id: str = DEFAULT_USER_ID,
        registered_max_output_tokens: int | None = None,
        custom_model: bool = False,
        reasoning_effort: ReasoningEffort | None = None,
    ):
        require_provider_pair("text", backend, provider_id)
        self.backend = backend
        self.ledger = ledger
        self._provider_id = provider_id
        self._purpose = purpose
        self._user_id = user_id
        self._max_output_tokens = effective_max_output_tokens(registered_max_output_tokens)
        self._custom_model = custom_model
        self._reasoning_effort = reasoning_effort

    @property
    def model(self) -> str:
        """Model name of the current backend."""
        return self.backend.model

    @property
    def max_output_tokens(self) -> int | None:
        """按模型登记值解析的请求上限（单位 token）。"""
        return self._max_output_tokens

    @property
    def planning_output_budget(self) -> int:
        return self._max_output_tokens or 8192

    @classmethod
    async def create(
        cls,
        task_type: TextTaskType,
        project_name: str | None = None,
        *,
        purpose: CallPurpose,
        user_id: str = DEFAULT_USER_ID,
    ) -> TextGenerator:
        """Factory method: create the matching backend + ledger for the task type.

        ``purpose`` is required: text calls have no task to point back to, so the purpose can only be declared by the call
        site, and the same ``task_type`` serves several purposes (script generation and episode planning both use SCRIPT).
        """
        backend, target = await resolve_and_assemble_text(task_type, project_name)
        return cls(
            backend,
            Ledger(),
            target.provider_id,
            purpose=purpose,
            user_id=user_id,
            registered_max_output_tokens=target.max_output_tokens,
            custom_model=target.is_custom,
            reasoning_effort=target.reasoning_effort,
        )

    async def generate(
        self,
        request: TextGenerationRequest,
        project_name: str | None = None,
        *,
        require_complete: bool = False,
    ) -> TextGenerationResult:
        """Generate text and record usage automatically.

        The :class:`TextOutputTruncatedError` re-raised when structured output is truncated carries the resolution-layer
        provider_id, model ID and whether it is a custom provider model. ``require_complete`` is for free-text requests that need
        a complete reply (e.g. the whole reply must parse as JSON): on truncation it likewise raises that exception rather than
        returning an incomplete result.
        """
        ceiling = self._max_output_tokens
        if request.max_output_tokens:
            ceiling = min(request.max_output_tokens, ceiling or DEFAULT_MAX_OUTPUT_TOKENS)
        effective_effort = request.reasoning_effort if request.reasoning_effort is not None else self._reasoning_effort
        request = replace(request, max_output_tokens=ceiling, reasoning_effort=effective_effort)
        task = current_text_task()
        async with self.ledger.record(
            task_id=task.task_id if task else None,
            project_name=project_name or "",
            call_type="text",
            model=self.backend.model,
            prompt=request.prompt,
            provider=self._provider_id,
            user_id=self._user_id,
            purpose=self._purpose,
        ) as call:
            requests_recorded = False

            def record_request(tokens: RequestTokens) -> None:
                nonlocal requests_recorded
                requests_recorded = True
                call.record_request(tokens)
                if request.on_usage:
                    request.on_usage(tokens)

            try:
                result = await self.backend.generate(
                    replace(request, on_usage=record_request, task_type=request.task_type or self._purpose)
                )
            except TextOutputTruncatedError as exc:
                raise self._truncation(exc.provider, exc.output_tokens) from exc
            if result.truncated and require_complete:
                if not requests_recorded:
                    for tokens in result.request_tokens():
                        call.record_request(tokens)
                raise self._truncation(result.provider, result.output_tokens)
            call.success(result)
            return result

    def _truncation(self, provider: str, output_tokens: int | None) -> TextOutputTruncatedError:
        return TextOutputTruncatedError(
            provider=provider,
            model=self.backend.model,
            output_tokens=output_tokens,
            provider_id=self._provider_id,
            custom_model=self._custom_model,
        )
