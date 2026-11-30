"""Estimated usage of built-in provider image calls (docs/adr/0100).

Estimates and settlement use the same calculator: at settlement the backend reports the meters that actually occurred;
for estimates the same backend derives them from the request facts (see each built-in backend's ``estimate_usage``),
with selection dimensions taken from the request fields it would send to the provider (docs/adr/0056).
"""

from __future__ import annotations

from dataclasses import replace

from lib.backends.backend_assembly.specs import builtin_model_spec
from lib.backends.image_backends.base import ImageRequestFacts
from lib.backends.image_backends.registry import channel_usage_estimator
from lib.billing.metering import Usage
from lib.catalog import query as catalog


def estimate_builtin_image_usage(provider_id: str, facts: ImageRequestFacts) -> Usage:
    """内置供应商一次图片调用的预估用量；供应商没有图片调用通道时抛 ``ValueError``。

    调用通道按模型对应的条目估算（``facts.entry``）：官方收录的取清单所引的条目，用户添加的取条目绑定或按名字现查的结果。
    """
    estimator = channel_usage_estimator(builtin_model_spec(provider_id, "image", facts.model).registry_backend)
    return estimator(replace(facts, entry=catalog.provider_model_entry(provider_id, facts.model, "image")))
