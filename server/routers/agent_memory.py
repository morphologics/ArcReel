"""Two symmetric REST routes for agent memory: user memory and project memory.

The interface shape of both memory levels is identical; the only difference is where the memory directory is derived
from: user memory is derived from ``CurrentUser.id`` (the URL carries no user_id, currently always ``default``), and
project memory from the project directory. The two sets of endpoints therefore share the same handling logic, each
only providing its own ``AgentMemoryStore``.

Split into two APIRouters rather than one: the write methods of project memory need
``require_project_migration_ok``, and that dependency takes the project from the route's ``project_name`` path
parameter, so mounting it on the user memory routes, which lack that parameter, would raise RuntimeError directly.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from lib.agent.agent_memory_store import AgentMemoryStore
from lib.infra.api_errors import BadRequestError, NotFoundError
from lib.infra.async_thread import run_sync_transaction
from lib.project.project_manager import get_project_manager
from server.auth import CurrentUser, CurrentUserInfo

user_router = APIRouter(prefix="/agent/memory")
project_router = APIRouter(prefix="/projects/{project_name}/agent-memory")

#: Media type of the memory body. The write side does not check Content-Type: the body is plain Markdown text, and
#: whether the client labels it text/markdown or text/plain does not change what is written to disk.
_TEXT_MEDIA_TYPE = "text/plain; charset=utf-8"


def _user_store(user: CurrentUserInfo) -> AgentMemoryStore:
    return AgentMemoryStore(get_project_manager().layout.user_memory_dir(user.id))


def _project_store(project_name: str) -> AgentMemoryStore:
    manager = get_project_manager()
    try:
        project_dir = manager.get_project_path(project_name)
    except ValueError as exc:
        raise BadRequestError("invalid_project_name", name=project_name) from exc
    except FileNotFoundError as exc:
        raise NotFoundError("project_not_found", name=project_name) from exc
    return AgentMemoryStore.for_project(project_dir)


async def _run(build_store: Callable[[], AgentMemoryStore], action: Callable[[AgentMemoryStore], Any]) -> Any:
    """Build the store and do the disk operations in a thread: project directory resolution and memory reads/writes are
    blocking I/O.
    """
    return await run_sync_transaction(lambda: action(build_store()))


def _text_response(content: bytes) -> Response:
    return Response(content=content, media_type=_TEXT_MEDIA_TYPE)


@user_router.get("")
async def list_user_memory(user: CurrentUser):
    """列出当前用户的记忆目录内容。"""
    return await _run(lambda: _user_store(user), lambda store: store.overview())


@user_router.get("/files/{filename}")
async def read_user_memory_file(filename: str, user: CurrentUser):
    """读取当前用户的单个记忆文件。"""
    return _text_response(await _run(lambda: _user_store(user), lambda store: store.read(filename)))


@user_router.put("/files/{filename}")
async def write_user_memory_file(filename: str, request: Request, user: CurrentUser):
    """幂等写入当前用户的单个记忆文件。"""
    content = await request.body()
    await _run(lambda: _user_store(user), lambda store: store.write(filename, content))
    return {"name": filename}


@user_router.delete("/files/{filename}")
async def delete_user_memory_file(filename: str, user: CurrentUser):
    """删除当前用户的单个记忆文件。"""
    await _run(lambda: _user_store(user), lambda store: store.delete(filename))
    return {"name": filename}


@user_router.post("/clear")
async def clear_user_memory(user: CurrentUser):
    """清空当前用户的整个记忆目录。"""
    await _run(lambda: _user_store(user), lambda store: store.clear())
    return {"cleared": True}


@project_router.get("")
async def list_project_memory(project_name: str):
    """列出项目的记忆目录内容。"""
    return await _run(lambda: _project_store(project_name), lambda store: store.overview())


@project_router.get("/files/{filename}")
async def read_project_memory_file(project_name: str, filename: str):
    """读取项目的单个记忆文件。"""
    return _text_response(await _run(lambda: _project_store(project_name), lambda store: store.read(filename)))


@project_router.put("/files/{filename}")
async def write_project_memory_file(project_name: str, filename: str, request: Request):
    """幂等写入项目的单个记忆文件。"""
    content = await request.body()
    await _run(lambda: _project_store(project_name), lambda store: store.write(filename, content))
    return {"name": filename}


@project_router.delete("/files/{filename}")
async def delete_project_memory_file(project_name: str, filename: str):
    """删除项目的单个记忆文件。"""
    await _run(lambda: _project_store(project_name), lambda store: store.delete(filename))
    return {"name": filename}


@project_router.post("/clear")
async def clear_project_memory(project_name: str):
    """清空项目的整个记忆目录。"""
    await _run(lambda: _project_store(project_name), lambda store: store.clear())
    return {"cleared": True}
