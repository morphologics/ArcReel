"""The single place for outbound HTTP assertions: respx intercepts real httpx clients at the transport layer.

The difference from `patch("httpx.AsyncClient")` is what is asserted: a double records call arguments, while respx
captures the real serialized request, so URL joining, header merging and body encoding, the steps that go wrong in
production, are all within the assertions; traffic of SDKs with their own httpx client such as `AsyncOpenAI` is
captured too.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from typing import Any

import httpx
import respx


@contextmanager
def capture_http(*, assert_all_called: bool = False) -> Generator[respx.MockRouter]:
    """Intercept all outbound httpx traffic; requests to undeclared routes raise right away instead of silently reaching the
    real network.

    `assert_all_called` is off by default: most tests care only whether one of the routes received the expected request,
    and declaring error-branch routes that never trigger is normal; forcing all of them to be hit on exit would turn such
    tests red.
    """
    with respx.mock(assert_all_called=assert_all_called) as router:
        yield router


def request_json(request: httpx.Request) -> Any:
    """Decode the request body as JSON."""
    return json.loads(request.content)


def _parse_multipart(request: httpx.Request):
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + request.content
    )
    assert message.is_multipart(), "期望 multipart 请求体"
    return message


def request_form_fields(request: httpx.Request) -> dict[str, str]:
    """解码 multipart 请求的文本字段（缺省按 UTF-8 解原始字节），文件部分不计入。"""
    fields: dict[str, str] = {}
    for part in _parse_multipart(request).iter_parts():
        if part.get_filename() is None:
            name = part.get_param("name", header="content-disposition")
            payload = part.get_payload(decode=True)
            assert isinstance(name, str)
            assert isinstance(payload, bytes)
            fields[name] = payload.decode(part.get_content_charset() or "utf-8")
    return fields


def request_form_files(request: httpx.Request) -> list[tuple[str, str, str, bytes]]:
    """按出现顺序读出 multipart 请求的文件部分：``(字段名, 文件名, Content-Type, 字节内容)``。"""
    files: list[tuple[str, str, str, bytes]] = []
    for part in _parse_multipart(request).iter_parts():
        filename = part.get_filename()
        if filename is not None:
            name = part.get_param("name", header="content-disposition")
            payload = part.get_payload(decode=True)
            assert isinstance(name, str)
            assert isinstance(payload, bytes)
            files.append((name, filename, part.get_content_type(), payload))
    return files


def only_request(route: respx.Route) -> httpx.Request:
    """Assert the route received exactly one request and return it."""
    assert route.call_count == 1, f"期望 1 次请求，实际 {route.call_count} 次"
    return route.calls.last.request


class PathPrefixRewrite:
    """Transport-layer double injected into the call channel: replaces ``old`` at the start of the request path with ``new``
    before passing it down, and records the URLs seen and the number of closes.
    """

    def __init__(self, old: str, new: str) -> None:
        self.old = old
        self.new = new
        self.seen: list[str] = []
        self.closed = 0

    def __call__(self, inner: httpx.AsyncBaseTransport | httpx.BaseTransport, /) -> _PathPrefixRewriting:
        return _PathPrefixRewriting(inner, self)


class _PathPrefixRewriting(httpx.BaseTransport, httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport | httpx.BaseTransport, layer: PathPrefixRewrite) -> None:
        self._inner = inner
        self._layer = layer

    def _rewrite(self, request: httpx.Request) -> None:
        self._layer.seen.append(str(request.url))
        path = request.url.path
        if path.startswith(self._layer.old):
            request.url = request.url.copy_with(path=self._layer.new + path[len(self._layer.old) :])

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(self._inner, httpx.BaseTransport)
        self._rewrite(request)
        return self._inner.handle_request(request)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(self._inner, httpx.AsyncBaseTransport)
        self._rewrite(request)
        return await self._inner.handle_async_request(request)

    def close(self) -> None:
        assert isinstance(self._inner, httpx.BaseTransport)
        self._layer.closed += 1
        self._inner.close()

    async def aclose(self) -> None:
        assert isinstance(self._inner, httpx.AsyncBaseTransport)
        self._layer.closed += 1
        await self._inner.aclose()
