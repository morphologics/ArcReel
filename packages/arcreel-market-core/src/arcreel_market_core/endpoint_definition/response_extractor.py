"""JSONPath extraction and status mapping for responses of declarative invocation endpoints.

声明式调用端点的响应 JSONPath 提取与状态映射。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from jsonpath_rfc9535 import JSONPathError, find

from arcreel_market_core.definition_diagnostics import DefinitionErrorCode, message_key
from arcreel_market_core.validation_messages import ValidationMessage, code_translator
from arcreel_market_core.video_backend_contract import ProviderJobStatus, normalize_provider_status

from .jsonpath_subset import parse_json_path

_DECLARATIVE_STATUSES = frozenset(
    {
        ProviderJobStatus.QUEUED,
        ProviderJobStatus.RUNNING,
        ProviderJobStatus.SUCCEEDED,
        ProviderJobStatus.FAILED,
    }
)


class JsonPathEvaluationError(ValueError):
    """The runtime JSONPath implementation cannot evaluate a path that passed the subset gate.

    运行时 JSONPath 实现无法对已通过子集闸门的路径求值。
    """

    def __init__(self, path: str, cause: Exception) -> None:
        self.code = DefinitionErrorCode.JSONPATH_EVALUATION_FAILED
        self.message = ValidationMessage(message_key(self.code), {"path_expression": path})
        super().__init__(self.message.render(code_translator))


def extract_value(spec: object, response_body: object) -> object | None:
    """Returns the first acceptable first hit by priority; returns ``None`` if nothing matches.

    按优先级返回第一项可接受的首个命中；全部无命中时返回 ``None``。
    """
    paths, accept = normalize_extract_spec(spec)
    for item in paths:
        if isinstance(item, str):
            hit = _first_acceptable(item, response_body, accept)
        elif isinstance(item, Mapping):
            hit = _decode_then(item, response_body, accept)
        else:
            raise TypeError("Extraction path items must be strings or objects")
        if hit is not None:
            return hit
    return None


def map_status(raw: object, status_map: Mapping[str, str] | None = None) -> ProviderJobStatus:
    """Maps the provider status to the four buckets supported by declarative definitions through an explicit dictionary; unknown values keep polling.

    When ``status_map`` misses, it falls back to the built-in synonym table ``normalize_provider_status``, which
    normalizes the common spellings of each vendor (``IN_PROGRESS`` / ``WAITING_GPU`` etc.) into the same set of states.
    A completely unknown value is classed as ``RUNNING`` so polling continues instead of misjudging failure;
    ``EXPIRED`` is not among the four declarative buckets and is folded into ``FAILED``.

    供应商状态经显式字典映射到声明式支持的四档；未知值继续轮询。

    ``status_map`` 未命中时回落到内置同义词表 ``normalize_provider_status``，
    它把各家常见写法（``IN_PROGRESS`` / ``WAITING_GPU`` 等）归一到同一批状态，
    完全不认识的值归为 ``RUNNING`` 以继续轮询而非误判失败；``EXPIRED`` 不在声明式四档内，折进 ``FAILED``。
    """
    key = str(raw).strip().lower() if raw is not None else ""
    normalized_map = {str(source).strip().lower(): target for source, target in (status_map or {}).items()}
    if key in normalized_map:
        mapped = ProviderJobStatus(normalized_map[key])
        if mapped not in _DECLARATIVE_STATUSES:
            raise ValueError(f"Status not supported in declarative mode: {mapped.value}")
        return mapped
    fallback = normalize_provider_status(raw)
    return ProviderJobStatus.FAILED if fallback is ProviderJobStatus.EXPIRED else fallback


def normalize_extract_spec(spec: object) -> tuple[Sequence[object], str]:
    """Splits an extraction rule into "sequence of path items + acceptable types".

    Public rather than private: validating a response reports hit or miss per item, and that per-item evaluation must read
    the same normalized result as :func:`extract_value`. If the two places each parsed the shorthand and object forms, any
    drift in the shorthand's default ``accept`` would make a "hit" in the report differ from the value the runtime
    actually gets.

    把提取规则拆成「路径项序列 + 可接受类型」。

    公开而非私有：验证响应要逐条报告命中与否，那份逐条求值必须与 :func:`extract_value` 读同一
    份归一化结果——两处各自解析简写与对象两种形态，简写默认的 ``accept`` 一旦漂移，报告里的
    「命中」就会与运行时实际取到的值不同。
    """
    if isinstance(spec, list):
        return spec, "string"
    if not isinstance(spec, Mapping):
        raise TypeError("Extraction rule must be an array of paths or an object")
    paths = spec.get("paths")
    if not isinstance(paths, list):
        raise TypeError("Extraction rule is missing the paths array")
    accept = spec.get("accept", "string")
    if accept not in {"string", "scalar"}:
        raise ValueError(f"Unknown accept: {accept}")
    return paths, accept


def _first_acceptable(path: str, target: Any, accept: str) -> object | None:
    parse_json_path(path)
    try:
        for node in find(path, target):
            if _acceptable(node.value, accept):
                return node.value
    except (ArithmeticError, JSONPathError) as exc:
        raise JsonPathEvaluationError(path, exc) from exc
    return None


def _decode_then(item: Mapping[str, object], response_body: object, accept: str) -> object | None:
    encoded = _first_acceptable(str(item["path"]), response_body, "string")
    if not isinstance(encoded, str):
        return None
    try:
        decoded = json.loads(encoded)
    except (TypeError, ValueError):
        return None
    then = item.get("then", ["$"])
    if not isinstance(then, list):
        return None
    for path in then:
        hit = _first_acceptable(str(path), decoded, accept)
        if hit is not None:
            return hit
    return None


def _acceptable(value: object, accept: str) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return accept == "scalar" and isinstance(value, (int, float, bool))
