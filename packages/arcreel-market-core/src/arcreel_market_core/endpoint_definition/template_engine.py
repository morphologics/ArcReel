"""Request template rendering for declarative call endpoints."""

from __future__ import annotations

import base64
import json
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit

from arcreel_market_core.aspect_size import (
    IMAGE_TIER_SHORT_EDGE,
    VIDEO_TIER_SHORT_EDGE,
    aspect_size,
    closest_size,
    resolution_to_short_edge,
)
from arcreel_market_core.definition_diagnostics import DefinitionErrorCode, message_key
from arcreel_market_core.validation_messages import ValidationMessage

from .media_type import DEFAULT_DECLARATIVE_MEDIA_TYPE

_PLACEHOLDER = re.compile(r"{{\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s*}}")
_WHOLE_PLACEHOLDER = re.compile(r"^\s*{{\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s*}}\s*$")
_DROP = object()
#: the encoding of a value source (YouReel ``input_video``): the string as is; file assets cannot take it
RAW_ENCODING = "raw"

# Media type -> short-side pixel table of resolution tiers: images and videos each have their own set of tier names and pixels.
_TIER_SHORT_EDGE_BY_MEDIA_TYPE: Mapping[str, dict[str, int]] = {
    "image": IMAGE_TIER_SHORT_EDGE,
    "video": VIDEO_TIER_SHORT_EDGE,
}


class TemplateRenderError(ValueError):
    """The template cannot be rendered safely in the given context."""

    def __init__(self, code: DefinitionErrorCode, **params: object) -> None:
        self.code = code
        self.message = ValidationMessage(message_key(code), params)
        super().__init__(code.value)


@dataclass(frozen=True)
class AssetData:
    """Asset content that the caller has already read and whose MIME has been identified."""

    mime_type: str
    content: bytes


@dataclass(frozen=True)
class RenderedRequest:
    method: str
    url: str
    headers: dict[str, str]
    body: object | None = None
    # Credentials rendered from the auth section by query are already joined onto ``url``; they are kept as a
    # separate copy because a redirect replaces the whole query string with ``Location``, and on a same-origin
    # follow-up hop they must be pasted back.
    auth_query: dict[str, str] = field(default_factory=dict)


def encode_inputs(
    declarations: Mapping[str, Mapping[str, str]],
    assets: Mapping[str, AssetData | Sequence[AssetData] | str | None],
) -> dict[str, str | list[str] | None]:
    """Encode an asset as a data URI or bare base64 according to the inputs declaration.

    A source whose value is a string (YouReel: ``input_video``, a provider-side media reference) is not file content:
    it takes ``encoding: "raw"`` and is passed on as is."""
    encoded: dict[str, str | list[str] | None] = {}
    for name, declaration in declarations.items():
        raw = assets.get(declaration["source"])
        if raw is None:
            encoded[name] = None
        elif isinstance(raw, str):
            if declaration["encoding"] != RAW_ENCODING:
                raise TemplateRenderError(DefinitionErrorCode.UNKNOWN_ASSET_ENCODING, encoding=declaration["encoding"])
            encoded[name] = raw or None
        elif isinstance(raw, AssetData):
            encoded[name] = _encode_asset(raw, declaration["encoding"])
        elif declaration.get("take") == "first":
            # one value from a list source (YouReel: a field that takes one picture) / 列表素材取第一项作单值（YouReel）
            encoded[name] = _encode_asset(raw[0], declaration["encoding"]) if raw else None
        else:
            encoded[name] = [_encode_asset(asset, declaration["encoding"]) for asset in raw]
    return encoded


def build_context(
    parameters: Mapping[str, object],
    inputs: Mapping[str, object] | None = None,
    defaults: Mapping[str, object] | None = None,
    *,
    media_type: str = DEFAULT_DECLARATIVE_MEDIA_TYPE,
) -> dict[str, object]:
    """Fill in the template's reserved variables; width and height are derived only from the ratio and resolution, and the resolution tier is converted according to ``media_type``.

    ``defaults`` take effect here, earlier than the field-removal decision of whole-value placeholders and
    the width/height derivation: parameters the caller did not give take the default declared by the
    definition, the field still appears in the request as usual, and the derived width and height follow this value.
    """
    context = dict(parameters)
    for name, value in (defaults or {}).items():
        if context.get(name) is None:
            context[name] = value
    context["inputs"] = dict(inputs or {})
    # a fresh UUID v4 per request, for providers whose
    # protocol wants a client-made task id in the body (Runware: "taskUUID"). Poll uses {{ task_id }}.
    # width_64 / height_64 (below): sizes for providers that need multiples of 64.
    context["task_uuid"] = str(uuid.uuid4())
    aspect_ratio = context.get("aspect_ratio")
    if isinstance(aspect_ratio, str):
        resolution = context.get("resolution")
        width, height = aspect_size(
            aspect_ratio,
            resolution_to_short_edge(
                resolution if isinstance(resolution, str) else None,
                tier_map=_TIER_SHORT_EDGE_BY_MEDIA_TYPE[media_type],
            ),
            round_to=8,
        )
        context["width"] = width
        context["height"] = height
        # the same ratio and tier with both sides divisible by 64 and at most 2048
        # (Runware imageInference rejects other widths: "invalid width").
        context["width_64"], context["height_64"] = aspect_size(
            aspect_ratio,
            resolution_to_short_edge(
                resolution if isinstance(resolution, str) else None,
                tier_map=_TIER_SHORT_EDGE_BY_MEDIA_TYPE[media_type],
            ),
            round_to=64,
            max_long_edge=2048,
        )
        # a model that accepts only a fixed list of sizes (``sizes``: [(w, h), …], from its row's override): the
        # allowed size nearest to the derived one, for both forms
        sizes = _allowed_sizes(context.get("sizes"))
        if sizes:
            context["width"], context["height"] = closest_size(width, height, sizes)
            context["width_64"], context["height_64"] = context["width"], context["height"]
    return context


def _allowed_sizes(value: object) -> list[tuple[int, int]]:
    """``[(w, h), …]`` from a ``sizes`` parameter; anything malformed is dropped."""
    if not isinstance(value, Sequence) or isinstance(value, str):
        return []
    sizes: list[tuple[int, int]] = []
    for item in value:
        if (
            isinstance(item, Sequence)
            and not isinstance(item, str)
            and len(item) == 2
            and all(isinstance(n, int) and not isinstance(n, bool) and n > 0 for n in item)
        ):
            sizes.append((item[0], item[1]))
    return sizes


def render_request(
    request: Mapping[str, Any],
    context: Mapping[str, object],
    *,
    enum_maps: Mapping[str, Mapping[str, object]] | None = None,
    auth: Mapping[str, Mapping[str, str]] | None = None,
) -> RenderedRequest:
    """Render one submit/poll/result request section; URL placeholders are not escaped."""
    maps = enum_maps or {}
    url = _render_string(request["url"], context, maps)
    if not isinstance(url, str):
        raise TemplateRenderError(DefinitionErrorCode.TEMPLATE_URL_NOT_STRING)

    auth = auth or {}
    auth_header_names = {name.lower() for name in auth.get("headers", {})}
    headers = {
        name: _stringify(rendered)
        for name, value in request.get("headers", {}).items()
        if name.lower() not in auth_header_names and (rendered := _render_string(value, context, maps)) is not _DROP
    }
    for name, value in auth.get("headers", {}).items():
        rendered = _render_string(value, context, maps)
        if rendered is not _DROP:
            headers[name] = _stringify(rendered)

    auth_query = _render_auth_query(auth.get("query", {}), context, maps)
    url = _append_auth_query(url, auth_query)
    body = _render_node(request.get("body", _DROP), context, maps)
    return RenderedRequest(
        method=request["method"],
        url=url,
        headers=headers,
        body=None if body is _DROP else body,
        auth_query=auth_query,
    )


def _encode_asset(asset: AssetData, encoding: str) -> str:
    payload = base64.b64encode(asset.content).decode("ascii")
    if encoding == "base64":
        return payload
    if encoding == "data_uri":
        return f"data:{asset.mime_type};base64,{payload}"
    raise TemplateRenderError(DefinitionErrorCode.UNKNOWN_ASSET_ENCODING, encoding=encoding)


def _lookup(context: Mapping[str, object], name: str) -> object:
    current: object = context
    for part in name.split("."):
        if not isinstance(current, Mapping) or part not in current:
            raise TemplateRenderError(DefinitionErrorCode.UNDECLARED_VARIABLE, name=name)
        current = current[part]
    return current


def enum_map_key(value: object) -> str:
    """Conversion from a value to the lookup key of ``enum_maps``. The validator uses it to decide whether a default is in the table, on the same basis as rendering."""
    return str(value).lower() if isinstance(value, bool) else str(value)


def _resolve(
    name: str,
    context: Mapping[str, object],
    enum_maps: Mapping[str, Mapping[str, object]],
) -> object:
    value = _lookup(context, name)
    if name not in enum_maps or value is None:
        return value
    mapping = enum_maps[name]
    key = enum_map_key(value)
    if key not in mapping:
        raise TemplateRenderError(DefinitionErrorCode.ENUM_MAP_VALUE_MISSING, name=name, value=key)
    return mapping[key]


def _stringify(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def _render_string(
    template: str,
    context: Mapping[str, object],
    enum_maps: Mapping[str, Mapping[str, object]],
) -> object:
    whole = _WHOLE_PLACEHOLDER.fullmatch(template)
    if whole:
        value = _resolve(whole.group(1), context, enum_maps)
        return _DROP if value is None else value

    def replace(match: re.Match[str]) -> str:
        value = _resolve(match.group(1), context, enum_maps)
        if value is None:
            raise TemplateRenderError(DefinitionErrorCode.TEMPLATE_TEXT_VARIABLE_NULL, name=match.group(1))
        return _stringify(value)

    return _PLACEHOLDER.sub(replace, template)


def _render_node(
    node: object,
    context: Mapping[str, object],
    enum_maps: Mapping[str, Mapping[str, object]],
) -> object:
    if isinstance(node, str):
        return _render_string(node, context, enum_maps)
    if isinstance(node, list):
        rendered: list[object] = []
        expanded_each = False
        for item in node:
            if isinstance(item, dict) and "$each" in item:
                expanded_each = True
                guard = item.get("$when")
                if guard is not None and not _input_present(context, guard):
                    continue
                directive = item["$each"]
                values = _each_values(directive, context)
                for index, value in enumerate(values):
                    result = _render_node(
                        directive["item"], {**context, directive["as"]: value, "index": index}, enum_maps
                    )
                    if result is not _DROP:
                        rendered.append(result)
            else:
                result = _render_node(item, context, enum_maps)
                if result is not _DROP:
                    rendered.append(result)
        return _DROP if expanded_each and not rendered else rendered
    if not isinstance(node, dict):
        return node

    guard = node.get("$when")
    if guard is not None and not _input_present(context, guard):
        return _DROP

    rendered_object: dict[str, object] = {}
    for key, value in node.items():
        if key == "$when":
            continue
        if key == "$each":
            values = _each_values(value, context)
            if not values:
                return _DROP
            for index, item in enumerate(values):
                scope = {**context, value["as"]: item, "index": index}
                rendered_key = _render_string(value["key"], scope, enum_maps)
                rendered_value = _render_node(value["value"], scope, enum_maps)
                if rendered_key is not _DROP and rendered_value is not _DROP:
                    _put_unique(rendered_object, _stringify(rendered_key), rendered_value)
            continue
        result = _render_node(value, context, enum_maps)
        if result is not _DROP:
            _put_unique(rendered_object, key, result)
    return rendered_object


def _put_unique(target: dict[str, object], key: str, value: object) -> None:
    """写入一个键；与已有键重名时报错，不覆盖。

    静态键在 JSON 里本就唯一，只有对象式 ``$each`` 铺出的键会撞上。覆盖意味着前面的素材被悄悄丢掉、
    请求照常发出，所以在提交前拒绝。
    """
    if key in target:
        raise TemplateRenderError(DefinitionErrorCode.EACH_KEY_DUPLICATE, field=key)
    target[key] = value


def _each_values(directive: Mapping[str, Any], context: Mapping[str, object]) -> Sequence[object]:
    values = _lookup(context, directive["in"])
    if values is None:
        return ()
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise TemplateRenderError(DefinitionErrorCode.EACH_VALUE_NOT_LIST, name=directive["in"])
    return values


def _input_present(context: Mapping[str, object], name: str) -> bool:
    inputs = context.get("inputs")
    return isinstance(inputs, Mapping) and name in inputs and inputs[name] is not None and inputs[name] != []


def _render_auth_query(
    query_templates: Mapping[str, str],
    context: Mapping[str, object],
    enum_maps: Mapping[str, Mapping[str, object]],
) -> dict[str, str]:
    """Render the key-values of auth.query; entries whose whole-string placeholder resolves to null are removed as usual."""
    rendered_pairs: dict[str, str] = {}
    for name, template in query_templates.items():
        rendered = _render_string(template, context, enum_maps)
        if rendered is not _DROP:
            rendered_pairs[name] = _stringify(rendered)
    return rendered_pairs


def _append_auth_query(url: str, auth_query: Mapping[str, str]) -> str:
    """Append auth.query to the end of the original string; the URL's own query is kept as is, and only the appended items are percent-encoded."""
    if not auth_query:
        return url
    parts = urlsplit(url)
    existing = {name for name, _ in parse_qsl(parts.query, keep_blank_values=True)}
    overlap = existing & auth_query.keys()
    if overlap:
        raise TemplateRenderError(DefinitionErrorCode.AUTH_QUERY_CONFLICT, param=sorted(overlap)[0])
    appended = [f"{quote(name, safe='')}={quote(value, safe='')}" for name, value in auth_query.items()]
    query = "&".join([parts.query, *appended]) if parts.query else "&".join(appended)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
