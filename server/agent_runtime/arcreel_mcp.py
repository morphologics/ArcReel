"""In-process MCP server for ArcReel Agent sessions.

Tool handlers run in the server main process (not inside the Agent sandbox), so they can read the ArcReel database
and call provider HTTP without opening holes in ``filesystem.denyRead`` / the network allowlist. Each session builds
a server with its own project; all tools come from the Agent toolset declarations and are exposed by the embedded
adapter.
"""

from __future__ import annotations

from pathlib import Path

from claude_agent_sdk import McpSdkServerConfig

from lib.db.base import DEFAULT_USER_ID
from lib.generation.generation_queue_client import batch_enqueue_and_wait
from lib.project.project_manager import ProjectManager, get_project_manager
from server.agent_toolset.embedded import embedded_server
from server.agent_toolset.toolset import AGENT_TOOLSET
from server.tool_runtime import CallerContext, ProjectScope, Services


def build_arcreel_mcp_server(
    *,
    project_name: str,
    data_root: Path,
    user_id: str = DEFAULT_USER_ID,
) -> McpSdkServerConfig:
    """Build an in-process MCP server exposing all ArcReel tools for the session's project; generation tools wait for
    the batch's terminal state before returning.
    """
    projects = get_project_manager()
    if projects.data_root.resolve() != data_root.resolve():
        projects = ProjectManager(data_root)
    return embedded_server(
        AGENT_TOOLSET,
        name="arcreel",
        version="1.0.0",
        scope=ProjectScope(project_name=project_name, data_root=data_root),
        caller=CallerContext(user_id=user_id, source="embedded", batch_waiter=batch_enqueue_and_wait),
        services=Services.defaults(projects),
    )


__all__ = ["build_arcreel_mcp_server"]
