"""OptionsAssembler unit tests: driven by injected fake dependencies, no monkeypatching of private methods.

The assembler holds dependencies, may do I/O, and an async build produces the SDK options. Here the assembler is built directly
from an injected fake policy / project_cwd resolver / credential loader, asserting the empty-value override of credential injection,
prompt assembly, options fields and hook registration, decoupled from SessionManager.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from lib.agent.agent_memory_paths import project_memory_dir
from lib.agent.credential_tiers import AgentPricing
from lib.config.service import AnthropicEnv
from lib.db.base import DEFAULT_USER_ID
from lib.infra.data_root_layout import DataRootLayout
from server.agent_runtime.agent_access_policy import AgentAccessPolicy
from server.agent_runtime.options_assembler import (
    CLI_STDOUT_MAX_BUFFER_BYTES,
    OptionsAssembler,
    agent_pricing_of,
    load_provider_env_overrides,
)
from server.agent_toolset.toolset import ARCREEL_MCP_TOOL_IDS
from server.auth import verify_token
from tests.fakes import blocking_file_read_gate

_ALLOWED_TOOLS = ["Skill", "Task", "Bash", "BashOutput", "KillBash", "Read", "Write", "Edit"]
_SETTING_SOURCES = ["project"]


def _make_policy(tmp_path: Path, *, sandbox_enabled: bool = True) -> AgentAccessPolicy:
    return AgentAccessPolicy(
        project_root=(tmp_path / "repo").resolve(),
        data_root=(tmp_path / "projects").resolve(),
        agent_profile_root=(tmp_path / "profile").resolve(),
        sandbox_enabled=sandbox_enabled,
        in_docker=False,
    )


def _make_assembler(
    tmp_path: Path,
    *,
    policy: AgentAccessPolicy | None = None,
    max_turns: int | None = None,
    provider_env_loader=None,
    user_id: str = DEFAULT_USER_ID,
) -> OptionsAssembler:
    projects_root = (tmp_path / "projects").resolve()
    projects_root.mkdir(parents=True, exist_ok=True)
    (projects_root / "demo").mkdir(exist_ok=True)
    resolved_policy = policy or _make_policy(tmp_path)
    return OptionsAssembler(
        data_root=projects_root,
        allowed_tools=_ALLOWED_TOOLS,
        setting_sources=_SETTING_SOURCES,
        access_policy_provider=lambda: resolved_policy,
        max_turns_provider=lambda: max_turns,
        resolve_project_cwd=lambda name: projects_root / name,
        provider_env_loader=provider_env_loader,
        user_id_provider=lambda: user_id,
    )


@pytest.mark.asyncio
async def test_load_provider_env_overrides_injects_anthropic_and_empties() -> None:
    """Credential injection: ANTHROPIC_* take real values; all other provider env vars are overridden with empty values."""
    fake_dict = {
        "ANTHROPIC_API_KEY": "sk-from-db",
        "ANTHROPIC_BASE_URL": "https://anthropic.example.com",
    }

    async def fake_build(_session):
        return AnthropicEnv(env=fake_dict, pricing=AgentPricing(credential_id=3, multiplier=0.5))

    with patch("lib.config.service.build_anthropic_env", side_effect=fake_build):
        env = await load_provider_env_overrides()

    assert agent_pricing_of(SimpleNamespace(env=env)) == AgentPricing(credential_id=3, multiplier=0.5)

    assert env["ANTHROPIC_API_KEY"] == "sk-from-db"
    assert env["ANTHROPIC_BASE_URL"] == "https://anthropic.example.com"
    assert env["ANTHROPIC_AUTH_TOKEN"] == ""
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
    assert env["ARK_API_KEY"] == ""
    assert env["XAI_API_KEY"] == ""
    assert env["GEMINI_API_KEY"] == ""
    assert env["VIDU_API_KEY"] == ""
    assert env["GOOGLE_APPLICATION_CREDENTIALS"] == ""


@pytest.mark.asyncio
async def test_build_provider_env_overrides_uses_injected_loader(tmp_path: Path) -> None:
    """With provider_env_loader injected, build_provider_env_overrides uses the injected source instead of the DB."""
    sentinel = {"ANTHROPIC_API_KEY": "injected"}

    async def fake_loader():
        return sentinel

    assembler = _make_assembler(tmp_path, provider_env_loader=fake_loader)
    assert await assembler.build_provider_env_overrides() == sentinel


@pytest.mark.asyncio
async def test_build_threads_injected_deps_into_options(tmp_path: Path) -> None:
    """build puts the injected cwd / credentials / max_turns into ClaudeAgentOptions one by one."""
    projects_root = (tmp_path / "projects").resolve()

    async def fake_loader():
        return {"ANTHROPIC_API_KEY": "sk"}

    assembler = _make_assembler(tmp_path, max_turns=7, provider_env_loader=fake_loader)
    options = await assembler.build("demo")

    assert options.cwd == str(projects_root / "demo")
    assert options.env["ANTHROPIC_API_KEY"] == "sk"
    assert options.max_turns == 7
    assert list(options.setting_sources) == _SETTING_SOURCES
    assert "PreToolUse" in options.hooks
    assert [(matcher.matcher, matcher.on_failure) for matcher in options.hooks["PreToolUse"]] == [
        (None, "block"),
        ("Bash", "block"),
        ("Write|Edit", None),
    ]
    assert [(matcher.matcher, matcher.on_failure) for matcher in options.hooks["PostToolUse"]] == [
        ("Write|Edit", None),
    ]
    assert options.sandbox.get("enabled") is True
    # User message replay switch: if missing, the SDK does not replay copies and the identity mapping cannot be built
    assert options.extra_args == {"replay-user-messages": None}
    # Buffer limit for a single NDJSON line on CLI stdout: the default 1 MiB would be blown by replayed copies of requests with attached images
    assert options.max_buffer_size == CLI_STDOUT_MAX_BUFFER_BYTES == 32 * 1024 * 1024
    # Session state frames: while the CLI owes further turns it keeps reporting running, and the session layer uses this to protect the session from disconnection
    assert options.env["CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS"] == "1"


@pytest.mark.asyncio
async def test_build_injects_short_lived_arcreel_api_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every session's options get the localhost API address and a 15-minute JWT."""

    async def fake_loader():
        return {"ANTHROPIC_API_KEY": "sk"}

    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_TOKEN_SECRET", "test-secret-key-that-is-at-least-32-bytes")
    monkeypatch.setenv("ARCREEL_API_BASE", "http://127.0.0.1:9123/api/v1/")
    options = await _make_assembler(tmp_path, provider_env_loader=fake_loader).build("demo")

    payload = verify_token(options.env["ARCREEL_API_TOKEN"])
    assert options.env["ARCREEL_EMBEDDED_AGENT"] == "1"
    assert options.env["ARCREEL_API_BASE"] == "http://127.0.0.1:9123/api/v1"
    assert payload is not None
    assert payload["sub"] == "embedded-agent"
    assert payload["exp"] - payload["iat"] == 900


@pytest.mark.asyncio
async def test_build_adds_keep_alive_hook_with_can_use_tool(tmp_path: Path) -> None:
    """When can_use_tool is present, the keep-alive hook comes before the file access hook."""

    async def fake_loader():
        return {}

    async def _can_use_tool(_tool, _input, _ctx):
        return None

    assembler = _make_assembler(tmp_path, provider_env_loader=fake_loader)
    without = await assembler.build("demo")
    with_cut = await assembler.build("demo", can_use_tool=_can_use_tool)

    pre_without = without.hooks["PreToolUse"][0].hooks
    pre_with = with_cut.hooks["PreToolUse"][0].hooks
    assert len(pre_without) == 2
    assert len(pre_with) == 3
    assert pre_with[0] is assembler._keep_stream_open_hook


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("locale", "language"),
    [("zh", "中文"), ("en", "English"), ("vi", "Tiếng Việt")],
)
async def test_build_system_prompt_renders_language_rule_for_locale(tmp_path: Path, locale: str, language: str) -> None:
    """The appended system prompt renders the language rules per locale and contains only three sections: language rules, project context and user memory."""

    async def fake_loader():
        return {}

    assembler = _make_assembler(tmp_path, provider_env_loader=fake_loader)
    options = await assembler.build("demo", locale=locale)
    append = options.system_prompt["append"]

    assert f"- **回答用户必须使用{language}**：" in append
    assert f"- **Prompt 使用{language}**：" in append
    assert [line for line in append.splitlines() if line.startswith("## ")] == [
        "## 语言规范",
        "## 当前项目上下文",
        "## 用户记忆",
    ]
    # The persona is loaded by the SDK from the content-mode CLAUDE.md and is no longer appended by the server
    assert "ArcReel Agent" not in append


@pytest.mark.asyncio
async def test_build_sandbox_disabled_strips_bash(tmp_path: Path) -> None:
    """Sandbox off (Windows fallback): the Bash family is stripped from allowed_tools."""

    async def fake_loader():
        return {}

    policy = _make_policy(tmp_path, sandbox_enabled=False)
    assembler = _make_assembler(tmp_path, policy=policy, provider_env_loader=fake_loader)
    options = await assembler.build("demo")

    for tool in AgentAccessPolicy.BASH_TOOLS:
        assert tool not in options.allowed_tools
    assert "Read" in options.allowed_tools
    assert options.sandbox == {"enabled": False}


@pytest.mark.asyncio
async def test_json_pre_validation_hook_keeps_event_loop_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PreToolUse JSON validation reads the whole script JSON and must be offloaded to a thread, otherwise the read blocks the event loop."""
    project_cwd = tmp_path / "projects" / "demo"
    project_cwd.mkdir(parents=True, exist_ok=True)
    script = project_cwd / "script.json"
    script.write_text('{"a": 1}', encoding="utf-8")

    hook = _make_assembler(tmp_path)._build_json_validation_hook(project_cwd)
    input_data = {
        "tool_name": "Edit",
        "tool_input": {"file_path": str(script), "old_string": '"a": 1', "new_string": '"a": 2'},
    }

    with blocking_file_read_gate(monkeypatch, script, method="read_text") as gate:
        task = asyncio.create_task(hook(input_data, "tu-1", None))
        await gate.wait_until_read_started()
        gate.release()
        result = await task
        gate.assert_read_was_offloaded()

    assert result == {}


@pytest.mark.asyncio
async def test_json_post_validation_hook_keeps_event_loop_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PostToolUse JSON validation reads back the written result and must be offloaded to a thread, otherwise the read blocks the event loop."""
    project_cwd = tmp_path / "projects" / "demo"
    project_cwd.mkdir(parents=True, exist_ok=True)
    script = project_cwd / "script.json"
    script.write_text('{"a": 2}', encoding="utf-8")

    hook = _make_assembler(tmp_path)._build_json_post_validation_hook(project_cwd, {})
    input_data = {"tool_name": "Edit", "tool_input": {"file_path": str(script)}}

    with blocking_file_read_gate(monkeypatch, script, method="read_text") as gate:
        task = asyncio.create_task(hook(input_data, "tu-1", None))
        await gate.wait_until_read_started()
        gate.release()
        result = await task
        gate.assert_read_was_offloaded()

    assert result == {}


@pytest.mark.asyncio
async def test_build_settings_redirects_auto_memory_to_project_memory_dir(tmp_path: Path) -> None:
    """The settings JSON redirects native auto memory to the project memory directory; sandbox is still a separate field,
    merged into the same JSON by the SDK when building the command line.
    """

    async def fake_loader():
        return {}

    options = await _make_assembler(tmp_path, provider_env_loader=fake_loader).build("demo")

    project_cwd = (tmp_path / "projects").resolve() / "demo"
    assert json.loads(options.settings) == {"autoMemoryDirectory": str(project_memory_dir(project_cwd))}
    # Explicitly setting autoMemoryEnabled would override the native default; assembly does not touch it
    assert "autoMemoryEnabled" not in options.settings
    assert options.sandbox.get("enabled") is True


@pytest.mark.asyncio
async def test_append_prompt_carries_user_memory_dir_and_index(tmp_path: Path) -> None:
    """The user memory section gives the absolute directory path, the two-level routing rules and the full index."""
    assembler = _make_assembler(tmp_path)
    memory_dir = DataRootLayout((tmp_path / "projects").resolve()).user_memory_dir(DEFAULT_USER_ID)
    memory_dir.mkdir(parents=True)
    (memory_dir / "MEMORY.md").write_text("- [配音偏好](voice.md) — 固定用女声\n", encoding="utf-8")

    prompt = await assembler._build_append_prompt("demo")

    assert "## 用户记忆" in prompt
    assert memory_dir.as_posix() in prompt
    assert "拿不准留项目记忆" in prompt
    # The kernel sandbox denies reads and does not allow writes for the user memory directory; memory reads/writes can only go through the built-in file tools
    assert "Bash 读写不了该目录" in prompt
    assert "- [配音偏好](voice.md) — 固定用女声" in prompt


@pytest.mark.asyncio
async def test_append_prompt_omits_index_when_user_memory_absent(tmp_path: Path) -> None:
    """Directory does not exist: the section is still given (the Agent needs to know where to write), the index points are omitted, and no directory is created."""
    assembler = _make_assembler(tmp_path)
    memory_dir = DataRootLayout((tmp_path / "projects").resolve()).user_memory_dir(DEFAULT_USER_ID)

    prompt = await assembler._build_append_prompt("demo")

    assert "## 用户记忆" in prompt
    assert "**索引**" not in prompt
    assert not memory_dir.exists()


@pytest.mark.asyncio
async def test_append_prompt_omits_index_when_user_memory_index_blank(tmp_path: Path) -> None:
    """Index exists but is only whitespace: omit the index points instead of injecting an empty index."""
    assembler = _make_assembler(tmp_path)
    memory_dir = DataRootLayout((tmp_path / "projects").resolve()).user_memory_dir(DEFAULT_USER_ID)
    memory_dir.mkdir(parents=True)
    (memory_dir / "MEMORY.md").write_text("\n   \n", encoding="utf-8")

    prompt = await assembler._build_append_prompt("demo")

    assert "## 用户记忆" in prompt
    assert "**索引**" not in prompt


@pytest.mark.asyncio
async def test_append_prompt_truncates_user_memory_index_over_line_limit(tmp_path: Path) -> None:
    """Index over 200 lines: inject only the first 200 lines plus an over-limit note."""
    assembler = _make_assembler(tmp_path)
    memory_dir = DataRootLayout((tmp_path / "projects").resolve()).user_memory_dir(DEFAULT_USER_ID)
    memory_dir.mkdir(parents=True)
    (memory_dir / "MEMORY.md").write_text("\n".join(f"- 第 {i} 条" for i in range(300)), encoding="utf-8")

    prompt = await assembler._build_append_prompt("demo")

    assert "- 第 199 条" in prompt
    assert "- 第 200 条" not in prompt
    assert "共 300 行" in prompt


@pytest.mark.asyncio
async def test_append_prompt_truncates_user_memory_index_over_byte_limit(tmp_path: Path) -> None:
    """Index within the line limit but over 25 000 bytes: truncate at the last newline and append an over-limit note."""
    assembler = _make_assembler(tmp_path)
    memory_dir = DataRootLayout((tmp_path / "projects").resolve()).user_memory_dir(DEFAULT_USER_ID)
    memory_dir.mkdir(parents=True)
    # 10 lines x 3 000+ bytes each (Chinese is 3 bytes/char) ~ 30 KB, line count well under 200
    index = "\n".join(f"- 第 {i} 条：" + "记" * 1000 for i in range(10))
    (memory_dir / "MEMORY.md").write_text(index, encoding="utf-8")

    prompt = await assembler._build_append_prompt("demo")

    # 25 000 bytes falls within line 9; back off to the previous newline, so the first 8 lines are kept intact
    assert "- 第 7 条：" in prompt
    assert "- 第 8 条：" not in prompt
    assert f"共 10 行 / {len(index.encode('utf-8'))} 字节" in prompt


@pytest.mark.asyncio
async def test_append_prompt_omits_index_when_user_memory_index_not_utf8(tmp_path: Path) -> None:
    """Index is not UTF-8 (the user saved it back in another encoding): omit the index points; the session assembles as usual."""
    assembler = _make_assembler(tmp_path)
    memory_dir = DataRootLayout((tmp_path / "projects").resolve()).user_memory_dir(DEFAULT_USER_ID)
    memory_dir.mkdir(parents=True)
    (memory_dir / "MEMORY.md").write_bytes("- [配音偏好](voice.md) — 固定用女声\n".encode("gbk"))

    prompt = await assembler._build_append_prompt("demo")

    assert "## 用户记忆" in prompt
    assert "**索引**" not in prompt


@pytest.mark.asyncio
async def test_append_prompt_omits_user_memory_for_invalid_user_id(tmp_path: Path) -> None:
    """user_id is not a single path segment: omit the whole section, in the same direction as the fence's fail-closed."""
    assembler = _make_assembler(tmp_path, user_id="../escape")

    prompt = await assembler._build_append_prompt("demo")

    assert "## 用户记忆" not in prompt
    assert "## 语言规范" in prompt


# Built-in tools: besides the three read-only ones, covers writing files, running commands, spawning sub-sessions, networking and asking questions.
_BUILTIN_TOOLS = (
    "Read",
    "Glob",
    "Grep",
    "Write",
    "Edit",
    "NotebookEdit",
    "Bash",
    "BashOutput",
    "KillBash",
    "Task",
    "Agent",
    "Skill",
    "WebFetch",
    "WebSearch",
    "TodoWrite",
    "AskUserQuestion",
)

# All tools read-only subagents may call: footage review only looks at footage, image review only at images; both can read project files.
_READ_ONLY_SUBAGENT_TOOLS = {
    "review-footage": {"Read", "Glob", "Grep", "mcp__arcreel__inspect_video_units"},
    "review-images": {"Read", "Glob", "Grep", "mcp__arcreel__inspect_images"},
}


async def _denied_by_pre_tool_use(options, tool_name: str, **context: str) -> bool:
    """Following the SDK's approach, hand one call to the matching PreToolUse hooks in turn; if any hook denies, it is denied."""

    payload = {"hook_event_name": "PreToolUse", "tool_name": tool_name, "tool_input": {}, **context}
    for matcher in options.hooks["PreToolUse"]:
        if matcher.matcher is not None and not re.fullmatch(matcher.matcher, tool_name):
            continue
        for hook in matcher.hooks:
            output = await hook(payload, "toolu_1", None)
            if (output.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny":
                return True
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_type", sorted(_READ_ONLY_SUBAGENT_TOOLS))
async def test_read_only_subagents_cannot_call_any_tool_beyond_reading(tmp_path: Path, agent_type: str) -> None:
    """Read-only subagents can only view images and read files: any write, command, spawn, generation and all other ArcReel tools are denied at PreToolUse."""

    async def fake_loader():
        return {}

    options = await _make_assembler(tmp_path, provider_env_loader=fake_loader).build("demo")
    every_tool = [*_BUILTIN_TOOLS, *(f"mcp__arcreel__{tool_id}" for tool_id in ARCREEL_MCP_TOOL_IDS)]
    reviewer = {"agent_type": agent_type, "agent_id": "agent-1"}

    allowed = {tool for tool in every_tool if not await _denied_by_pre_tool_use(options, tool, **reviewer)}

    assert allowed == _READ_ONLY_SUBAGENT_TOOLS[agent_type]
    for writer in ("Write", "Edit", "Bash", "mcp__arcreel__edit_timeline", "mcp__arcreel__generate_assets"):
        assert not await _denied_by_pre_tool_use(options, writer), f"主对话的 {writer} 不受只读名单约束"
        assert not await _denied_by_pre_tool_use(options, writer, agent_type="generate-assets", agent_id="agent-2"), (
            f"其他子智能体的 {writer} 不受只读名单约束"
        )
