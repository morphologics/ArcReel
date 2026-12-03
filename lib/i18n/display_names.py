"""失败文案里的供应商、模型与条目显示名。

失败的 ``params`` 存机器值（供应商 ID、上游模型 ID、条目引用），Agent 与前端都按它们定位；渲染成文时才把
约定参数名的值换成创作者认得的名称。替换规则只有 :meth:`DisplayNames.apply` 这一份，所有失败
渲染函数都把目录作为必填参数传到这里。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

PROVIDER_PARAMS = ("provider", "provider_id", "claimed_provider_id", "actual_provider_id")
MODEL_PARAM = "model"
SUCCESSOR_PARAM = "successor"
DISPLAY_NAME_PARAMS = frozenset((*PROVIDER_PARAMS, MODEL_PARAM))


#: Provider ID prefix of Agent providers: billing records ``provider`` as ``agent-<credential id>``.
AGENT_PROVIDER_PREFIX = "agent-"


def is_agent_provider(provider_id: str) -> bool:
    """Whether ``provider_id`` has the form used for billing Agent providers (``agent-<credential id>``)."""
    return provider_id.startswith(AGENT_PROVIDER_PREFIX) and provider_id[len(AGENT_PROVIDER_PREFIX) :].isdecimal()


#: Provider ID prefix of engine calls' backends (lib.youreel_call.backend_provider_id): ``youreel:<provider>``. Not a
#: provider of this engine, so it is named after the provider the call went to, not as a deleted one.
ENGINE_CALL_PROVIDER_PREFIX = "youreel:"


def agent_provider_id(credential_id: int) -> str:
    return f"{AGENT_PROVIDER_PREFIX}{credential_id}"


@dataclass(frozen=True)
class DisplayNames:
    """一次请求内按请求语言成文的供应商名、模型名与条目名。

    ``providers`` 以供应商 ID 为键；``models`` 以 ``(供应商 ID, 模型 ID)`` 为键；``entries`` 以条目引用为键，
    只收显示名唯一的引用（两栖条目各媒体类型的显示名不同时不收）。
    ``deleted_provider`` 是目录里查不到的供应商的泛称；``deleted_agent_provider`` 是查不到的
    Agent 供应商（``agent-<凭证 id>``，凭证已删除）的泛称，未提供时与 ``deleted_provider`` 相同。
    """

    providers: Mapping[str, str]
    models: Mapping[tuple[str, str], str]
    deleted_provider: str
    deleted_agent_provider: str | None = None
    entries: Mapping[str, str] = field(default_factory=dict)
    _models_by_id: Mapping[str, str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        # When the params have only a model ID and no provider, look the name up by model ID; if the same model ID has
        # different names under different providers, there is no way to tell which is meant, so keep the model ID.
        candidates: dict[str, set[str]] = {}
        for (_, model_id), name in self.models.items():
            candidates.setdefault(model_id, set()).add(name)
        unique = {model_id: next(iter(names)) for model_id, names in candidates.items() if len(names) == 1}
        object.__setattr__(self, "_models_by_id", unique)

    def provider(self, provider_id: str) -> str:
        """Provider name; returns "deleted provider" if not in the catalogue, or "deleted Agent provider" for Agent providers."""
        name = self.providers.get(provider_id)
        if name is not None:
            return name
        if provider_id.startswith(ENGINE_CALL_PROVIDER_PREFIX) and len(provider_id) > len(ENGINE_CALL_PROVIDER_PREFIX):
            return provider_id[len(ENGINE_CALL_PROVIDER_PREFIX) :].replace("-", " ").replace("_", " ").title()
        if self.deleted_agent_provider is not None and is_agent_provider(provider_id):
            return self.deleted_agent_provider
        return self.deleted_provider

    def model(self, model_id: str, *, provider_id: str | None = None) -> str:
        """Model name; returns the model ID if not in the catalogue."""
        if provider_id is not None:
            return self.models.get((provider_id, model_id), model_id)
        return self._models_by_id.get(model_id, model_id)

    def entry(self, ref: str) -> str:
        """条目显示名；目录里查不到、或同一引用有多个显示名时返回条目引用。"""
        return self.entries.get(ref, ref)

    def apply(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Return a copy of the params with the IDs of agreed parameter names replaced by display names; other params unchanged."""
        applied = dict(params)
        owner = next((value for key in ("provider", "provider_id") if isinstance(value := params.get(key), str)), None)
        for key in PROVIDER_PARAMS:
            value = params.get(key)
            if isinstance(value, str):
                applied[key] = self.provider(value)
        model = params.get(MODEL_PARAM)
        if isinstance(model, str):
            applied[MODEL_PARAM] = self.model(model, provider_id=owner)
        successor = params.get(SUCCESSOR_PARAM)
        if isinstance(successor, str):
            applied[SUCCESSOR_PARAM] = self.entry(successor)
        return applied
