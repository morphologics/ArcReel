"""Unified entry for provider artifact downloads: outbound destination validation and size-capped response body reading.

Artifact URLs come from provider responses and are treated as untrusted input. Two constraints:

- Destination: before each request (including every redirect hop) the target host is resolved; non-``http`` /
  ``https`` schemes are rejected, as are targets on link-local and cloud metadata addresses (including IPv4-mapped IPv6
  forms). Besides those in the link-local range, cloud metadata addresses also include the two single addresses
  ``100.100.100.200`` and ``192.0.0.192``. Loopback and private addresses are allowed -- self-hosted services like
  ComfyUI / Ollama legitimately live there.
- Size: response bodies have a total byte cap tiered by media type and are aborted when exceeded; writes go to a
  ``.part`` file in the same directory and are then atomically renamed, leaving no fragments on abort. For error
  responses only the first part of the body is read, so the status error can carry diagnostics.

A shared layer outside the backend subpackages: video / image / audio backends and the custom provider runtime share this module.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

import httpx

from lib.backends.transport_layer import TransportLayer, layer_async_client
from lib.infra.async_thread import run_noninterruptible_sync, run_sync_transaction
from lib.infra.retry import NonRetryableError

Resolver = Callable[[str, int], Awaitable[Iterable[str]]]

#: Total byte cap for artifacts per media type. Values are far above any provider's actual single-artifact size, only blocking abnormally large responses.
VIDEO_ARTIFACT_MAX_BYTES = 2 * 1024 * 1024 * 1024
IMAGE_ARTIFACT_MAX_BYTES = 256 * 1024 * 1024
AUDIO_ARTIFACT_MAX_BYTES = 256 * 1024 * 1024
ARTIFACT_MAX_BYTES_BY_MEDIA_TYPE: dict[str, int] = {
    "video": VIDEO_ARTIFACT_MAX_BYTES,
    "image": IMAGE_ARTIFACT_MAX_BYTES,
    "audio": AUDIO_ARTIFACT_MAX_BYTES,
}

#: Time limit for host name resolution. Resolution doesn't use httpx's timeout config, so it is bounded separately.
DNS_RESOLVE_TIMEOUT_SECONDS = 10.0

ERROR_BODY_MAX_BYTES = 64 * 1024

_ALLOWED_SCHEMES = frozenset({"http", "https"})
#: The link-local range plus the cloud metadata single addresses outside it; only the single addresses are blocked, other addresses in their ranges pass as usual.
_REJECTED_NETWORKS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fd00:ec2::254/128"),
    ipaddress.ip_network("100.100.100.200/32"),
    ipaddress.ip_network("192.0.0.192/32"),
)

#: Batching threshold for writes to disk: upper bound on memory residency, also amortizing thread pool scheduling to once per 8 MiB.
_WRITE_BUFFER_BYTES = 8 * 1024 * 1024
_CHUNK_BYTES = 64 * 1024

#: These headers describe the original transfer form; the truncated body is already decoded, so keeping them would make the reader decode again or mismatch the length.
_TRANSFER_HEADERS = frozenset({"content-encoding", "content-length", "transfer-encoding"})


class ArtifactDestinationRejectedError(NonRetryableError):
    """The artifact request's target scheme or address is not allowed."""


class ArtifactTooLargeError(NonRetryableError):
    """The artifact response body exceeds the total byte cap for the media type."""


async def resolve_host(host: str, port: int) -> list[str]:
    """Resolve the host with the event loop's async ``getaddrinfo``, returning all address texts."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def _is_rejected_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip in network for network in _REJECTED_NETWORKS)


async def check_destination(
    url: httpx.URL,
    *,
    resolver: Resolver = resolve_host,
    resolve_timeout: float = DNS_RESOLVE_TIMEOUT_SECONDS,
) -> None:
    """Validate the target of one request; raises :class:`ArtifactDestinationRejectedError` if not allowed.

    When host name resolution fails or exceeds ``resolve_timeout`` seconds, no verdict is made and the transport connects
    as usual (failing as a network error if it can't connect): in deployments that go out via a proxy the local machine may
    not be able to resolve the target host.
    """
    if url.scheme not in _ALLOWED_SCHEMES:
        raise ArtifactDestinationRejectedError(f"artifact URL scheme is not allowed: {url.scheme or '(none)'}")
    host = url.host
    try:
        addresses: Iterable[str] = [str(ipaddress.ip_address(host))]
    except ValueError:
        port = url.port or (443 if url.scheme == "https" else 80)
        try:
            async with asyncio.timeout(resolve_timeout):
                addresses = await resolver(host, port)
        except OSError:
            return
    if any(_is_rejected_address(address) for address in addresses):
        raise ArtifactDestinationRejectedError(f"artifact host resolves to a disallowed address: {host}")


def artifact_http_client(
    *,
    resolver: Resolver = resolve_host,
    resolve_timeout: float = DNS_RESOLVE_TIMEOUT_SECONDS,
    transport_layer: TransportLayer | None = None,
    **kwargs: Any,
) -> httpx.AsyncClient:
    """Build an ``httpx.AsyncClient`` that validates the destination before every request (including every redirect hop).

    ``transport_layer`` is layered on top of the validation (see :func:`layer_async_client`); what is validated is the
    request after its rewriting. Other keyword arguments are passed to ``httpx.AsyncClient`` as is.
    """

    async def guard(request: httpx.Request) -> None:
        await check_destination(request.url, resolver=resolver, resolve_timeout=resolve_timeout)

    return layer_async_client(httpx.AsyncClient(event_hooks={"request": [guard]}, **kwargs), transport_layer)


def _declared_length(response: httpx.Response) -> int | None:
    try:
        return int(response.headers["Content-Length"])
    except (KeyError, ValueError):
        return None


def _too_large(max_bytes: int) -> ArtifactTooLargeError:
    return ArtifactTooLargeError(f"artifact response exceeds the {max_bytes}-byte limit")


async def _capped_chunks(response: httpx.Response, max_bytes: int) -> AsyncIterator[bytes]:
    """Yield the response body chunk by chunk, raising :class:`ArtifactTooLargeError` once the total exceeds ``max_bytes``.

    When ``Content-Length`` declares an over-limit size it is rejected before reading; whether it exceeds the limit is decided by the bytes actually read.
    """
    declared = _declared_length(response)
    if declared is not None and declared > max_bytes:
        raise _too_large(max_bytes)
    received = 0
    async for chunk in response.aiter_bytes(chunk_size=_CHUNK_BYTES):
        received += len(chunk)
        if received > max_bytes:
            raise _too_large(max_bytes)
        yield chunk


async def read_body_capped(response: httpx.Response, *, max_bytes: int) -> bytes:
    """Read a streaming response's body into memory, raising :class:`ArtifactTooLargeError` above ``max_bytes``."""
    return b"".join([chunk async for chunk in _capped_chunks(response, max_bytes)])


async def stream_body_to_file(response: httpx.Response, output_path: Path, *, max_bytes: int) -> None:
    """Write a streaming response's body to ``output_path``, aborting above ``max_bytes``.

    Writes go to a ``.part`` in the same directory first and are atomically renamed on success; any failure (including
    over-limit and cancellation) deletes the ``.part``, so no truncated file is left at the artifact path. Data is
    written to disk in a thread once 8 MiB has accumulated: neither scheduling a thread pool task per chunk nor keeping
    the whole artifact in memory. Chunk writes go through ``run_sync_transaction``: on cancellation it waits for the thread
    to finish writing before propagating, so the ``.part`` cleanup below and the caller's cleanup of the artifact path
    never interleave with a still-running thread; this part is within the caller's wall-clock budget
    (``asyncio.timeout``) and must not swallow cancellation. The rename goes through ``run_noninterruptible_sync``, see the comment below.
    """
    chunks = _capped_chunks(response, max_bytes)
    first = await anext(chunks, b"")
    await asyncio.to_thread(output_path.parent.mkdir, parents=True, exist_ok=True)
    partial_path = output_path.with_name(f"{output_path.name}.part")
    try:
        # only take the handle here; all actual writes are offloaded to the thread below
        with open(partial_path, "wb") as handle:  # noqa: ASYNC230 -- 只在此取句柄，实际写入均卸载到下方线程
            buffered: list[bytes] = [first]
            buffered_bytes = len(first)

            async def flush() -> None:
                nonlocal buffered, buffered_bytes
                if not buffered:
                    return
                payload = b"".join(buffered)
                buffered = []
                buffered_bytes = 0
                await run_sync_transaction(handle.write, payload)

            async for chunk in chunks:
                buffered.append(chunk)
                buffered_bytes += len(chunk)
                if buffered_bytes >= _WRITE_BUFFER_BYTES:
                    await flush()
            await flush()
        # The rename is the step where the artifact takes shape: one atomic rename takes negligible time and won't blow the outer wall-clock budget. If cancellation
        # lands at this moment the rename still completes and the cancellation is dropped; the caller's subsequent transcoding and artifact commit continue
        # (docs/standards/backend.md "the post-provider-return accounting section is non-interruptible").
        await run_noninterruptible_sync(os.replace, partial_path, output_path)
    except BaseException:
        # .partial file left by an interrupted download
        await asyncio.to_thread(partial_path.unlink, True)  # hard-delete: temp -- 下载中断留下的 .partial 文件
        raise


async def buffered_error_response(response: httpx.Response, *, max_bytes: int = ERROR_BODY_MAX_BYTES) -> httpx.Response:
    """Replace a streaming error response with an already-read copy, keeping only the first ``max_bytes`` bytes of the body.

    Status code, headers (minus the few related to transfer form) and request are kept as is, so retry predicates and
    ``Retry-After`` work as usual; ``response.text`` can be read directly on the copy.
    """
    chunks: list[bytes] = []
    received = 0
    async for chunk in response.aiter_bytes(chunk_size=_CHUNK_BYTES):
        chunks.append(chunk[: max_bytes - received])
        received += len(chunk)
        if received >= max_bytes:
            break
    headers = [(name, value) for name, value in response.headers.multi_items() if name.lower() not in _TRANSFER_HEADERS]
    return httpx.Response(
        response.status_code,
        headers=headers,
        content=b"".join(chunks),
        request=response.request,
    )
