"""Path overrides (``docs/adr/0101``): call endpoints' request declarations, validation of override paths, and effective values.

Each call endpoint declares the overridable requests it sends in
:attr:`EndpointSpec.requests <lib.custom_provider.endpoints.EndpointSpec.requests>`; a provider model's ``path_overrides``
records a whole replacement path per request name, relative to the base_url as entered by the provider, no longer going
through the endpoint's base_url normalization.
"""

from __future__ import annotations

import json
import re
from collections.abc import Generator, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal
from urllib.parse import urlsplit

import httpx

PathOverrides = Mapping[str, str]
NO_PATH_OVERRIDES: PathOverrides = MappingProxyType({})

#: Without overrides, how the endpoint normalizes base_url before the default path; the UI uses this to reconstruct the final request URL.
#: ``as_is`` only removes the trailing slash; ``strip_version`` strips the trailing version segment (e.g. ``/v1``); ``append_v1``
#: appends ``/v1`` when there is no trailing version segment; ``ensure_<suffix>`` appends that suffix when the end is not it (Ark ``/api/v3``, Vidu ``/ent/v2``,
#: Kling and MiniMax ``/v1``); ``dashscope_api_v1`` strips known Bailian suffixes then appends ``/api/v1``; ``strip_messages`` strips a whole
#: copied-in ``/v1/messages`` suffix (``normalize_anthropic_base_url``).
#: Overridden requests are always relative to the value as entered, not normalized by these rules.
BaseUrlRule = Literal[
    "as_is",
    "strip_version",
    "append_v1",
    "ensure_api_v3",
    "ensure_ent_v2",
    "ensure_v1",
    "dashscope_api_v1",
    "strip_messages",
]

#: Placeholder syntax in paths, same shape as declarative definition templates: ``{{ model }}``, ``{{ task_id }}``.
_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s*\}\}")
_MAX_PATH_LENGTH = 512

#: Submit-time base_url replayed on resume (the task row's ``submitted_base_url``); the path override layer uses it to recognize requests sent to the submit-time base.
_replay_base_url: ContextVar[str | None] = ContextVar("path_override_replay_base_url", default=None)

PathProblem = Literal["path_override_invalid_path", "path_override_placeholder_not_allowed"]


@dataclass(frozen=True)
class EndpointRequest:
    """A request with an overridable path sent by a call endpoint."""

    #: Request name that path overrides are recorded under, e.g. ``submit`` / ``poll`` / ``result`` of declarative definitions.
    name: str
    #: Frontend i18n key (dashboard ns); when an endpoint has several requests, shown above each one's URL bar.
    display_name_key: str
    default_path: str
    #: Placeholders allowed in override paths: only values the request itself already has (API model name, task id, etc.).
    placeholders: tuple[str, ...]
    base_url_rule: BaseUrlRule = "as_is"


def placeholder_names(path: str) -> set[str]:
    return set(_PLACEHOLDER.findall(path))


def path_problem(request: EndpointRequest, path: str) -> PathProblem | None:
    """Why an override path is invalid; None when valid.

    The path must start with ``/`` and, outside placeholders, contain no whitespace, braces or ``#`` (fragments are not sent with requests); placeholders may only be those the request declares.
    """
    literal = _PLACEHOLDER.sub("", path)
    if not path.startswith("/") or len(path) > _MAX_PATH_LENGTH or any(c.isspace() or c in "{}#" for c in literal):
        return "path_override_invalid_path"
    if not placeholder_names(path) <= set(request.placeholders):
        return "path_override_placeholder_not_allowed"
    return None


def effective_path_overrides(stored: object, requests: Iterable[EndpointRequest]) -> dict[str, str]:
    """The part of the stored overrides that still takes effect: request names no longer in the endpoint definition are ignored."""
    if not isinstance(stored, Mapping):
        return {}
    names = {r.name for r in requests}
    return {k: v for k, v in stored.items() if k in names and isinstance(v, str)}


def raw_base_url(base_url: str) -> str:
    """The base_url override paths are relative to: the value as entered by the provider, only adding a missing scheme and removing the trailing slash."""
    stripped = base_url.strip().rstrip("/")
    return f"https://{stripped}" if stripped and "://" not in stripped else stripped


def endpoint_guard(endpoint: str, overrides: PathOverrides) -> str:
    """Protocol identity compared on resume: the call endpoint key, with the overrides' canonical JSON attached when there are overrides.

    Without overrides it equals the endpoint key verbatim, so existing execution checkpoints compare as before.
    """
    if not overrides:
        return endpoint
    return f"{endpoint} paths={json.dumps(dict(overrides), sort_keys=True, ensure_ascii=False, separators=(',', ':'))}"


@contextmanager
def replaying_base_url(base_url: str | None) -> Generator[None]:
    """During resume, tell the path override layer: requests are replayed against the submit-time base_url.

    On resume the backend sends poll and fetch to the submit-time base; if the user changed only the path of the base meanwhile,
    these requests' path prefix is no longer the current config's, so the override layer must recognize requests by the
    submit-time prefix and build override paths from the submit-time path as entered.
    """
    token = _replay_base_url.set(base_url)
    try:
        yield
    finally:
        _replay_base_url.reset(token)


def _path_pattern(prefix: str, default_path: str, placeholder: str) -> re.Pattern[str]:
    """Whole-string match pattern of ``prefix + default_path``; placeholders match per ``placeholder``."""
    parts = _PLACEHOLDER.split(default_path)
    body = "".join(re.escape(part) if i % 2 == 0 else f"(?P<{part}>{placeholder})" for i, part in enumerate(parts))
    return re.compile(re.escape(prefix) + body)


class PathOverrideLayer:
    """Path overrides for Python endpoints: recognize the request name by request path, and when overridden replace the path with "path of the base_url as entered + override path".

    Only requests matching "path of the normalized base_url + default path" as a whole string are recognized; download URLs taken
    from responses are never recognized as any request. The domain is not changed: the submit-time domain replayed on resume still
    applies. When resume is inside :func:`replaying_base_url`, requests are recognized by the submit-time base first.
    """

    def __init__(self, routes: list[tuple[str, str]], prefix: str, raw_path: str, model: str, placeholder: str) -> None:
        self._routes = routes
        self._prefix = prefix
        self._raw_path = raw_path
        self._model = model
        self._placeholder = placeholder

    def __call__(self, inner: httpx.AsyncBaseTransport | httpx.BaseTransport, /) -> _PathOverrideTransport:
        return _PathOverrideTransport(inner, self)

    def _replayed_raw_path(self, prefix: str) -> str:
        """Path as entered of the submit-time base: restored from the submit-time normalized path by the current config's "as entered path → normalized path" delta.

        The stored submit base is the normalized value; when the user changed only the path prefix the delta is unchanged, and the
        restored result equals the submit-time path as entered.
        """
        shared = 0
        for normalized_char, raw_char in zip(self._prefix, self._raw_path, strict=False):
            if normalized_char != raw_char:
                break
            shared += 1
        normalized_suffix = self._prefix[shared:]
        raw_suffix = self._raw_path[shared:]
        if normalized_suffix:
            if not prefix.endswith(normalized_suffix):
                return prefix
            prefix = prefix[: -len(normalized_suffix)]
        return prefix + raw_suffix

    def _bases(self) -> Iterator[tuple[str, str]]:
        """(normalized path prefix, path as entered) pairs tried in order: on resume the submit-time base first, then the current config's."""
        replayed = _replay_base_url.get()
        if replayed:
            prefix = urlsplit(replayed).path.rstrip("/")
            if prefix != self._prefix:
                yield prefix, self._replayed_raw_path(prefix)
        yield self._prefix, self._raw_path

    def rewrite(self, request: httpx.Request) -> None:
        # Match against the undecoded path: the prefix comes from the raw base_url, and escapes like %2F would no longer match once decoded; captured placeholder values are also written back as is
        raw_path = request.url.raw_path.decode("ascii").partition("?")[0]
        found = next(
            (
                (m, override, base_raw_path)
                for prefix, base_raw_path in self._bases()
                for default_path, override in self._routes
                if (m := _path_pattern(prefix, default_path, self._placeholder).fullmatch(raw_path))
            ),
            None,
        )
        if found is None:
            return
        match, override, base_raw_path = found
        values = {"model": self._model, **match.groupdict()}
        target = base_raw_path + _PLACEHOLDER.sub(lambda p: values.get(p.group(1), p.group(0)), override)
        path, has_query, query = target.partition("?")
        request.url = (
            request.url.copy_with(path=path, query=query.encode()) if has_query else request.url.copy_with(path=path)
        )


class _PathOverrideTransport(httpx.BaseTransport, httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport | httpx.BaseTransport, layer: PathOverrideLayer) -> None:
        self._inner = inner
        self._layer = layer

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(self._inner, httpx.BaseTransport)
        self._layer.rewrite(request)
        return self._inner.handle_request(request)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(self._inner, httpx.AsyncBaseTransport)
        self._layer.rewrite(request)
        return await self._inner.handle_async_request(request)

    def close(self) -> None:
        assert isinstance(self._inner, httpx.BaseTransport)
        self._inner.close()

    async def aclose(self) -> None:
        assert isinstance(self._inner, httpx.AsyncBaseTransport)
        await self._inner.aclose()


def path_override_layer(
    requests: Iterable[EndpointRequest],
    overrides: PathOverrides,
    base_url: str | None,
    normalized_base_url: str | None,
    model: str,
    placeholder: str = "[^/]+",
) -> PathOverrideLayer | None:
    """Path override layer that Python endpoints inject into the call channel; None without overrides, and the call channel is built as is.

    ``normalized_base_url`` is the base_url the endpoint actually uses without overrides; default paths match relative to it.
    ``placeholder`` is the placeholder match pattern, matching one path segment by default; families whose values contain ``/``
    (Google operation names) give their own per their path form.
    """
    routes = [(r.default_path, overrides[r.name]) for r in requests if r.name in overrides]
    if not routes:
        return None
    return PathOverrideLayer(
        routes,
        urlsplit(normalized_base_url or "").path.rstrip("/"),
        urlsplit(raw_base_url(base_url or "")).path,
        model,
        placeholder,
    )
