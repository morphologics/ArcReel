"""HTTP transport injection seam for backends.

Path overrides (``docs/adr/0101``) rewrite requests sent to an endpoint at the HTTP transport layer. A backend can take a
:class:`TransportLayer` at construction, layered on top of the httpx client it originally uses: requests first pass
through the injected layer and are then sent by the original client, so the original client's outbound destination
validation (request event hook) and environment proxy apply to the rewritten request. Without injection the original
client is used as is.
"""

from __future__ import annotations

from typing import Protocol, overload

import httpx


class TransportLayer(Protocol):
    """Takes the lower transport and returns a transport layered on top of it.

    The same backend may hold both sync and async clients (e.g. google-genai), so the injected layer must be able to sit on both kinds of transport.
    """

    @overload
    def __call__(self, inner: httpx.AsyncBaseTransport, /) -> httpx.AsyncBaseTransport: ...
    @overload
    def __call__(self, inner: httpx.BaseTransport, /) -> httpx.BaseTransport: ...


class _AsyncClientTransport(httpx.AsyncBaseTransport):
    """Hand the request to the original client to send; redirects are handled hop by hop by the outer client, each hop passing through the injected layer again."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._client.send(request, stream=True, follow_redirects=False)

    async def aclose(self) -> None:
        await self._client.aclose()


class _SyncClientTransport(httpx.BaseTransport):
    def __init__(self, client: httpx.Client) -> None:
        self._client = client

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return self._client.send(request, stream=True, follow_redirects=False)

    def close(self) -> None:
        self._client.close()


def layer_async_client(client: httpx.AsyncClient, layer: TransportLayer | None) -> httpx.AsyncClient:
    """Return a client whose requests go through ``layer`` first and are then sent by ``client``; returns ``client`` as is when ``layer`` is None.

    The outer client inherits ``client``'s base_url, default headers, timeout and redirect settings; closing the outer one
    closes ``client``. httpx doesn't attach the environment proxy when given a transport, so the proxy is still chosen by
    ``client`` based on the rewritten URL.
    """
    if layer is None:
        return client
    return httpx.AsyncClient(
        transport=layer(_AsyncClientTransport(client)),
        base_url=client.base_url,
        headers=client.headers,
        timeout=client.timeout,
        follow_redirects=client.follow_redirects,
    )


def layer_sync_client(client: httpx.Client, layer: TransportLayer | None) -> httpx.Client:
    """Synchronous version of :func:`layer_async_client`, for synchronous SDK clients (Ark, google-genai's sync channel)."""
    if layer is None:
        return client
    return httpx.Client(
        transport=layer(_SyncClientTransport(client)),
        base_url=client.base_url,
        headers=client.headers,
        timeout=client.timeout,
        follow_redirects=client.follow_redirects,
    )
