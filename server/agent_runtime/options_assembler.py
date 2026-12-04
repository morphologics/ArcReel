"""SDK options assembler: holds dependencies, allows I/O, and asynchronously builds ClaudeAgentOptions.

Extracted from SessionManager: all the assembly duties "collected on the spot" at session cold start/reconnect -- DB
credential injection (real Anthropic values + empty-value overrides for other providers), prompt variant and project
context assembly, the various PreToolUse/PostToolUse hook factories (including the JSON validation hook), and
compiling AgentAccessPolicy's settings and wiring its ruling adapter. The I/O split with AgentAccessPolicy follows
one criterion: static rules with zero I/O belong to the policy; assembly whose job is reading the DB / scanning disk
on the spot when opening a session is allowed I/O and belongs to this class.

The access rules themselves are not in this class -- the policy is fetched fresh on every build via
``access_policy_provider``, and after ``configure_sandbox_runtime`` swaps in a whole new policy it takes effect
immediately for all later sessions.
"""

import asyncio
import inspect
import json
import logging
import os
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from arcreel_catalog_core import ReasoningEffort
from lib.agent.agent_memory_index import INDEX_FILENAME, truncate_memory_index
from lib.agent.agent_memory_paths import is_valid_memory_user_id, project_memory_dir
from lib.agent.agent_session_store import (
    is_known_session_store_mode,
    session_store_flush_mode,
    session_store_mode,
)
from lib.agent.agent_session_store.store import DbSessionStore
from lib.agent.credential_tiers import AgentPricing
from lib.agent.session_config import sdk_reasoning_options
from lib.db.base import DEFAULT_USER_ID
from lib.db.engine import async_session_factory as default_async_session_factory
from lib.i18n import DEFAULT_LOCALE, LOCALE_LANGUAGE_MAP
from lib.infra.async_thread import run_sync_transaction
from lib.infra.data_root_layout import DataRootLayout
from lib.prompts.prompt_templates.builtin import builtin_templates
from server.agent_runtime.agent_access_policy import AgentAccessPolicy
from server.agent_runtime.arcreel_mcp import build_arcreel_mcp_server
from server.auth import EMBEDDED_AGENT_SUB, create_token, is_auth_enabled

logger = logging.getLogger(__name__)

from claude_agent_sdk import ClaudeAgentOptions, McpSdkServerConfig
from claude_agent_sdk.types import HookEvent, HookMatcher, SettingSource, SystemPromptPreset

SDK_AVAILABLE = True
_EMBEDDED_AGENT_TOKEN_EXPIRY_SECONDS = 15 * 60
# Max bytes of a single NDJSON line on CLI stdout (does not constrain the direction of the SDK writing to stdin). The
# SDK default is 1 MiB; crossing it raises CLIJSONDecodeError, killing the message reader and hanging the session.
# Requests with attached images hit this line twice: replay-user-messages makes the CLI echo back the user message
# with base64 images as is, and the tool_result of Read reading an image goes through the same stdout. Sized by our
# own load -- 5 images × 1.5 MB source × 4/3 base64 ≈ 10 MB, take 32 MiB for headroom. There is no official
# recommended value.
CLI_STDOUT_MAX_BUFFER_BYTES = 32 * 1024 * 1024


class AgentEnv(dict[str, str]):
    """注入 ``ClaudeAgentOptions.env`` 的环境变量，并带着注入凭证的计价依据快照。

    记账按会话连接时注入的凭证及其当时的倍率与档位绑定计价（docs/adr/0027、docs/adr/0102），快照随 env 一起交给
    会话层；没有生效凭证、env 回退到系统设置时为默认值。
    """

    def __init__(self, env: dict[str, str], *, agent_pricing: AgentPricing) -> None:
        super().__init__(env)
        self.agent_pricing = agent_pricing


def agent_pricing_of(options: object) -> AgentPricing:
    """Pricing basis of the Agent credential injected into session options; defaults when env is not an
    :class:`AgentEnv`.
    """
    env = getattr(options, "env", None)
    return env.agent_pricing if isinstance(env, AgentEnv) else AgentPricing()


async def load_provider_env_overrides(
    *,
    credential_id: int | None = None,
    main_model: str | None = None,
) -> dict[str, str]:
    """Build the options.env injection dict and return :class:`AgentEnv`.

    - ANTHROPIC_* take real values from the given credential (or the default active credential); ``main_model`` only
      overrides the main conversation model
    - All other provider env vars are overridden with empty values (defensive fallback)

    ``env_keys`` is the single source of truth for the list of env var names; the SDK subprocess only accepts env
    auth, and the parent process environment is external input, so real-value injection and empty-value containment
    are a permanent mechanism, not tech debt (see ADR).
    """
    from lib.config.env_keys import OTHER_PROVIDER_ENV_KEYS
    from lib.config.service import build_anthropic_env
    from lib.db import async_session_factory

    async with async_session_factory() as session:
        if credential_id is None and main_model is None:
            anthropic = await build_anthropic_env(session)
        else:
            anthropic = await build_anthropic_env(session, credential_id=credential_id, main_model=main_model)

    result = AgentEnv(anthropic.env, agent_pricing=anthropic.pricing)
    for key in OTHER_PROVIDER_ENV_KEYS:
        result[key] = ""
    return result


def _resolve_and_read_text(project_cwd: Path, file_path: str) -> tuple[Path, str]:
    """Resolve the file path received by a hook (relative paths against the project cwd) and read its UTF-8 text."""
    p = Path(file_path)
    resolved = (project_cwd / p).resolve() if not p.is_absolute() else p.resolve()
    return resolved, resolved.read_text(encoding="utf-8")


class OptionsAssembler:
    """Assemble the dependencies collected on the spot when opening a session into ClaudeAgentOptions.

    Constructor parameters come in two kinds: static dependencies (``data_root`` / ``allowed_tools`` /
    ``setting_sources``) are fixed at instantiation; dependencies that change at runtime are fetched fresh on every
    build through provider callbacks -- ``access_policy_provider`` (``configure_sandbox_runtime`` swaps it
    wholesale) and ``max_turns_provider`` (``refresh_config`` rewrites it). ``resolve_project_cwd`` is injected by
    SessionManager (project name validation/scoping is the session management side's job).

    ``session_factory_provider`` / ``user_id_provider`` likewise use callbacks rather than construction-time
    snapshots: the store is built from the values at the first ``build_session_store`` and cached, matching the
    timing at which ``_build_session_store`` lazily read SessionManager attributes before extraction -- so usage
    records (reading ``_user_id`` live) and the transcript store do not land in different per-user namespaces.
    """

    def __init__(
        self,
        *,
        data_root: Path,
        allowed_tools: Sequence[str],
        setting_sources: Sequence[SettingSource],
        access_policy_provider: Callable[[], AgentAccessPolicy],
        max_turns_provider: Callable[[], int | None],
        resolve_project_cwd: Callable[[str], Path],
        provider_env_loader: Callable[[], Awaitable[dict[str, str]]] | None = None,
        session_factory_provider: Callable[[], Any] | None = None,
        user_id_provider: Callable[[], str] | None = None,
    ) -> None:
        self.data_root = Path(data_root)
        self.layout = DataRootLayout(self.data_root)
        self._allowed_tools = list(allowed_tools)
        self._setting_sources = list(setting_sources)
        self._access_policy_provider = access_policy_provider
        self._max_turns_provider = max_turns_provider
        self._resolve_project_cwd = resolve_project_cwd
        self._provider_env_loader = provider_env_loader
        self._session_factory_provider = session_factory_provider or (lambda: None)
        self._user_id_provider = user_id_provider or (lambda: DEFAULT_USER_ID)
        # Session store singleton cache: one per assembler, so a store is not created on every build.
        self._cached_session_store: DbSessionStore | None = None
        self._session_store_resolved = False

    async def build_provider_env_overrides(
        self,
        *,
        credential_id: int | None = None,
        main_model: str | None = None,
    ) -> dict[str, str]:
        """DB credential injection entry. Defaults to the module-level ``load_provider_env_overrides`` (fetched from
        the module global so tests can patch it); if ``provider_env_loader`` is injected at construction, the
        injected source is used instead.
        """
        loader: Any = self._provider_env_loader or load_provider_env_overrides
        params = inspect.signature(loader).parameters
        kwargs: dict[str, Any] = {}
        accepts_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        if credential_id is not None and ("credential_id" in params or accepts_varkw):
            kwargs["credential_id"] = credential_id
        if main_model is not None and ("main_model" in params or accepts_varkw):
            kwargs["main_model"] = main_model
        result = await loader(**kwargs)
        explicit_main = (main_model or "").strip()
        if explicit_main and isinstance(result, dict):
            result["ANTHROPIC_MODEL"] = explicit_main
        return result

    async def _build_append_prompt(self, project_name: str, locale: str = DEFAULT_LOCALE) -> str:
        """Build the append portion for SystemPromptPreset.

        Combines the locale language regulation, the session-invariant project
        context (identity, cwd, operating rules) and the user-memory segment.
        Mutable project metadata is not included here — it lives in project.json
        and is read on demand. The project's CLAUDE.md (mode variant projected
        into the cwd, carrying the Agent persona) is auto-loaded by the SDK via
        setting_sources=["project"].
        """
        lang = LOCALE_LANGUAGE_MAP.get(locale, LOCALE_LANGUAGE_MAP[DEFAULT_LOCALE])  # YouReel: default locale (upstream "中文")
        parts = [builtin_templates.render("text/agent_language_rule", lang=lang)]

        project_context = await asyncio.to_thread(self._build_project_context, project_name)
        if project_context:
            parts.append(project_context)

        user_memory = await self._build_user_memory_section()
        if user_memory:
            parts.append(user_memory)

        return "\n\n".join(parts)

    async def _build_user_memory_section(self) -> str:
        """User memory section: directory location, two-level routing rules, how to read and write, plus the truncated
        index.

        Native auto memory only knows the single project memory directory; the existence of user memory and the
        two-level routing rules are the two things it cannot know, so only these two are added; categories, format
        and write criteria are all carried by the native system prompt. When the index is missing or empty the index
        bullet is omitted -- injecting an empty index would make the Agent think "nothing was recorded before",
        which is not the same as "the directory has not been created yet".

        The assembly phase does not create the directory: the first write is done by the Agent or the memory REST
        API, and if nothing can be read it is treated as absent. When ``user_id`` is invalid the whole section is
        omitted, in line with ``AgentAccessPolicy``'s fail-closed -- for a directory the fence does not allow, no
        write guidance should be given either.
        """
        user_id = self._user_id_provider()
        if not is_valid_memory_user_id(user_id):
            logger.error("user_id is not a single path segment; omitting the user memory section: %r", user_id)
            return ""

        memory_dir = self.layout.user_memory_dir(user_id)
        index = truncate_memory_index(await self._read_user_memory_index(memory_dir))

        lines = [
            "## 用户记忆",
            "",
            "除项目记忆（auto memory，随本项目）外，你还有一份**用户记忆**：属于当前用户本人，"
            f"对 ta 的所有项目生效，目录 `{memory_dir.as_posix()}`。文件结构与维护方式同项目记忆。",
            "",
            "- **分级**：对用户所有项目都成立的偏好写入用户记忆；只对本项目成立的留在项目记忆；拿不准留项目记忆",
            "- **读写**：用 Read / Write / Edit / Glob / Grep 直接读写该目录下的文件；Bash 读写不了该目录",
        ]
        if index:
            lines.append(f"- **索引**：以下是用户记忆的 `{INDEX_FILENAME}`，你以往会话留下的笔记")
            lines.append("")
            lines.append(index)
        return "\n".join(lines)

    @staticmethod
    async def _read_user_memory_index(memory_dir: Path) -> str:
        """Read the user memory index; a missing directory/file, unreadable file or non-UTF-8 content all count as an
        empty index.

        The read is offloaded to a thread: assembly runs on the event loop, and although the index is small it lives
        under the data root, which may be a network drive.

        Encoding errors are swallowed like I/O errors: users can edit the index file directly, and saving it back as
        non-UTF-8 would make ``read_text`` raise ``UnicodeDecodeError`` -- letting it bubble up would mean one note
        saved in the wrong encoding from a text editor blocks every session. Not switching to ``errors="replace"``:
        content wholly misencoded like GBK cannot be turned back into readable text, and injecting a block of
        garbage is worse than omitting the index.
        """
        index_path = memory_dir / INDEX_FILENAME
        try:
            return await asyncio.to_thread(index_path.read_text, encoding="utf-8")
        except FileNotFoundError:
            return ""
        except (OSError, UnicodeDecodeError):
            logger.exception("Failed to read the user memory index; assembling this session with an empty index: %s", index_path)
            return ""

    def _build_project_context(self, project_name: str) -> str:
        """Build session-invariant project context for the system prompt.

        Holds only facts that cannot change within a session: project identity,
        cwd, and static operating rules. Mutable metadata (title, style,
        overview, ...) lives in project.json and is read on demand by the agent
        and tools — never baked into the session-fixed system prompt.
        """
        try:
            project_cwd = self._resolve_project_cwd(project_name)
        except (ValueError, FileNotFoundError):
            return ""

        parts = [
            "## 当前项目上下文",
            "",
            f"- 项目标识：{project_name}",
            f"- 项目目录（即当前工作目录 cwd）：{project_cwd.as_posix()}",
            "- 项目元数据（标题、风格、概述等）存于 project.json，需要时读取。",
            "- Bash 命令必须写在单行，禁止使用 `\\` 换行，JSON 参数使用紧凑格式。",
        ]
        return "\n".join(parts)

    def build_session_store(self) -> DbSessionStore | None:
        """Return a cached per-user DbSessionStore, or None when env disables it.

        Set ARCREEL_SDK_SESSION_STORE=off to roll back to SDK's filesystem path.
        The result is cached on first call so every session shares one instance
        instead of allocating a fresh store per ``build`` invocation.
        """
        if self._cached_session_store is not None or self._session_store_resolved:
            return self._cached_session_store

        mode = session_store_mode()
        store: DbSessionStore | None
        if mode == "off":
            store = None
        else:
            if not is_known_session_store_mode(mode):
                logger.warning("Unknown ARCREEL_SDK_SESSION_STORE=%r; defaulting to db", mode)
            factory = self._session_factory_provider() or default_async_session_factory
            store = DbSessionStore(factory, user_id=self._user_id_provider())
        self._cached_session_store = store
        self._session_store_resolved = True
        return store

    async def build(
        self,
        project_name: str,
        resume_id: str | None = None,
        can_use_tool: Callable[[str, dict[str, Any], Any], Any] | None = None,
        locale: str = DEFAULT_LOCALE,
        stderr: Callable[[str], None] | None = None,
        session_id: str | None = None,
        credential_id: int | None = None,
        model: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> Any:
        """Build ClaudeAgentOptions for a session.

        ``stderr`` is the only way to get the real error when the SDK subprocess exits non-zero
        (``ProcessError.stderr`` is hard-coded to a placeholder inside the SDK); the upper layer should wrap the
        lines accumulated by the callback into ``AgentStartupError`` and pass them through when session startup
        fails.

        ``session_id`` opens a brand-new session with a preset id (no history to resume) and is mutually exclusive
        with ``resume_id`` -- the SDK only allows both under ``fork_session``.

        Build ClaudeAgentOptions for a session.
        """
        if not SDK_AVAILABLE:
            raise RuntimeError("claude_agent_sdk is not installed")
        if resume_id is not None and session_id is not None:
            raise ValueError("resume_id and session_id are mutually exclusive")

        policy = self._access_policy_provider()

        project_cwd = await asyncio.to_thread(self._resolve_project_cwd, project_name)

        # Build PreToolUse hooks — file access control MUST use hooks because
        # Read/Glob/Grep are matched by allow rules (step 4 in the SDK
        # permission chain) before reaching can_use_tool (step 5).  Hooks
        # (step 1) fire for ALL tool calls and can override allow rules.
        hooks: dict[HookEvent, list[HookMatcher]] | None = None
        hook_callbacks: list[Any] = [
            self._subagent_tool_hook,
            self._build_file_access_hook(project_cwd),
        ]
        if can_use_tool is not None:
            # Official Python SDK guidance: keep stream open when using
            # can_use_tool.
            hook_callbacks.insert(0, self._keep_stream_open_hook)

        # Shared dict: PreToolUse saves file backup, PostToolUse restores
        # on corruption.  Keyed by tool_use_id.
        json_backups: dict[str, tuple[Path, str]] = {}

        hooks = {
            "PreToolUse": [
                HookMatcher(matcher=None, hooks=hook_callbacks, on_failure="block"),
                HookMatcher(
                    matcher="Bash",
                    # Only attached to the Bash matcher of PreToolUse, reading tool_input from the dict that event
                    # actually passes; the SDK's HookCallback declares its parameter as the union of all event inputs
                    hooks=[self._bash_env_scrub_hook],  # type: ignore[list-item]  # 只挂在 PreToolUse 的 Bash 匹配器上，按该事件实际传入的 dict 读 tool_input；SDK 的 HookCallback 以全部事件输入的联合声明参数
                    on_failure="block",
                ),
                HookMatcher(
                    matcher="Write|Edit",
                    hooks=[
                        self._build_json_validation_hook(project_cwd, json_backups),
                    ],
                ),
            ],
            "PostToolUse": [
                HookMatcher(
                    matcher="Write|Edit",
                    hooks=[
                        self._build_json_post_validation_hook(project_cwd, json_backups),
                    ],
                ),
            ],
        }

        provider_env = await self.build_provider_env_overrides(credential_id=credential_id, main_model=model)
        provider_env.update(
            {
                "ARCREEL_EMBEDDED_AGENT": "1",
                # Subscribe to session_state_changed frames: after a background subagent finishes, the CLI keeps
                # reporting running while it still owes a turn, the same basis the SDK uses to decide whether a run
                # has ended; the session layer uses it to decide whether it can disconnect the CLI.
                "CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS": "1",
                "ARCREEL_API_BASE": (os.environ.get("ARCREEL_API_BASE") or "http://127.0.0.1:1241/api/v1").rstrip("/"),
                "ARCREEL_API_TOKEN": (
                    create_token(EMBEDDED_AGENT_SUB, expiry_seconds=_EMBEDDED_AGENT_TOKEN_EXPIRY_SECONDS)
                    if is_auth_enabled()
                    else ""
                ),
            }
        )
        user_id = self._user_id_provider()

        def _build_sandbox_and_mcp_server() -> tuple[dict[str, Any], McpSdkServerConfig]:
            # Both scan disk/create directories (sandbox sensitive path resolution, the MCP service's ProjectManager),
            # so they are offloaded to a thread together.
            sandbox = policy.build_sandbox_settings(project_cwd)
            # Built-in ArcReel in-process MCP server -- the handler runs in the main process, bypassing the sandbox.
            server = build_arcreel_mcp_server(project_name=project_name, data_root=self.data_root, user_id=user_id)
            return sandbox, server

        sandbox_typed, arcreel_server = await asyncio.to_thread(_build_sandbox_and_mcp_server)

        # Windows fallback: with the sandbox off, the Bash family is stripped out of allowed_tools, letting
        # _can_use_tool take over prefix allowlist matching.
        allowed_tools = policy.filter_allowed_tools(self._allowed_tools)
        allowed_tools.append("mcp__arcreel__*")

        cli_model = (model or "").strip() or None
        thinking_opt, effort_opt = sdk_reasoning_options(reasoning_effort)

        return ClaudeAgentOptions(
            cwd=str(project_cwd),
            setting_sources=self._setting_sources,
            # Project memory: redirect native auto memory's directory from "derived from the git repo root" to inside
            # the project directory, otherwise all ArcReel projects on the same machine and the developer's
            # interactive sessions would share one MEMORY.md. Passed as a JSON string rather than a materialized
            # settings file: the path changes per session, and writing it to disk would clash with the profile
            # manifest's "built-in files unchanged" check (ADR 0074). The settings land in the flag settings layer,
            # which takes priority over the project's .claude/settings.json; the SDK then merges ``sandbox`` into the
            # same JSON. autoMemoryEnabled is not set explicitly: native default is on.
            settings=json.dumps({"autoMemoryDirectory": str(project_memory_dir(project_cwd))}),
            allowed_tools=allowed_tools,
            max_turns=self._max_turns_provider(),
            model=cli_model,
            thinking=thinking_opt,  # type: ignore[arg-type]  # the ThinkingConfigDisabled literal dict matches the SDK type contract
            effort=effort_opt,
            system_prompt=SystemPromptPreset(
                type="preset",
                preset="claude_code",
                append=await self._build_append_prompt(project_name, locale=locale),
                # Record the system prompt on the session's first turn and reuse it as is on every later turn
                # (including resume): changes in dynamic sections like memory no longer break the prompt cache. The
                # cost is that append is fixed within the session, and resume does not rebuild it for a new locale.
                snapshot=True,
            ),
            include_partial_messages=True,
            max_buffer_size=CLI_STDOUT_MAX_BUFFER_BYTES,
            # Only with this switch does the CLI replay user messages received on stdin to stdout with a uuid. Without
            # it the replay copies never appear: neither echo dedup nor user message identity mapping would trigger.
            extra_args={"replay-user-messages": None},
            resume=resume_id,
            session_id=session_id,
            can_use_tool=can_use_tool,
            hooks=hooks,
            mcp_servers={"arcreel": arcreel_server},
            session_store=self.build_session_store(),
            session_store_flush=session_store_flush_mode(),
            # The SDK's SandboxSettings TypedDict does not declare the filesystem substructure; the CLI accepts it
            # passed through as JSON
            sandbox=sandbox_typed,  # type: ignore[arg-type]  # SDK 的 SandboxSettings TypedDict 未声明 filesystem 子结构，CLI 按 JSON 透传接受
            env=provider_env,
            stderr=stderr,
        )

    @staticmethod
    async def _keep_stream_open_hook(
        _input_data: dict[str, Any], _tool_use_id: str | None, _context: Any
    ) -> dict[str, bool]:
        """Required keep-alive hook for Python can_use_tool callback."""
        return {"continue_": True}

    async def _subagent_tool_hook(
        self,
        input_data: dict[str, Any],
        _tool_use_id: str | None,
        _context: Any,
    ) -> dict[str, Any]:
        """SDK wrapper for the read-only subagent tool list (``AgentAccessPolicy.check_subagent_tool``).

        Tool calls inside a subagent carry ``agent_type`` in the hook input; the main conversation does not and is
        not bound by this list.
        """
        deny_reason = self._access_policy_provider().check_subagent_tool(
            input_data.get("agent_type"), str(input_data.get("tool_name") or "")
        )
        if deny_reason is None:
            return {"continue_": True}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": deny_reason,
            },
        }

    async def _bash_env_scrub_hook(
        self,
        input_data: dict[str, Any],
        _tool_use_id: str | None,
        _context: Any,
    ) -> dict[str, Any]:
        """Bash secret-stripping hook (SDK wrapper): for the transform semantics and the constraint that the Windows
        fallback skips wrapping, see ``AgentAccessPolicy.wrap_bash_command_for_env_scrub``.

        Only returns ``updatedInput``, not ``permissionDecision``: the PreToolUse hook is step 1 of the permission
        chain, and ``allow`` would short-circuit all later steps (including ``_can_use_tool``). With the sandbox
        enabled, Bash is in allowed_tools and the wrapped command is allowed by the allow rule; the permission
        decision is always left to later steps in the chain. When not wrapping (Windows fallback / empty command) it
        simply continues, and the original command falls to ``_can_use_tool`` for allowlist matching.
        """
        tool_input = input_data.get("tool_input") or {}
        wrapped = self._access_policy_provider().wrap_bash_command_for_env_scrub(tool_input.get("command"))
        if wrapped is None:
            return {"continue_": True}
        updated_input = {**tool_input, "command": wrapped}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": updated_input,
            },
        }

    def _build_file_access_hook(
        self,
        project_cwd: Path,
    ) -> Callable[..., Any]:
        """Build a PreToolUse hook callback that enforces file access control.

        PreToolUse hooks are step 1 in the SDK permission chain and fire for
        **every** tool call, including Read/Glob/Grep which would otherwise
        be auto-approved by allow rules at step 4.
        """

        async def _file_access_hook(
            input_data: dict[str, Any],
            _tool_use_id: str | None,
            _context: Any,
        ) -> dict[str, Any]:
            policy = self._access_policy_provider()
            tool_name = input_data.get("tool_name", "")
            path_tools = policy.PATH_TOOLS
            if tool_name not in path_tools:
                return {"continue_": True}

            tool_input = input_data.get("tool_input", {})
            path_key = path_tools[tool_name]
            file_path = tool_input.get(path_key)

            if file_path:
                allowed, deny_reason = await asyncio.to_thread(
                    policy.check_path_access,
                    file_path,
                    tool_name,
                    project_cwd,
                    # Fetched fresh like the policy: user_id decides the user memory directory and changes with the
                    # session's owner.
                    user_id=self._user_id_provider(),
                )
                if not allowed:
                    return {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": deny_reason,
                        },
                    }

            return {"continue_": True}

        return _file_access_hook

    def _build_json_validation_hook(
        self,
        project_cwd: Path,
        json_backups: dict[str, tuple[Path, str]] | None = None,
    ) -> Callable[..., Any]:
        """Build a PreToolUse hook that blocks Write/Edit when the result would
        produce invalid JSON.

        For Edit: reads the current file, simulates the string replacement, and
        validates the result with ``json.loads()``.
        For Write: validates the ``content`` parameter directly.

        When *json_backups* is provided, the hook saves the current file
        content before the edit so the PostToolUse hook can restore it if
        the actual result turns out to be invalid.

        Returns ``permissionDecision: "deny"`` to block the operation before it
        executes, giving the agent a chance to fix its input and retry.
        """

        async def _json_validation_hook(
            input_data: dict[str, Any],
            _tool_use_id: str | None,
            _context: Any,
        ) -> dict[str, Any]:
            tool_name = input_data.get("tool_name", "")
            tool_input = input_data.get("tool_input", {})

            file_path = tool_input.get("file_path", "")
            if not file_path or not file_path.endswith(".json"):
                return {}

            # --- Reject curly/smart quotes that would corrupt JSON ---
            _CURLY_QUOTES = "“”„‟"  # ""„‟

            def _has_curly_quotes(text: str) -> bool:
                """Return True if *text* contains Unicode curly/smart quotes."""
                return any(ch in _CURLY_QUOTES for ch in text)

            # --- Simulate the result without touching the file ---
            simulated: str | None = None

            if tool_name == "Write":
                simulated = tool_input.get("content")
                logger.info(
                    "JSON validation hook: tool=Write file=%s content_len=%s",
                    file_path,
                    len(simulated) if simulated else 0,
                )
            elif tool_name == "Edit":
                old_string = tool_input.get("old_string", "")
                new_string = tool_input.get("new_string", "")
                if not old_string:
                    logger.info(
                        "JSON validation hook: tool=Edit file=%s skip=old_string empty",
                        file_path,
                    )
                    return {}

                # Detect curly quotes early — Claude Code may normalise
                # old_string internally (allowing the edit to succeed) while
                # the hook's exact-match ``old_string not in current`` check
                # below would skip validation, letting curly quotes slip into
                # the file and corrupt JSON.
                if _has_curly_quotes(new_string):
                    curly_found = [f"U+{ord(ch):04X}" for ch in new_string if ch in _CURLY_QUOTES]
                    logger.warning(
                        "PreToolUse JSON validation blocked (curly quotes): file=%s curly=%s",
                        file_path,
                        curly_found[:5],
                    )
                    return {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": (
                                "Operation blocked: new_string contains curly quotes "
                                "(“ or ”), "
                                "which would break the JSON format. "
                                "Replace all curly quotes with standard ASCII "
                                "double quotes (U+0022) and retry."
                            ),
                        },
                    }

                try:
                    resolved, current = await asyncio.to_thread(_resolve_and_read_text, project_cwd, file_path)
                except OSError as read_err:
                    logger.info(
                        "JSON validation hook: tool=Edit file=%s skip=read failed error=%s",
                        file_path,
                        read_err,
                    )
                    return {}

                # Save backup for PostToolUse restore on corruption
                if json_backups is not None and _tool_use_id:
                    json_backups[_tool_use_id] = (resolved, current)

                if old_string not in current:
                    # Edit tool will fail on its own; no need to intervene.
                    logger.info(
                        "JSON validation hook: tool=Edit file=%s skip=old_string not matched old_len=%d new_len=%d file_len=%d",
                        file_path,
                        len(old_string),
                        len(new_string),
                        len(current),
                    )
                    return {}

                replace_all = tool_input.get("replace_all", False)
                if replace_all:
                    simulated = current.replace(old_string, new_string)
                else:
                    simulated = current.replace(old_string, new_string, 1)

                logger.info(
                    "JSON 校验 hook: tool=Edit file=%s matched=True "
                    "old_len=%d new_len=%d simulated_len=%d replace_all=%s",
                    file_path,
                    len(old_string),
                    len(new_string),
                    len(simulated),
                    replace_all,
                )

            if simulated is None:
                return {}

            try:
                json.loads(simulated)
                logger.info(
                    "JSON validation hook: tool=%s file=%s result=valid",
                    tool_name,
                    file_path,
                )
                return {}
            except json.JSONDecodeError as exc:
                logger.warning(
                    "PreToolUse JSON validation blocked: file=%s tool=%s error=%s",
                    file_path,
                    tool_name,
                    exc,
                )
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": (
                            f"Operation blocked: this {tool_name} would turn {file_path} "
                            f"into invalid JSON. Error: {exc}. "
                            "Check your input for unescaped double quotes or other "
                            "JSON syntax problems, fix them and retry."
                        ),
                    },
                }

        return _json_validation_hook

    def _build_json_post_validation_hook(
        self,
        project_cwd: Path,
        json_backups: dict[str, tuple[Path, str]],
    ) -> Callable[..., Any]:
        """Build a PostToolUse hook that validates JSON files after Write/Edit.

        This is a safety net for cases where the PreToolUse simulation fails
        to catch invalid edits (e.g. due to old_string mismatch or escaping
        differences between the hook simulation and the actual Edit tool).

        If the file is invalid JSON after the edit, the hook:
        1. Restores the file from the backup saved by the PreToolUse hook
        2. Returns ``additionalContext`` telling the agent what went wrong
        """

        async def _json_post_validation_hook(
            input_data: dict[str, Any],
            tool_use_id: str | None,
            _context: Any,
        ) -> dict[str, Any]:
            # Top-level guard: unhandled exceptions in hooks interrupt the
            # agent (per SDK docs), so we catch everything and log.
            try:
                return await _json_post_validation_impl(
                    input_data,
                    tool_use_id,
                )
            except Exception:
                logger.exception("PostToolUse JSON validation hook raised an exception")
                return {}

        async def _json_post_validation_impl(
            input_data: dict[str, Any],
            tool_use_id: str | None,
        ) -> dict[str, Any]:
            tool_name = input_data.get("tool_name", "")
            tool_input = input_data.get("tool_input", {})

            file_path = tool_input.get("file_path", "")
            if not file_path or not file_path.endswith(".json"):
                return {}

            # Pop the backup regardless of outcome to avoid memory leaks
            backup = json_backups.pop(tool_use_id, None) if tool_use_id else None

            try:
                _, actual = await asyncio.to_thread(_resolve_and_read_text, project_cwd, file_path)
            except OSError:
                return {}

            try:
                json.loads(actual)
                logger.info(
                    "PostToolUse JSON validation: tool=%s file=%s result=valid",
                    tool_name,
                    file_path,
                )
                return {}
            except json.JSONDecodeError as exc:
                # File is corrupt — restore from backup if available
                restored = False
                if backup:
                    backup_path, backup_content = backup
                    try:
                        await run_sync_transaction(backup_path.write_text, backup_content, encoding="utf-8")
                        restored = True
                        logger.warning(
                            "PostToolUse JSON validation blocked and restored: file=%s tool=%s error=%s backup_restored=True",
                            file_path,
                            tool_name,
                            exc,
                        )
                    except OSError as write_err:
                        logger.error(
                            "PostToolUse JSON backup restore failed: file=%s error=%s",
                            file_path,
                            write_err,
                        )
                else:
                    logger.warning(
                        "PostToolUse JSON validation blocked (no backup): file=%s tool=%s error=%s",
                        file_path,
                        tool_name,
                        exc,
                    )

                if restored:
                    ctx = (
                        f"⚠ JSON corruption detected and rolled back: {tool_name} turned "
                        f"{file_path} into invalid JSON ({exc}). "
                        "The file was restored to its pre-edit state; fix the edit and retry."
                    )
                else:
                    ctx = (
                        f"⚠ JSON corruption detected but could not be restored: {tool_name} turned "
                        f"{file_path} into invalid JSON ({exc}). "
                        "The file is still corrupted (no usable backup, or writing the restore failed); "
                        "read the file to check its content first, then fix it by hand into valid JSON."
                    )

                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PostToolUse",
                        "additionalContext": ctx,
                    },
                }

        return _json_post_validation_hook
