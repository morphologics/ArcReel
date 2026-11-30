"""Streamable-HTTP adapter for ArcReel's host-independent tools."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi.responses import PlainTextResponse
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from lib.project.project_manager import ProjectManager, get_project_manager
from lib.script.source_loader import SourceLoader
from server.agent_toolset.remote import remote_tools
from server.agent_toolset.toolset import AGENT_TOOLSET
from server.auth import API_KEY_PREFIX
from server.auth import verify_api_key as default_verify_api_key
from server.tool_runtime import Services

_UNPUBLISHED_ISSUER_URL = AnyHttpUrl("http://localhost/")

# One decoded control byte may occupy six JSON bytes (``\u00XX``); leave 1 MiB for the MCP envelope.
_MAX_REQUEST_BODY_BYTES = SourceLoader.DEFAULT_MAX_BYTES * 6 + 1024 * 1024


class ArcApiKeyVerifier(TokenVerifier):
    """Bridge MCP Bearer auth to ArcReel's existing API Key verifier."""

    def __init__(
        self, verify_api_key: Callable[[str], Awaitable[dict[str, Any] | None]] = default_verify_api_key
    ) -> None:
        self._verify_api_key = verify_api_key

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token.startswith(API_KEY_PREFIX):
            return None
        payload = await self._verify_api_key(token)
        if payload is None:
            return None
        return AccessToken(token=token, client_id=payload["sub"], scopes=["arcreel"])


def build_remote_mcp_server(
    *,
    projects: ProjectManager | None = None,
    services: Services | None = None,
    token_verifier: TokenVerifier | None = None,
) -> FastMCP:
    """Build one restart-safe MCP server instance for the host lifespan."""
    if services is not None:
        if projects is not None and projects.data_root.resolve() != services.projects.data_root.resolve():
            raise ValueError("projects and services.projects must share the same project root")
        projects = services.projects
    else:
        projects = projects or get_project_manager()
        services = Services.defaults(projects)

    return FastMCP(
        "arcreel",
        tools=remote_tools(AGENT_TOOLSET, projects=projects, services=services),
        token_verifier=token_verifier or ArcApiKeyVerifier(),
        # ArcReel only accepts static arc- API Keys and has no OAuth authorization server (ADR 0065), so it does not
        # declare RFC 9728 protected resource metadata: the MCP spec requires the metadata to list at least one
        # authorization server, and declaring it would only lead discovery clients into an OAuth flow doomed to fail.
        # Without resource_server_url, a 401 returns only a plain Bearer challenge; issuer_url is a required SDK field
        # and only appears externally when auth routes are registered or metadata is declared, neither of which
        # happens here.
        auth=AuthSettings(
            issuer_url=_UNPUBLISHED_ISSUER_URL,
            resource_server_url=None,
            required_scopes=["arcreel"],
        ),
        stateless_http=True,
        streamable_http_path="/",
        json_response=False,
        max_request_body_size=_MAX_REQUEST_BODY_BYTES,
        # The endpoint enforces an arc- API Key on every request, and that key never lives in the browser as a cookie
        # / session, so requests rebound to this endpoint get no credentials and can only receive 401 -- a Host
        # allowlist is no security boundary here and would only block legitimate deployments; Host ownership is
        # handled by the reverse proxy and the deployment setup. Cross-origin protection for browser clients is
        # handled at a single point by the app-level CORSMiddleware (CORS_ORIGINS, see server/cors_config.py). Turning
        # this switch off does not affect the SDK's Content-Type check on POST.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


class RemoteMCPHost:
    """Stable ASGI mount whose one-shot SDK manager is rebuilt per host lifespan."""

    def __init__(self, server_factory: Callable[[], FastMCP] = build_remote_mcp_server) -> None:
        self._server_factory = server_factory
        self._app: Any | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._app is None:
            await PlainTextResponse("MCP server is not running", status_code=503)(scope, receive, send)
            return
        await self._app(scope, receive, send)

    @asynccontextmanager
    async def run(self) -> AsyncGenerator[None]:
        server = self._server_factory()
        child_app = server.streamable_http_app()
        async with server.session_manager.run():
            self._app = child_app
            try:
                yield
            finally:
                self._app = None


remote_mcp_host = RemoteMCPHost()

REMOTE_MCP_PATH = "/mcp"


class _MountPrefixEndpoint:
    """Hand the mount prefix itself (no trailing slash) to the same sub-app with Mount's child scope, instead of a 307
    redirect.

    Consistent with Starlette ``Mount``: ``path`` keeps the full path and only the prefix is merged into
    ``root_path``; the sub-app strips the prefix itself via ``get_route_path``. If ``path`` were changed to ``"/"``,
    it would not match ``Mount``'s child scope.
    """

    def __init__(self, prefix: str, app: ASGIApp) -> None:
        self._prefix = prefix
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        root_path = scope.get("root_path", "")
        child_scope = {
            **scope,
            "app_root_path": scope.get("app_root_path", root_path),
            "root_path": root_path + self._prefix,
            "path": scope["path"] + "/",
        }
        if "raw_path" in scope:
            child_scope["raw_path"] = scope["raw_path"] + b"/"
        await self._app(child_scope, receive, send)


def mount_remote_mcp(app: Starlette, mcp_app: ASGIApp) -> None:
    """Mount the remote MCP endpoint at ``/mcp``.

    The MCP spec treats ``/mcp`` without a trailing slash as the canonical endpoint form, so it is handled directly
    here instead of returning 307: some clients do not follow POST redirects, and under reverse-proxy subpath
    deployments a relative ``Location`` also escapes the prefix. ``/mcp/`` stays as a compatibility entry point.
    """
    app.router.routes.extend(
        [
            Route(REMOTE_MCP_PATH, _MountPrefixEndpoint(REMOTE_MCP_PATH, mcp_app), include_in_schema=False),
            Mount(REMOTE_MCP_PATH, mcp_app),
        ]
    )


__all__ = [
    "REMOTE_MCP_PATH",
    "ArcApiKeyVerifier",
    "RemoteMCPHost",
    "build_remote_mcp_server",
    "mount_remote_mcp",
    "remote_mcp_host",
]
