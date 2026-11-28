"""Source of truth for Agent access rules: compiling the kernel sandbox settings and the application-layer hook
decisions share the same rules.

Zero I/O, built purely from process-level root paths (fake root paths work too); does not import SDK types. The SDK
wrapping (hook signatures, permission result types, permission chain order) stays in a thin adapter on the
session-management side (``server/agent_runtime/session_manager.py``).

Agent 访问规则真相源：内核 sandbox settings 编译与应用层 hook 裁决共用同一份规则。

零 I/O、以进程级根路径纯构造（假根路径亦可构造）；不 import SDK 类型。
SDK 封皮（hook 签名、权限结果类型、权限链顺序）留在会话管理侧薄 adapter
（``server/agent_runtime/session_manager.py``）。
"""

import fnmatch
import functools
import logging
import os
import re
import shlex
import tempfile
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from lib.agent.agent_memory_paths import ARCREEL_DIRNAME, is_valid_memory_user_id
from lib.episode.episode_paths import (
    AGENT_PROTECTED_SCRIPT_PLAN_FILENAMES,
    DRAMA_SCRIPT_PLAN_QUARANTINE_FILENAME,
    NARRATION_SCRIPT_PLAN_QUARANTINE_FILENAME,
    REFERENCE_VIDEO_PROMPT_AUTHORING_QUARANTINE_FILENAME,
    REFERENCE_VIDEO_SCRIPT_PLAN_QUARANTINE_FILENAME,
)
from lib.infra.data_root_layout import DataRootLayout
from lib.project.project_trash import TRASH_DIRNAME
from lib.script.draft_quarantine import OPEN_DRAFT_TOOL_NAME, PROMOTE_TOOL_NAME

logger = logging.getLogger(__name__)

#: Media directories the Agent may not write directly: generated artifacts, asset sheets, grids, music and final cuts
#: all live here and are written only through the main process's tools.
#: Agent 不可直接写入的媒体目录：生成产物、资产图、宫格、配乐与成片都在这里，只经主进程的工具写入。
AGENT_PROTECTED_MEDIA_DIRS: tuple[str, ...] = (
    "characters",
    "scenes",
    "props",
    "products",
    "grids",
    "auditions",   # YouReel G27
    "storyboards",
    "end_frames",
    "videos",
    "reference_videos",
    "audio",
    "thumbnails",
    "bgm",
    "renders",
)
AGENT_PROTECTED_MEDIA_FILES: tuple[str, ...] = tuple(f"style_reference.{ext}" for ext in ("png", "jpg", "jpeg", "webp"))


def _default_claude_projects_dir() -> Path:
    """Base directory where the SDK stores per-project session data.

    SDK 存放 per-project 会话数据的基准目录。"""
    return Path.home() / ".claude" / "projects"


@dataclass(frozen=True)
class ProtectedWriteRule:
    """Full declaration of one class of protected write paths: the hook predicate, the deny message and the sandbox
    denyWrite projection sit in one row.

    ``AgentAccessPolicy.PROTECTED_WRITE_RULES`` is the single source of truth for these rules: the application-layer
    hook (``_check_write_access``, covering built-in Write/Edit) and the kernel sandbox denyWrite (covering Bash
    subprocesses, see ``_build_protected_write_abs_paths``) are both projected from this table. Adding a class of
    protected path takes one row and both layers take effect together; with scattered declarations, missing either
    place leaves a single-layer bypass (breaking the two-layer premise of ADR 0026).

    The coverage of the two layers may be deliberately asymmetric (e.g. the hook only denies the final script_plan
    under ``drafts/``, while the sandbox denies the whole directory), so predicate and projection are two
    independently declared columns, not derived from each other.

    一类受保护写路径的完整声明：hook 谓词、拒绝文案与 sandbox denyWrite 投影同处一行。

    ``AgentAccessPolicy.PROTECTED_WRITE_RULES`` 是这类规则的单一真相源：应用层 hook
    （``_check_write_access``，管内置 Write/Edit）与内核 sandbox denyWrite（管 Bash 子进程，
    见 ``_build_protected_write_abs_paths``）都从这张表投影，新增一类受保护路径只需加一行，
    两层同步生效——分散声明时漏掉任一处都会留出单层旁路（ADR 0026 的双层前提被破坏）。

    两层的覆盖面允许刻意不对称（如 hook 只拒 ``drafts/`` 下的正式 script_plan、sandbox 整目录拒），
    故谓词与投影是两列独立声明，不从彼此推导。
    """

    #: Rule name: a readable identifier for each row in the table; no runtime consumer (neither predicate nor
    #: projection looks up by name).
    #: 规则名：表内每行的可读标识，无运行期消费者（谓词与投影都不按名字查找）。
    name: str
    #: Hook-layer predicate: ``(target, bases) -> matched?``. The caller calls it once with the "logical target" and
    #: once with the "resolved target"; bases are the raw + resolved forms of project_cwd.
    #: hook 层谓词：``(target, bases) -> 是否命中``。target 由 caller 分别以「逻辑目标」与
    #: 「resolve 后目标」各调一次，bases 为 raw + resolved 两种形式的 project_cwd。
    matches: Callable[[Path, list[Path]], bool]
    #: Hook-layer deny message (must say which legitimate channel to use instead). / hook 层拒绝文案（须指明改用哪条合法通道）。
    deny_message: str
    #: Sandbox denyWrite projection: subpaths relative to the project_cwd base (a directory means the whole subtree is
    #: denied).
    #: sandbox denyWrite 投影：相对 project_cwd base 的子路径（目录即整子树 deny）。
    sandbox_subpaths: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class AgentAccessPolicy:
    """The single source of truth for "what the Agent may touch"; the same rules are projected two ways:

    - Kernel sandbox layer: compiles SandboxSettings (denyRead / denyWrite / network domain list);
    - Application-layer hook: provides per-call read/write/command decisions and pure transforms (project_cwd passed
      per call).

    The Windows fallback (kernel sandbox unavailable, ``sandbox_enabled=False``) is contained in the class: Bash
    uses a prefix whitelist and secret stripping skips the wrapping. The two rules are mutually coupled (a wrapped
    command starts with ``env -u``, so the whitelist could never match) and must live in one place.

    Construction is zero I/O: all fields are process-level facts (root paths already resolved by the caller + a
    platform boolean), and the sensitive-path table is derived purely from the fields. Credential injection (reading
    the DB) does not belong in this class: injection is assembly-time I/O, and putting it here would break the basis
    of pure, testable construction.

    「Agent 能碰什么」的单一规则真相源，同一份规则做两种投影：

    - 内核沙箱层：编译 SandboxSettings（denyRead / denyWrite / 网络域名单）；
    - 应用层 hook：提供逐次读/写/命令裁决与纯变换（project_cwd 逐调用传参）。

    Windows 降级（内核沙箱不可用，``sandbox_enabled=False``）收在类内：
    Bash 走前缀白名单、密钥剥离跳过包装——两条规则互斥耦合（包装后的命令
    以 ``env -u`` 开头，白名单永远匹配不上），必须同处一地。

    构造零 I/O：字段全部为进程级事实（调用方已 resolve 的根路径 + 平台布尔），
    敏感路径表由字段纯推导。凭证注入（读 DB）不属于本类——注入是装配期 I/O，
    塞进来会破坏纯构造可测的根基。
    """

    # Source repo root (resolved): ``.env`` / ``.env.*`` are relative to this root (dotenv loads from the repo root);
    # it is also the fence base for "allow reference material inside the repo".
    # 源仓库根（已 resolve）：``.env`` / ``.env.*`` 相对此根（dotenv 从仓库根
    # 加载），也是「仓库内参考资料放行」的围栏基准。
    project_root: Path
    # Data root (resolved, app_data_dir() in production): reads denied by default, only the current project and the
    # current user's memory are allowed; the location of each entry under it is given by the data root layout.
    # 数据根（已 resolve，生产为 app_data_dir()）：默认拒读，只放行当前项目与当前用户的记忆；
    # 其下各条目的位置由数据根布局给出。
    data_root: Path
    # Agent profile root (resolved, controlled by the caller's env resolution): where ``.claude/settings.json`` lives.
    # Agent profile 根（已 resolve，受调用方 env 解析控制）：
    # ``.claude/settings.json`` 所在地。
    agent_profile_root: Path
    # False means the kernel sandbox does not support the current platform (currently only Windows); Bash falls back
    # to the code whitelist.
    # False 表示内核沙箱不支持当前平台（目前仅 Windows）——Bash 走代码白名单回退。
    sandbox_enabled: bool = True
    # SandboxSettings.enableWeakerNestedSandbox flag. / SandboxSettings.enableWeakerNestedSandbox 标志。
    in_docker: bool = False
    # Base directory where the SDK stores per-project session data (base for the tool-results read exception).
    # SDK 存放 per-project 会话数据的基准目录（tool-results 读放行例外的基准）。
    claude_projects_dir: Path = field(default_factory=_default_claude_projects_dir)

    # Bash family tools: with the sandbox enabled they go into allowed_tools (allowed together with
    # autoAllowBashIfSandboxed); with the sandbox off (Windows fallback) they are stripped and commands fall through
    # to can_use_tool and the prefix whitelist (see ``filter_allowed_tools`` / ``is_bash_command_whitelisted``).
    # Bash 系列工具：sandbox 启用时进 allowed_tools（autoAllowBashIfSandboxed
    # 协同放行）；sandbox 关闭（Windows 回退）时剥离，命令落到 can_use_tool
    # 走前缀白名单（见 ``filter_allowed_tools`` / ``is_bash_command_whitelisted``）。
    BASH_TOOLS: ClassVar[tuple[str, ...]] = ("Bash", "BashOutput", "KillBash")

    # Entry prefix for python skills. Expected form ``python .claude/skills/<skill>/scripts/<script>.py <args>``: the
    # script path must be under some skill's scripts/ (checked by _SKILL_SCRIPT_RE), which stops any existing or
    # future file in the skills directory from being used as an executable entry. The Windows fallback has no sandbox
    # denyExec backstop, so a prefix-only allow would expose the whole skills tree as executable surface.
    # python skills 入口前缀。约定形态 ``python .claude/skills/<skill>/scripts/
    # <script>.py <args>``：脚本路径须落在某 skill 的 scripts/ 下（_SKILL_SCRIPT_RE
    # 校验），挡住 skills 目录里任意现有/未来文件被当作可执行入口——Windows 回退
    # 无 sandbox denyExec 兜底，仅靠前缀放行会把整棵 skills 树暴露为可执行面。
    _PYTHON_SKILLS_PREFIX: ClassVar[str] = "python .claude/skills/"
    _SKILL_SCRIPT_RE: ClassVar["re.Pattern[str]"] = re.compile(r"^\.claude/skills/[^/]+/scripts/[^/]+\.py$")

    # Bash command whitelist for the Windows fallback (sandbox_enabled=False): equivalent to the permissions.allow
    # section of settings.json before sandboxing. Also the single source of truth for the can_use_tool deny hint text
    # (format_bash_whitelist_deny_message derives from it).
    # Windows 回退（sandbox_enabled=False）的 Bash 命令白名单：等价于沙箱化前
    # settings.json permissions.allow 段。也是 can_use_tool deny hint 文案的
    # 单一真相源（format_bash_whitelist_deny_message 从此派生）。
    WINDOWS_BASH_PREFIX_WHITELIST: ClassVar[tuple[str, ...]] = (_PYTHON_SKILLS_PREFIX,)

    # Shell metachar blacklist for the Windows fallback whitelist: ``;`` ``&`` ``|`` ``<`` ``>`` `` ` `` ``$`` and
    # newline can all hang an arbitrary command after a whitelisted prefix (chaining/pipes/redirection/command
    # substitution). Quoting context is not parsed; an occurrence inside quotes also rejects the whole string. Better
    # a false reject (fail-closed); the deny message guides the Agent to rewrite the command.
    # Windows 回退白名单的 shell metachar 黑名单：``;`` ``&`` ``|`` ``<`` ``>``
    # `` ` `` ``$`` 与换行都可能在白名单前缀后挂任意命令（链式/管道/重定向/
    # 命令替换）。不解析引号语境，引号内出现也整串拒——宁可误拒（fail-closed），
    # deny 文案会引导 Agent 改写命令。
    _BASH_METACHARS_RE: ClassVar["re.Pattern[str]"] = re.compile(r"[;&|<>`$\r\n]")

    # ``..`` path segments: ``python .claude/skills/../../evil.py`` has no metachar and satisfies the ``python
    # .claude/skills/`` prefix, but ``..`` escapes the skills directory to run any script. The Windows fallback has no
    # sandbox denyWrite/denyExec backstop, so the whole string is rejected. Only ``..`` segments bounded by
    # separators/whitespace/string start or end match, so file names like ``my..name`` are not hit.
    # ``..`` 路径段：``python .claude/skills/../../evil.py`` 不含 metachar 且满足
    # ``python .claude/skills/`` 前缀，但 ``..`` 逃出 skills 目录执行任意脚本——
    # Windows 回退无 sandbox denyWrite/denyExec 兜底，整串拒。仅匹配被分隔符/
    # 空白/串首尾界定的 ``..`` 段，``my..name`` 这类文件名不误伤。
    _BASH_PATH_TRAVERSAL_RE: ClassVar["re.Pattern[str]"] = re.compile(r"(?:^|[\s/\\])\.\.(?:[\s/\\]|$)")

    # Env var name patterns additionally matched when unsetting for Bash: a backstop for secret-like variables that
    # may be injected into the SDK subprocess or inherited from the host (e.g. GEMINI_CLI_IDE_AUTH_TOKEN); when the
    # list does not cover them, the pattern catches them.
    # Bash unset 时额外匹配的环境变量名模式：兜底 SDK 子进程里可能注入或宿主机
    # 继承下来的密钥类变量（如 GEMINI_CLI_IDE_AUTH_TOKEN），名单覆盖不到时靠模式拦。
    _SECRET_ENV_NAME_PATTERNS: ClassVar[tuple[str, ...]] = (
        "API_KEY",
        "AUTH_TOKEN",
        "ACCESS_KEY",
        "ACCESS_TOKEN",
        "SECRET_KEY",
        "CREDENTIAL",
        "CLIENT_SECRET",
    )

    # File access control goes through the PreToolUse hook (step 1 of the permission chain, applies to every tool
    # call); the value is the key in that tool's input that carries the path.
    # 文件访问控制走 PreToolUse hook（权限链第 1 步，对所有工具调用生效）；
    # 值为该工具入参中承载路径的键名。
    PATH_TOOLS: ClassVar[dict[str, str]] = {
        "Read": "file_path",
        "Write": "file_path",
        "Edit": "file_path",
        "Glob": "path",
        "Grep": "path",
    }
    _WRITE_TOOLS: ClassVar[set[str]] = {"Write", "Edit"}
    # Tools that read recursively with ``path`` as the search root: besides ``path`` itself, the decision must also
    # consider its subtree.
    # 以 ``path`` 为搜索根递归读取的工具：裁决 ``path`` 本身之外还须看它的子树。
    _SEARCH_TOOLS: ClassVar[set[str]] = {"Glob", "Grep"}
    #: Protected write path rule table: the single source of truth for hook denial and sandbox denyWrite. The
    #: predicates reference this class's classmethods, so it is assigned after the class body (see the end of the
    #: module); a new protected category only adds a row to that table.
    #: 受保护写路径规则表——hook 拒绝与 sandbox denyWrite 的单一真相源。谓词引用本类的
    #: classmethod，故在类体之后赋值（见模块尾部）；新增受保护类别只在该表加一行。
    PROTECTED_WRITE_RULES: ClassVar[tuple[ProtectedWriteRule, ...]]
    _CODE_EXTENSIONS_FORBIDDEN: ClassVar[set[str]] = {
        ".py",
        ".js",
        ".ts",
        ".tsx",
        ".sh",
        ".yaml",
        ".yml",
        ".toml",
    }

    @functools.cached_property
    def _layout(self) -> DataRootLayout:
        return DataRootLayout(self.data_root)

    @functools.cached_property
    def _sensitive_table(self) -> tuple[tuple[Path, ...], tuple[tuple[Path, str], ...]]:
        """Sensitive path table outside the data root ``(files, globs)``: ``files`` are exact paths, ``globs`` are
        ``(parent, pattern)`` pairs.

        Derived purely from the constructor fields by "logical category", correctly reflecting the real location of
        the profile directory after environment overrides (env resolution is done by the caller; this class only
        consumes the resolved roots):

        - ``.env`` / ``.env.*`` are always relative to the source repo root
        - ``agent_runtime_profile/.claude/settings.json`` is under ``agent_profile_root``

        Entries inside the data root (database, credentials, logs, etc.) are not registered one by one: the read
        decision denies the data root by default, and the sandbox denies reads on the data root's top-level entries
        as a whole (see ``_build_data_root_deny_read_abs_paths``).

        数据根外的敏感路径表 ``(files, globs)``：``files`` 为精确路径、``globs`` 为 ``(parent, pattern)`` 对。

        按"逻辑类别"从构造字段纯推导，正确反映 profile 目录被环境覆盖后的真实位置
        （env 解析由调用方完成，本类只消费 resolve 后的根）：

        - ``.env`` / ``.env.*`` 总是相对源仓库根
        - ``agent_runtime_profile/.claude/settings.json`` 在 ``agent_profile_root`` 下

        数据根内的条目（数据库、凭证、日志等）不逐项登记：读裁决对数据根默认拒绝，
        沙箱按数据根顶层条目整体拒读（见 ``_build_data_root_deny_read_abs_paths``）。
        """
        repo = self.project_root
        files: tuple[Path, ...] = (
            repo / ".env",
            self.agent_profile_root / ".claude" / "settings.json",
        )
        globs: tuple[tuple[Path, str], ...] = ((repo, ".env.*"),)
        return files, globs

    def is_sensitive_path(self, resolved: Path) -> bool:
        """Check whether a resolved path hits the list of sensitive files outside the data root.

        Covers ``.env`` / ``.env.*`` / ``agent_runtime_profile/.claude/settings.json``.

        判断已 resolve 的路径是否命中数据根外的敏感文件清单。

        覆盖 ``.env`` / ``.env.*`` / ``agent_runtime_profile/.claude/settings.json``。
        """
        files, globs = self._sensitive_table
        for sensitive_file in files:
            if resolved == sensitive_file:
                return True
        for parent, pattern in globs:
            try:
                rel = resolved.relative_to(parent)
            except ValueError:
                continue
            rel_posix = rel.as_posix()
            # Only match direct children of ``parent``, so the ``.env.local`` pattern does not swallow
            # ``project_root/sub/.env.local`` (not the same file).
            # 仅匹配 ``parent`` 直系子项，避免 ``.env.local`` 模式吃掉
            # ``project_root/sub/.env.local``（不是同一文件）。
            if "/" in rel_posix:
                continue
            if fnmatch.fnmatchcase(rel_posix, pattern):
                return True
        return False

    def check_path_access(
        self,
        file_path: str,
        tool_name: str,
        project_cwd: Path,
        *,
        user_id: str,
    ) -> tuple[bool, str | None]:
        """Check whether the given tool may access file_path; returns ``(allowed, deny_reason)``.

        Three-step dispatch:
        - Rule 0: sensitive files outside the data root (.env / settings.json, etc.) are always denied
        - Write tools (Write/Edit) -> ``_check_write_access``
        - Read tools (Read/Glob/Grep) -> ``_check_read_access``

        ``user_id`` is passed per call alongside ``project_cwd`` (the user memory directory is derived from it); the
        policy itself remains a process-level zero-I/O singleton and does not hold the current user.

        检查 file_path 是否允许给定工具访问，返回 ``(allowed, deny_reason)``。

        三步 dispatch：
        - 规则 0：数据根外的敏感文件（.env / settings.json 等）一律拒
        - 写工具（Write/Edit）→ ``_check_write_access``
        - 读工具（Read/Glob/Grep）→ ``_check_read_access``

        ``user_id`` 与 ``project_cwd`` 同级逐调用传入（用户记忆目录按它派生），
        policy 本身仍是进程级零 I/O 单例、不持有当前用户。
        """
        try:
            p = Path(file_path)
            logical = p if p.is_absolute() else project_cwd / p
            # normpath collapses `.`/`..` but does not expand symlinks: keep both views, the "logical target" and the
            # "resolved real target", to detect two kinds of bypass: symlink start (logically in the protected area,
            # resolves outside) and symlink end (logically outside, resolves into the protected area).
            # normpath 收敛 `.`/`..` 但不展开 symlink——保留「逻辑目标」与「resolve 后的真实
            # 目标」两个视角，用来识别 symlink 起点（逻辑在 protected 区、resolve 跳到外面）
            # 与 symlink 终点（逻辑在外、resolve 落入 protected 区）两类绕过。
            logical_norm = Path(os.path.normpath(str(logical)))
            resolved = logical.resolve()
        except (ValueError, OSError):
            return False, "Access denied: invalid file path"

        # Rule 0: sensitive files are always denied / 规则 0: 敏感文件强制拒绝
        if self.is_sensitive_path(resolved):
            return False, f"Access denied: sensitive files cannot be accessed ({resolved})"

        if tool_name in self._WRITE_TOOLS:
            return self._check_write_access(resolved, project_cwd, logical_norm=logical_norm, user_id=user_id)
        return self._check_read_access(
            resolved, project_cwd, user_id=user_id, is_search=tool_name in self._SEARCH_TOOLS
        )

    def build_sandbox_settings(self, project_cwd: Path) -> dict[str, Any]:
        """Build the SandboxSettings dict (the SDK Python TypedDict does not declare the filesystem substructure, but
        the CLI runtime passes the JSON through and accepts it): the kernel sandbox layer's compiled projection of
        the same rules.

        - ``sandbox_enabled=False`` (Windows fallback): returns only ``{"enabled": False}``; the Bash tool uses the
          ``is_bash_command_whitelisted`` code whitelist instead.
        - ``filesystem.denyRead``: kernel-level file read denial (macOS Seatbelt / Linux bwrap profile), applies to
          all subprocesses inside the sandbox.
        - ``filesystem.denyWrite``: kernel-level file write denial, covering the ``sandbox_subpaths`` of every rule
          in ``PROTECTED_WRITE_RULES`` (``scripts/``, ``project.json``, ``edit_timelines/``, ``source/``,
          ``drafts/``, ``.arcreel/trash/``, the media directories and ``versions/``). Writes to these kinds of files
          can only go through in-process MCP tools (``patch_episode_script`` / ``patch_project`` / ``upload_source``
          / fetch and promotion of the reference split, etc., which run in the main process outside the sandbox),
          sealing off the Bash bypass (``echo>`` / ``sed`` / ``python -c``). At OS level it applies to all
          subprocesses inside the sandbox. There is no legitimate Bash write to these paths inside the sandbox
          anymore, so nothing is hit by mistake.
        - No ``filesystem.allowWrite``: the user memory directory (``<data root>/users/<user_id>/memory/``) is
          closed to Bash for both reads and writes. Built-in Read/Write/Edit/Glob/Grep run in the main process,
          outside the kernel sandbox; the hook layer allows the memory directory, so the kernel layer does not need
          to. Adding ``allowWrite`` for it would leak on each platform in a different way: bwrap bind-mounts the
          writable directory back, overriding the ``denyRead`` on ``users/``, so Bash can read and write; Seatbelt
          denies reads but allows writes, so Bash can write blind. Project memory is inside cwd, and Bash reads and
          writes it as usual.
        - ``filesystem.denyRead`` also contains every top-level entry under the data root other than ``projects/``
          (see ``_build_data_root_deny_read_abs_paths``): the hook layer's data-root default deny only covers
          built-in Read/Glob/Grep, and Bash does not go through that hook (ADR 0026).
        - ``allowUnsandboxedCommands=False``: forbids the Agent from asking to "retry unsandboxed" when the sandbox
          fails; unacceptable for red-line scenarios.
        - ``network``: ``allowedDomains`` is a "pre-approval list", not a "restriction list"; omitting the key means
          zero pre-approval, so in unattended sessions approval requests for new domains are denied outright and all
          outbound traffic is cut. ``allowLocalBinding`` separately controls loopback: ``allowedDomains`` cannot
          open loopback whether it contains ``*`` or ``127.0.0.1``. The current values allow all domains plus
          loopback (ADR 0069), so every loopback service on the host is reachable from Bash inside the sandbox.

        构造 SandboxSettings dict（SDK Python TypedDict 未声明 filesystem
        子结构，但 CLI 运行时透传 JSON 接受）——内核沙箱层对同一份规则的编译投影。

        - ``sandbox_enabled=False``（Windows 回退）：仅返回 ``{"enabled": False}``，
          Bash 工具改走 ``is_bash_command_whitelisted`` 代码白名单。
        - ``filesystem.denyRead``：内核级文件读拒绝（macOS Seatbelt / Linux
          bwrap profile），对 sandbox 内所有子进程生效。
        - ``filesystem.denyWrite``：内核级文件写拒绝，覆盖 ``PROTECTED_WRITE_RULES`` 各规则的
          ``sandbox_subpaths``（``scripts/``、``project.json``、``edit_timelines/``、``source/``、
          ``drafts/``、``.arcreel/trash/``、媒体目录与 ``versions/``）——这几类文件的写入只能走 in-process MCP 工具（``patch_episode_script`` /
          ``patch_project`` / ``upload_source`` / 参考拆分的取回与晋升等，跑在主进程不受 sandbox 约束），
          堵死 Bash（``echo>`` / ``sed`` / ``python -c``）旁路。OS 级对 sandbox 内所有子进程生效。
          sandbox 内已无合法 Bash 写这几类路径，故不误伤。
        - 不写 ``filesystem.allowWrite``：用户记忆目录（``<数据根>/users/<user_id>/memory/``）
          对 Bash 读写都关闭。内置 Read/Write/Edit/Glob/Grep 在主进程执行、不经内核沙箱，
          由 hook 层放行记忆目录，用不着内核层放行；而给它加 ``allowWrite`` 会让两个平台各漏
          一边：bwrap 把可写目录绑定挂载回来，盖掉 ``users/`` 的 ``denyRead``，Bash 可读可写；
          Seatbelt 读拒写放，Bash 能盲写。项目记忆在 cwd 内，Bash 照常读写。
        - ``filesystem.denyRead`` 另含数据根下 ``projects/`` 以外的全部顶层条目（见
          ``_build_data_root_deny_read_abs_paths``）：hook 层的数据根默认拒只管内置 Read/Glob/Grep，
          Bash 不经该 hook（ADR 0026）。
        - ``allowUnsandboxedCommands=False``：禁止 Agent 在 sandbox 失败时
          请求"重试 unsandboxed"，对红线场景不可接受。
        - ``network``：``allowedDomains`` 是「预放行清单」而非「限制清单」——不写该键等于零
          预放行，无人值守会话里新域名的放行请求被直接拒，出站全断。``allowLocalBinding``
          单独控制 loopback：``allowedDomains`` 无论写 ``*`` 还是写 ``127.0.0.1`` 都放不通
          loopback。当前取值为全域放行加 loopback 放通（ADR 0069），整台宿主的 loopback
          服务对 sandbox 内 Bash 可达。
        """
        if not self.sandbox_enabled:
            return {"enabled": False}
        filesystem: dict[str, Any] = {
            "denyRead": self._build_sensitive_abs_paths() + self._build_data_root_deny_read_abs_paths(),
            "denyWrite": self._build_protected_write_abs_paths(project_cwd),
        }
        return {
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "network": {"allowedDomains": ["*"], "allowLocalBinding": True},
            "enableWeakerNestedSandbox": bool(self.in_docker),
            "filesystem": filesystem,
        }

    def _build_data_root_deny_read_abs_paths(self) -> list[str]:
        """The kernel sandbox layer's data-root read-deny list: every top-level entry under the data root other than
        ``projects/``.

        The data-root default deny in ``_check_read_access`` only covers built-in Read/Glob/Grep; Bash and its
        subprocesses do not go through that hook and are only constrained by the kernel sandbox (ADR 0026), so
        having only one layer leaves a ``cat`` bypass.

        The projection is one notch stricter than the hook (the hook allows the current user's own memory; here the
        whole ``users/`` tree is denied): the same approach as "the hook only denies the final script_plan under
        drafts/, the sandbox denies the whole directory" in ``PROTECTED_WRITE_RULES``. The Agent reads and writes
        memory through Read/Write/Edit (outside the sandbox); Bash has no need to read memory. ``projects/`` is not
        in the list; Bash reads across projects are not constrained here.

        The list is the union of two parts: the system directories registered in the layout, plus the top-level
        entries actually present in the data root. The latter covers the default DB file, leftovers from the old
        layout (``.arcreel.db*``, ``.arcreel/``, ``.system_config.json``, etc.) and entries the layout does not
        register, without registering them one by one.

        Before compiling, the system directories registered in the layout are created first: the CLI logs "Skipping
        non-existent read deny path" for missing deny paths and installs no deny mount, while the fence is compiled
        only once at session start. On a fresh install, a system directory that does not yet exist at session start
        would, once created later (another user's memory, the first uploaded credential), be readable by that
        session's Bash. If creating the directory fails (read-only mount, permissions), fall back to only
        registering the path: the CLI skips it, and the hook layer still blocks the built-in read tools.

        内核沙箱层的数据根读禁清单：数据根下 ``projects/`` 以外的全部顶层条目。

        ``_check_read_access`` 的数据根默认拒只覆盖内置 Read/Glob/Grep；Bash 及其子进程
        不经该 hook，只受内核沙箱约束（ADR 0026），单层存在即留 ``cat`` 旁路。

        投影比 hook 严一档（hook 放行当前用户自己的记忆，这里连 ``users/`` 整棵一起拒）：
        与 ``PROTECTED_WRITE_RULES`` 的「hook 只拒 drafts/ 下的正式 script_plan、sandbox 整目录拒」
        同一取法。Agent 读写记忆走 Read/Write/Edit（不经 sandbox），Bash 无须读记忆。
        ``projects/`` 不在清单里，Bash 在项目之间的读取不受这里约束。

        清单由两部分合成：布局登记的系统目录，加上数据根里实际存在的顶层条目——后者覆盖
        默认库文件、旧布局残留（``.arcreel.db*``、``.arcreel/``、``.system_config.json`` 等）
        和布局未登记的条目，不必逐项登记。

        编译前先把布局登记的系统目录建出来：CLI 对不存在的 deny 路径「Skipping non-existent
        read deny path」、不装 deny mount，而围栏只在会话启动时编译一次——全新安装上会话
        启动时还不存在的系统目录，此后一建出来（别的用户的记忆、首次上传的凭证），这个会话的
        Bash 就能读到它。建目录失败（只读挂载、权限）时退回只登记路径：CLI 跳过它，
        hook 层仍拦住内置读工具。
        """
        layout = self._layout
        for system_dir in layout.system_dirs:
            try:
                system_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                logger.warning(
                    "Could not create data-root system directory, the CLI may skip the sandbox deny: %s", system_dir
                )
        entries: set[Path] = set(layout.system_dirs)
        try:
            entries.update(self.data_root.iterdir())
        except OSError:
            logger.warning(
                "Could not list the data root, sandbox deny only covers the layout's registered system dirs: %s",
                self.data_root,
            )
        entries.discard(layout.projects_dir)
        return sorted(str(entry) for entry in entries)

    def _user_memory_dir_or_none(self, user_id: str) -> Path | None:
        """The current user's memory directory; returns None when ``user_id`` is not a single path segment.

        The fence must fail closed: a directory derived from an invalid ``user_id`` would escape the data root and
        widen the allowed scope to arbitrary paths, so rather not allow the memory directory at all. Log a warning
        to keep the diagnostic signal.

        当前用户的记忆目录；``user_id`` 不是单个路径段时返回 None。

        围栏必须 fail-closed：非法 ``user_id`` 派生出的目录会逃出数据根，把放行
        范围扩到任意路径，宁可不放行记忆目录。记 warning 保留诊断信号。
        """
        if not is_valid_memory_user_id(user_id):
            logger.warning("user_id is not a valid path segment, skipping the memory directory allowance: %r", user_id)
            return None
        return self._layout.user_memory_dir(user_id)

    def _is_user_memory_path(self, resolved: Path, *, user_id: str) -> bool:
        """Whether a resolved path lies inside the current user's memory directory (including the directory itself).

        Only checks the user memory level: project memory is ``<cwd>/.arcreel/memory/``, inside cwd, and the cwd
        fence on both the read and write paths already allows it; checking again would cost one more ``project_cwd``
        resolve (``_check_read_access`` is a per-tool-use hook and deliberately avoids that lstat).

        已 resolve 的路径是否落在当前用户的记忆目录（含目录本身）之内。

        只判用户记忆这一级：项目记忆是 ``<cwd>/.arcreel/memory/``，落在 cwd 内，
        读写两条路径的 cwd 围栏本就放行，再判一次要多做一次 ``project_cwd``
        resolve（``_check_read_access`` 是 per-tool-use 钩子，刻意不做这次 lstat）。
        """
        user_dir = self._user_memory_dir_or_none(user_id)
        return user_dir is not None and resolved.is_relative_to(user_dir)

    @classmethod
    def _build_protected_write_abs_paths(cls, project_cwd: Path) -> list[str]:
        """Write-deny list for Bash subprocesses (absolute paths): the projection of the ``sandbox_subpaths`` of each
        rule in ``PROTECTED_WRITE_RULES`` (a directory means the whole subtree is denied).

        Together with the built-in Write/Edit denial in ``_check_write_access`` it forms two layers (ADR 0026):
        sandbox denyWrite covers Bash subprocesses (kernel level), the ``_check_write_access`` hook covers built-in
        Write/Edit (permission system, all platforms). The built-in file tools run in the main process, not through
        Bash, so the kernel sandbox cannot cover them, and vice versa. Both layers are projected from the same rule
        table, so adding a protected path category changes the table in one place and both layers take effect
        together.

        The base is enumerated by ``_enumerate_cwd_bases`` in both raw + resolved forms (same convention as
        ``_check_write_access``): if the sandbox implementation compares string paths rather than inodes,
        registering only the raw form would mismatch when a Bash subprocess writes the resolved path after symlink
        resolution (macOS ``/var↔/private/var``, Linux symlinked project root).

        Bash 子进程写禁清单（绝对路径）：``PROTECTED_WRITE_RULES`` 各规则 ``sandbox_subpaths``
        的投影（目录即整子树 deny）。

        与 ``_check_write_access`` 的内置 Write/Edit 拒绝构成双层（ADR 0026）：sandbox denyWrite
        管 Bash 子进程（内核级），``_check_write_access`` hook 管内置 Write/Edit（权限系统，全平台）
        ——内置文件工具在主进程内执行、不经 Bash，内核沙箱覆盖不到，反之亦然。两层从同一张
        规则表投影，新增受保护路径类别只改表一处即两层同步生效。

        base 经 ``_enumerate_cwd_bases`` 同时枚举 raw + resolved 两种形式（与
        ``_check_write_access`` 同口径）：sandbox 实现若按字符串路径比对而非 inode，
        仅注册 raw 形式会在 Bash 子进程经 symlink 解析（macOS ``/var↔/private/var``、
        Linux symlinked 项目根）后写 resolved 路径时失配。
        """
        paths: list[str] = []
        for base in cls._enumerate_cwd_bases(project_cwd):
            for rule in cls.PROTECTED_WRITE_RULES:
                for subpath in rule.sandbox_subpaths:
                    target_s = str(base / subpath)
                    if target_s not in paths:
                        paths.append(target_s)
        return paths

    def _build_sensitive_abs_paths(self) -> list[str]:
        """Build the list of absolute paths of sensitive files outside the data root, passed to the denyRead field of
        the sandbox profile.

        The SDK CLI skips deny paths that do not exist ("Skipping non-existent deny path"), so this enumerates the
        fixed list plus glob matches that really exist right now.

        Re-enumerated at every session start, so sensitive files created later (.env / .env.local) cannot bypass the
        sandbox profile: the sandbox profile takes effect once when the SDK client starts, and a file added at run
        time that already follows the naming convention must go into denyRead immediately.

        构造数据根外敏感文件的绝对路径列表，传给 sandbox profile 的 denyRead 字段。

        SDK CLI 会跳过不存在的 deny 路径（"Skipping non-existent deny path"），
        所以这里枚举当前真实存在的固定清单 + glob 命中项。

        每次会话启动重新枚举，避免后建敏感文件（.env / .env.local）绕过
        sandbox profile — sandbox profile 在 SDK 客户端启动时一次性生效，
        run-time 新增的文件若已落入命名约定就要立刻进入 denyRead。
        """
        files, globs = self._sensitive_table
        candidates: list[Path] = list(files)
        for parent, pattern in globs:
            if parent.exists():
                candidates.extend(parent.glob(pattern))
        return [str(p) for p in candidates if p.exists()]

    @classmethod
    @functools.cache
    def _collect_env_keys_to_scrub(cls) -> tuple[str, ...]:
        """Collect the env var names to strip from Bash subprocesses.

        Three sources: a fixed list (ANTHROPIC + OTHER provider) + pattern matching (scanning ``os.environ`` for
        variables whose names contain patterns like KEY/TOKEN/CREDENTIAL) + deduplication. The parent process
        environ does not gain or lose secret-like variables after startup, so the result is stable; the cache avoids
        rescanning for every Bash command. Tests that need to switch environment call
        ``cls._collect_env_keys_to_scrub.cache_clear()``.

        汇总要从 Bash 子进程剥离的 env 变量名。

        来源三路：固定清单（ANTHROPIC + OTHER provider）+ 模式匹配（扫
        ``os.environ`` 找名字含 KEY/TOKEN/CREDENTIAL 等模式的变量）+ 去重。
        父进程 environ 在启动后不再增减密钥类变量，结果稳定 — cache 避免每条
        Bash 命令都重扫。测试需要切环境时调
        ``cls._collect_env_keys_to_scrub.cache_clear()``。
        """
        from lib.config.env_keys import ANTHROPIC_ENV_KEYS, OTHER_PROVIDER_ENV_KEYS

        keys: set[str] = set(ANTHROPIC_ENV_KEYS)
        keys.update(OTHER_PROVIDER_ENV_KEYS)
        for name in os.environ:
            upper = name.upper()
            if any(pat in upper for pat in cls._SECRET_ENV_NAME_PATTERNS):
                keys.add(name)
        return tuple(sorted(keys))

    @classmethod
    @functools.cache
    def _env_scrub_wrap_prefix(cls) -> str:
        """The ``env -u VAR1 -u VAR2 ... sh -c `` prefix. The matched list is decided by ``_collect_env_keys_to_scrub``
        and does not change at runtime, so the cache reuses the whole string.

        ``env -u VAR1 -u VAR2 ... sh -c `` 前缀。命中清单由
        ``_collect_env_keys_to_scrub`` 决定，运行期不变 — cache 复用整段字符串。
        """
        unset_flags = " ".join(f"-u {key}" for key in cls._collect_env_keys_to_scrub())
        return f"env {unset_flags} sh -c "

    def wrap_bash_command_for_env_scrub(self, command: object) -> str | None:
        """Pure transform for Bash secret stripping: returns the wrapped command; None means do not wrap.

        The SDK subprocess holds ANTHROPIC_* with real values (needed for auth) and OTHER_PROVIDER_* as empty
        placeholders (overridden with empty strings via options.env). The Bash sandbox inherits all env from the
        parent process by default, so an Agent running ``env | grep`` can see the variable names. Via ``env -u VAR
        ... sh -c '<cmd>'`` all matched variable names are unset in the Bash subshell; the original command, passed
        through ``shlex.quote``, becomes the -c argument of the sh subshell as a whole.

        No wrapping when the sandbox is unavailable (Windows fallback): ``env -u``/``sh -c`` are POSIX mechanisms
        that native Windows cannot run; and a wrapped command starts with ``env -u``, so the prefix whitelist of
        ``is_bash_command_whitelisted`` would never match. The mutual exclusion "wrapping breaks whitelist matching"
        is locked between these two methods. Empty or non-string commands are not wrapped either.

        Bash 密钥剥离的纯变换：返回包装后的命令，None 表示不包装。

        SDK 子进程持有真值的 ANTHROPIC_*（认证需要），及空值 placeholder 的
        OTHER_PROVIDER_*（options.env 空字符串覆盖），Bash sandbox 默认从父进程
        继承全部 env，Agent 跑 ``env | grep`` 能看到变量名。通过
        ``env -u VAR ... sh -c '<cmd>'`` 把所有命中的变量名从 Bash subshell 中
        unset，原 command 经 ``shlex.quote`` 整体作为 sh 子壳的 -c 参数。

        sandbox 不可用（Windows 回退）时不包装：``env -u``/``sh -c`` 是 POSIX
        机制，原生 Windows 不可执行；且包装后命令以 ``env -u`` 开头，会让
        ``is_bash_command_whitelisted`` 的前缀白名单永远匹配不上——「包装破坏
        白名单匹配」的互斥约束就锁在这两个方法之间。空/非字符串 command 同样
        不包装。
        """
        if not isinstance(command, str) or not command.strip():
            return None
        if not self.sandbox_enabled:
            return None
        return f"{self._env_scrub_wrap_prefix()}{shlex.quote(command)}"

    @classmethod
    def is_bash_command_whitelisted(cls, command: str) -> bool:
        """Bash command whitelist check for the Windows fallback (sandbox unavailable).

        Plain startswith prefix matching has three kinds of bypass: metachar chains (``python .claude/skills/...;
        evil`` satisfies the prefix as a whole, the trailing command runs as usual, and on Windows there is no
        sandbox denyWrite backstop), command name prefix collisions (a prefix without a space is hit by
        ``<prefix>X``), and path traversal (``..`` escapes the skills directory). The check has four steps:

        1. Reject shell metachars in the whole string (``_BASH_METACHARS_RE``), blocking
           chaining/pipes/redirection/command substitution;
        2. Reject ``..`` path segments (``_BASH_PATH_TRAVERSAL_RE``): besides the original string, strip quotes and
           check again under both readings, Windows separators (backslash->``/``) and POSIX escapes (drop the
           backslash). The shell turns ``".."`` / dot-backslash-dot back into ``..``, so checking only the original
           string could be bypassed by such obfuscation to escape the skills directory;
        3. Match ``WINDOWS_BASH_PREFIX_WHITELIST`` on token boundaries: a prefix without a space requires the
           command name to be exactly equal or followed by a space;
        4. The python skills entry additionally requires the first argument to be ``<skill>/scripts/<script>.py``
           (``_is_allowed_python_skill_command``), not any file under the skills directory.

        Whitelist matching runs on a normalized string with quotes stripped and backslashes turned into forward
        slashes: this tolerates backslash-separated paths and quoted script paths from a Windows Agent, avoiding
        false rejects of legitimate commands (matching does not rewrite the command actually run; when allowed, the
        original input is passed through). Metachars and ``..`` have already been rejected on the original string
        and every normalized variant, so normalization is only used for "does it hit the whitelist" and does not
        loosen the security boundary.

        Windows 回退（sandbox 不可用）的 Bash 命令白名单判定。

        纯 startswith 前缀匹配有三类绕过：metachar 链（``python .claude/skills/...; evil``
        整串满足前缀，尾部命令照常执行，且 Windows 上无 sandbox denyWrite 兜底）、
        命令名前缀碰撞（不含空格的前缀会被 ``<前缀>X`` 命中）、路径穿越（``..`` 逃出
        skills 目录）。判定分四步：

        1. 整串拒 shell metachar（``_BASH_METACHARS_RE``），挡链式/管道/重定向/
           命令替换；
        2. 拒 ``..`` 路径段（``_BASH_PATH_TRAVERSAL_RE``）：原串之外，再剥引号、
           按 Windows 分隔符（``\\``→``/``）与 POSIX 转义（去 ``\\``）两解后各查一遍
           ——shell 会把 ``".."`` / ``.\\.`` 还原成 ``..``，只查原串会被这类混淆
           绕过逃出 skills 目录；
        3. 按 token 边界匹配 ``WINDOWS_BASH_PREFIX_WHITELIST``：不含空格的前缀
           要求命令名完全相等或后跟空格；
        4. python skills 入口额外要求首个参数是 ``<skill>/scripts/<script>.py``
           （``_is_allowed_python_skill_command``），不放行 skills 目录下任意文件。

        白名单匹配在剥引号 + 反斜杠转正斜杠的归一化串上做：容忍 Windows Agent 发出
        的 ``\\`` 分隔符路径与带引号的脚本路径，避免合法命令被误拒（matching 不改写
        实际执行的命令，放行时仍透传原始 input）。metachar 与 ``..`` 已先对原串及
        各归一化变体拒过，归一化只用于「是否命中白名单」的判定，不会放宽安全边界。
        """
        cmd = command.strip()
        if not cmd or cls._BASH_METACHARS_RE.search(cmd):
            return False
        unquoted = cmd.replace('"', "").replace("'", "")
        for variant in (cmd, unquoted.replace("\\", "/"), unquoted.replace("\\", "")):
            if cls._BASH_PATH_TRAVERSAL_RE.search(variant):
                return False
        normalized = unquoted.replace("\\", "/")
        for prefix in cls.WINDOWS_BASH_PREFIX_WHITELIST:
            if prefix == cls._PYTHON_SKILLS_PREFIX:
                if normalized.startswith(prefix) and cls._is_allowed_python_skill_command(normalized):
                    return True
            elif " " in prefix:
                if normalized.startswith(prefix):
                    return True
            elif normalized == prefix or normalized.startswith(prefix + " "):
                return True
        return False

    @classmethod
    def _is_allowed_python_skill_command(cls, normalized_cmd: str) -> bool:
        """Script entry check for ``python .claude/skills/...``: take the first argument (the script path) and require
        it to match ``.claude/skills/<skill>/scripts/<script>.py``. Restricting to explicit scripts entries keeps
        arbitrary files under the skills directory from being executable in the Windows fallback (no sandbox
        backstop).

        The input must be the string normalized by ``is_bash_command_whitelisted`` (quotes stripped, backslashes
        turned into forward slashes), so splitting on whitespace and taking the first argument is enough; no
        shell-level tokenizing is needed.

        ``python .claude/skills/...`` 的脚本入口校验：取首个参数（脚本路径），
        要求匹配 ``.claude/skills/<skill>/scripts/<script>.py``。约束到显式 scripts
        入口，避免 skills 目录下任意文件在 Windows 回退（无 sandbox 兜底）下可执行。

        入参须为 ``is_bash_command_whitelisted`` 归一化后的串（已剥引号、反斜杠转
        正斜杠），故按空白切分取首参即可，无需 shell 级 tokenize。
        """
        parts = normalized_cmd.split(maxsplit=2)
        if len(parts) < 2:
            return False
        return cls._SKILL_SCRIPT_RE.match(parts[1]) is not None

    @classmethod
    def format_bash_whitelist_deny_message(cls, command: str) -> str:
        """Deny message for the Windows fallback Bash whitelist. The allowed list is derived from
        WINDOWS_BASH_PREFIX_WHITELIST so the constant and the message cannot drift apart.

        Windows 回退 Bash 白名单拒绝文案。从 WINDOWS_BASH_PREFIX_WHITELIST
        派生 allowed 列表，避免常量与文案双份漂移。"""
        allowed_lines = "\n".join(f"  - {prefix}" for prefix in cls.WINDOWS_BASH_PREFIX_WHITELIST)
        return (
            f"Unauthorized Bash command: {command[:200]}\n"
            "The current Bash whitelist only allows these prefixes:\n"
            f"{allowed_lines}\n"
            "and the command must not contain shell metacharacters (; & | < > ` $ or newline) or .. path traversal -- "
            "split compound commands into separate calls, and do not use .. in script paths to leave the directory.\n"
            "python may only run .claude/skills/<skill>/scripts/<script>.py entry scripts.\n"
            "Other Bash commands are not available in Windows fallback mode."
        )

    # Read-only subagent (the ``name`` of the agent definition) -> all tools it may call. The ``tools`` in the agent
    # definition frontmatter make the CLI narrow the tools the subagent can see; this table rejects off-list calls
    # once more in the PreToolUse hook, so if the definition is widened or the CLI does not narrow per the
    # frontmatter, the subagent still cannot reach write tools. The two lists must match.
    # 只读子智能体（agent 定义的 ``name``）→ 它能调用的全部工具。agent 定义 frontmatter 的
    # ``tools`` 由 CLI 收窄子智能体看得到的工具；这张表在 PreToolUse hook 上再拒一次名单外的调用，
    # 定义被改宽或 CLI 未按 frontmatter 收窄时，子智能体照样碰不到写入工具。两处名单须一致。
    READ_ONLY_SUBAGENT_TOOLS: ClassVar[dict[str, frozenset[str]]] = {
        "review-footage": frozenset({"Read", "Glob", "Grep", "mcp__arcreel__inspect_video_units"}),
        "review-images": frozenset({"Read", "Glob", "Grep", "mcp__arcreel__inspect_images"}),
    }

    def check_subagent_tool(self, agent_type: object, tool_name: str) -> str | None:
        """Return a deny explanation when a read-only subagent calls a tool not on its list; other calls (including the
        main conversation) return None.

        只读子智能体调用名单外的工具时返回拒绝说明；其余调用（含主对话）返回 None。"""
        if not isinstance(agent_type, str):
            return None
        allowed = self.READ_ONLY_SUBAGENT_TOOLS.get(agent_type)
        if allowed is None or tool_name in allowed:
            return None
        return (
            f"Subagent {agent_type} is read-only and cannot call {tool_name}; "
            f"it may only use {', '.join(sorted(allowed))}. "
            f"If changes are needed, write the suggestion into the report for the main conversation to carry out."
        )

    def filter_allowed_tools(self, tools: list[str]) -> list[str]:
        """Filter allowed_tools by sandbox availability: with the sandbox off (Windows fallback), strip the Bash family
        so commands fall through to can_use_tool and the ``is_bash_command_whitelisted`` prefix whitelist; the
        other, mutually exclusive half of the kernel route (allowed by autoAllowBashIfSandboxed).

        按沙箱可用性过滤 allowed_tools：sandbox 关闭（Windows 回退）时剥离
        Bash 系列，让命令落到 can_use_tool 走 ``is_bash_command_whitelisted``
        前缀白名单——与内核路线（autoAllowBashIfSandboxed 放行）互斥的另一半。
        """
        if self.sandbox_enabled:
            return list(tools)
        bash_tools = set(self.BASH_TOOLS)
        return [t for t in tools if t not in bash_tools]

    @functools.cached_property
    def _sdk_tmp_prefixes(self) -> tuple[str, ...]:
        """Tmp root prefixes of SDK background task output (``<tmp>/claude-*/tasks``).

        The results of ``tempfile.gettempdir()`` and ``.resolve()`` are stable over the process lifetime, but
        ``_check_read_access`` is a per-tool-use hook, and recomputing each time would make useless ``.resolve()``
        system calls (lstat/readlink); cached_property computes it once. Covers cross-platform tmp roots (Linux
        ``/tmp``, macOS default ``/var/folders/.../T``, Windows ``%TEMP%``).

        Both the raw result of ``gettempdir()`` and the result after ``resolve()`` are listed, plus ``/tmp`` and
        ``/private/tmp``: on macOS ``/tmp`` is a symlink to ``/private/tmp`` (``/var`` likewise points to
        ``/private/var``), so listing only one form makes startswith mismatch.

        SDK 后台任务输出（``<tmp>/claude-*/tasks``）的 tmp 根前缀。

        ``tempfile.gettempdir()`` 与 ``.resolve()`` 的结果在进程生命周期内稳定，
        但 ``_check_read_access`` 是 per-tool-use 钩子，每次重算会做无谓的
        ``.resolve()`` 系统调用（lstat/readlink）——cached_property 算一次缓存。
        覆盖跨平台 tmp 根（Linux ``/tmp``、macOS 默认 ``/var/folders/.../T``、
        Windows ``%TEMP%``）。

        ``gettempdir()`` 的原始结果和 ``resolve()`` 后的结果都要列出，外加 ``/tmp``
        与 ``/private/tmp``：macOS 上 ``/tmp`` 是指向 ``/private/tmp`` 的符号链接
        （``/var`` 同理指向 ``/private/var``），只列一种形态时 startswith 会失配。
        """
        _tempdir = Path(tempfile.gettempdir())
        return (
            str(_tempdir / "claude-"),
            str(_tempdir.resolve() / "claude-"),
            # Fixed temp path prefix written by the SDK, matched literally.
            "/tmp/claude-",  # noqa: S108 -- SDK 写入的固定临时路径前缀，按字面匹配
            "/private/tmp/claude-",
        )

    @functools.cached_property
    def _claude_projects_dir_resolved(self) -> Path | None:
        """The resolved ``claude_projects_dir`` base directory (computed once per instance and cached).

        ``~/.claude`` may be symlinked by the user to a dotfiles / cloud-sync directory, while the compared
        ``resolved`` has already been through ``.resolve()``; if the two sides differ, is_relative_to mismatches and
        legitimate SDK tool-results reads are wrongly denied, so the base is resolved too (same convention as the
        tmp / project_root comparisons). Only this stable prefix needs resolving; the per-session ``encoded``
        subdirectory is a real directory created by the SDK, and plain string joining is enough, with no per-call
        resolve (``_check_read_access`` is a per-tool-use hook; avoid repeated lstat/readlink).

        resolve raises on symlink loops (RuntimeError) / parent directories without permission (OSError). The
        permission hook must fail closed: on resolution failure return None; the caller then skips the tool-results
        exception and falls through to the stricter deny branch, without letting the exception bubble up and abort
        the tool call.

        已 resolve 的 ``claude_projects_dir`` 基准目录（实例内算一次缓存）。

        ``~/.claude`` 可能被用户软链到 dotfiles / 云同步目录，而被比较的
        ``resolved`` 已 ``.resolve()`` 过，两侧不一致会让 is_relative_to 失配、
        误拒合法的 SDK tool-results 读取——故基准也 resolve（与 tmp / project_root
        比较保持同一口径）。只有这段稳定前缀需要 resolve；每会话变化的 ``encoded``
        子目录是 SDK 创建的真实目录、纯字符串拼接即可，无需 per-call resolve
        （``_check_read_access`` 是 per-tool-use 钩子，避免重复 lstat/readlink）。

        resolve 在符号链接环（RuntimeError）/ 无权限父目录（OSError）下会抛——
        权限钩子必须 fail-closed，解析失败返回 None，调用方据此跳过 tool-results
        例外、落到更严格的拒绝分支，不让异常冒泡中断工具调用。
        """
        try:
            return self.claude_projects_dir.resolve(strict=False)
        except (OSError, RuntimeError):
            return None

    @staticmethod
    def encode_sdk_project_path(project_cwd: Path) -> str:
        """Encode a project cwd the same way the SDK does for session storage:
        replace ``/`` and ``.`` with ``-``.
        """
        return project_cwd.as_posix().replace("/", "-").replace(".", "-")

    def _check_read_access(
        self, resolved: Path, project_cwd: Path, *, user_id: str, is_search: bool
    ) -> tuple[bool, str | None]:
        """Cross-project isolation + host filesystem lockdown for Read/Glob/Grep.

        The user memory directory is allowed; inside cwd is allowed (project memory is there); SDK tool-results /
        /tmp/claude-*/tasks are allowed as exceptions; everything else in the data root is denied (other projects,
        system entries, other users' memory, files directly under the root); reference material inside the repo root
        (lib/docs, etc.) is allowed; everything else (host filesystem: ~/.ssh, /etc, etc.) is denied by default.

        The data-root default deny must come before the repo-root allow: the data root often sits inside the repo
        root (dev default ``<repo root>/projects``, Docker ``/app/projects``); otherwise entries in the data root
        would be allowed as reference material. Likewise, if the search root of Glob/Grep (``is_search``) contains
        the data root, the recursion would scan into the data root, so it is denied as well.

        Membership in the data root is decided by the ``_normalize_path_for_protected_compare`` convention:
        ``resolve`` does not normalize case, and on case-insensitive volumes (macOS APFS, Windows NTFS default)
        ``<repo root>/PROJECTS/...`` and the data root are the same directory; comparing as-is would fall into the
        repo-root allow.

        Read/Glob/Grep 的跨项目隔离 + host 文件系统封锁。

        用户记忆目录放行；cwd 内放行（项目记忆在其中）；SDK tool-results / /tmp/claude-*/tasks 例外放行；
        数据根内其余一律拒（其他项目、系统条目、他人记忆、根下直放文件）；仓库根内参考资料
        （lib/docs 等）放行；其余（host 文件系统：~/.ssh、/etc 等）默认拒。

        数据根默认拒须排在仓库根放行之前：数据根常位于仓库根内（开发默认 ``<仓库根>/projects``、
        Docker ``/app/projects``），否则数据根里的条目会被当作参考资料放行。同理，Glob/Grep 的
        搜索根（``is_search``）若包含数据根，递归会扫进数据根，一并拒绝。

        数据根的归属判定走 ``_normalize_path_for_protected_compare`` 口径：``resolve`` 不规整
        大小写，大小写不敏感卷（macOS APFS、Windows NTFS 默认）上 ``<仓库根>/PROJECTS/...`` 与
        数据根是同一目录，按原样比对会落进仓库根放行。
        """
        if self._is_user_memory_path(resolved, user_id=user_id):
            return True, None
        if resolved.is_relative_to(project_cwd):
            return True, None
        # SDK tool-results exception (for the resolved base see _claude_projects_dir_resolved).
        # SDK tool-results 例外（已 resolve 的基准见 _claude_projects_dir_resolved）。
        claude_projects_dir = self._claude_projects_dir_resolved
        if claude_projects_dir is not None:
            sdk_project_dir = claude_projects_dir / self.encode_sdk_project_path(project_cwd)
            if resolved.is_relative_to(sdk_project_dir) and "tool-results" in resolved.parts:
                return True, None
        # SDK background task output exception (for the prefix computation see _sdk_tmp_prefixes, cached once per
        # instance).
        # SDK 后台任务输出例外（前缀计算见 _sdk_tmp_prefixes，实例内缓存一次）。
        if str(resolved).startswith(self._sdk_tmp_prefixes) and "tasks" in resolved.parts:
            return True, None
        # Inside the data root: the current project and the current user's memory were allowed above; everything else
        # is denied
        # 数据根内：当前项目与当前用户的记忆已在上面放行，其余一律拒
        if self._is_within_for_compare(resolved, self._layout.projects_dir):
            return False, (
                "Access denied: cross-project reads are not allowed "
                f"({resolved} is not in the current project {project_cwd})"
            )
        if self._is_within_for_compare(resolved, self.data_root):
            return False, (
                f"Access denied: inside the data root only the current project and your memory can be read ({resolved})"
            )
        if is_search and self._is_within_for_compare(self.data_root, resolved):
            return False, (
                "Access denied: the search scope includes the data root; narrow it to the current project "
                f"or a specific reference material directory ({resolved})"
            )
        # Reference material inside the repo root (lib/docs/agent_runtime_profile, etc.) is allowed
        # 仓库根内的参考资料（lib/docs/agent_runtime_profile 等）放行
        if resolved.is_relative_to(self.project_root):
            return True, None
        # All other paths (host filesystem: ~/.ssh, /etc, etc.) are denied by default / 其余路径（host 文件系统：~/.ssh、/etc 等）默认拒
        return False, (f"Access denied: the path is outside the project root ({resolved})")

    def _check_write_access(
        self, resolved: Path, project_cwd: Path, *, logical_norm: Path, user_id: str
    ) -> tuple[bool, str | None]:
        """Write constraints for Write/Edit: outside cwd (except the user memory directory) everything is denied;
        inside cwd, first apply the ``PROTECTED_WRITE_RULES`` rule table (``scripts/*.json`` / ``project.json`` /
        the final script_plan can only go through the consolidated MCP tools), then deny code extensions (the Agent
        does not write code).

        All cwd-relative checks (inside/outside cwd, protected-area hits) compare the target against the **base
        enumerated in both raw + resolved** forms: the ``resolved`` passed by the caller already has symlinks
        expanded, but ``project_cwd`` may be a symlink entry (macOS ``/var↔/private/var``, Linux symlinked project
        root). Building protected paths from the raw base only and comparing them as strings against the resolved
        target would mismatch -> bypass; enumerating both bases keeps the same convention.

        Write/Edit 的写入约束：cwd 外（用户记忆目录除外）一律拒，cwd 内先过 ``PROTECTED_WRITE_RULES`` 规则表
        （``scripts/*.json`` / ``project.json`` / 正式 script_plan——只能走收归后的 MCP
        工具），再拒代码扩展名（Agent 不写代码）。

        所有 cwd-relative 判定（cwd 内外、protected 区命中）都按 **base 同时枚举 raw + resolved**
        两种形式与 target 比对：caller 传入的 ``resolved`` 已展开 symlink，但 ``project_cwd`` 可能
        是 symlink 入口（macOS ``/var↔/private/var``、Linux symlinked 项目根）。仅用 raw base 拼
        protected 路径与 resolved target 字符串比对会失配 → bypass；同时枚举两种 base 保证同口径。
        """
        # Both raw + resolved base forms are enumerated once by _enumerate_cwd_bases, so under a symlinked
        # project_cwd, is_relative_to / the protected predicates do not miss because of a base<->target form mismatch.
        # bases are reused by each predicate in the rule table, which consume the list directly without a second
        # resolve (removing a redundant lstat).
        # raw + resolved 两种形式的 base 由 _enumerate_cwd_bases 一次性枚举，避免 symlinked
        # project_cwd 下 is_relative_to / 受保护谓词因 base↔target 形式不一致漏判。bases 复用
        # 给规则表各谓词,后者直接消费列表不再做第二次 resolve（消除冗余 lstat）。
        bases = self._enumerate_cwd_bases(project_cwd)

        # The user memory directory is outside cwd but is an Agent-writable area (project memory is inside cwd and
        # takes the regular path below); the code extension deny still applies: memory holds notes, and loosening
        # extensions would hand Bash executable scripts.
        # 用户记忆目录在 cwd 外但属 Agent 可写区（项目记忆在 cwd 内，走下面的常规路径）；
        # 代码扩展名拒仍然适用——记忆装的是笔记，放宽扩展名等于给 Bash 递可执行脚本。
        in_user_memory = self._is_user_memory_path(resolved, user_id=user_id)
        if not in_user_memory and not any(resolved.is_relative_to(base) for base in bases):
            return False, (f"Access denied: writing outside the current project directory is not allowed ({resolved})")

        for rule in self.PROTECTED_WRITE_RULES:
            if any(rule.matches(target, bases) for target in (resolved, logical_norm)):
                return False, rule.deny_message

        ext = resolved.suffix.lower()
        if ext in self._CODE_EXTENSIONS_FORBIDDEN:
            return False, (
                f"Creating/editing {ext} code files inside the project is not allowed. "
                "Write/Edit is for data files (.json/.md/.txt etc.); "
                "do code logic through the existing skill scripts."
            )

        return True, None

    @staticmethod
    def _enumerate_cwd_bases(project_cwd: Path) -> list[Path]:
        """List of project_cwd bases in raw + resolved forms.

        ``project_cwd`` may be a symlink entry (macOS ``/var↔/private/var``, Linux symlinked project root); building
        paths from the raw form only and comparing them against the resolved target would mismatch.
        ``_check_write_access`` (hook layer) and ``_build_protected_write_abs_paths`` (sandbox denyWrite) share this
        enumeration so both layers use the same path base.

        Fail closed when resolve fails: bases contain only raw (the hook layer still safely denies the write when
        the target is not under raw); add a warning to keep the diagnostic signal instead of swallowing it silently.

        raw + resolved 两种形式的 project_cwd base 列表。

        ``project_cwd`` 可能是 symlink 入口（macOS ``/var↔/private/var``、Linux
        symlinked 项目根），仅用 raw 形式拼路径与已 resolve 的 target 比对会失配。
        ``_check_write_access``（hook 层）与 ``_build_protected_write_abs_paths``
        （sandbox denyWrite）共用此枚举，保证两层路径基同口径。

        resolve 失败时 fail-closed：bases 仅含 raw（hook 层 target 不在 raw 下时
        拒绝写入仍安全），加 warning 保留诊断信号而非静默吞掉。
        """
        bases: list[Path] = [project_cwd]
        try:
            resolved_cwd = project_cwd.resolve(strict=False)
            if resolved_cwd != project_cwd:
                bases.append(resolved_cwd)
        except (OSError, RuntimeError) as exc:
            logger.warning(
                "Failed to resolve project_cwd, path fence falls back to raw base only: %s (%s)", project_cwd, exc
            )
        return bases

    @classmethod
    def _normalize_path_for_protected_compare(cls, path: Path | str) -> str:
        """Normalize a path string into a uniform key for protected-area comparison.

        Three steps, covering three kinds of form drift:

        - Windows extended-length prefix (backslash-backslash-?-backslash, see the original below): ``Path.resolve``
          returns the extended-length ``C:`` / ``UNC`` share form when the path approaches MAX_PATH or is a UNC
          share; mixed with the regular form in bases, startswith mismatches, so strip it to the regular form before
          comparing;
        - ``unicodedata.normalize("NFC", ...)``: macOS HFS+ stores file names in NFD; the NFD form returned by
          resolve and an NFC input are different strings even after casefold;
        - ``os.path.normcase`` + ``casefold``: normcase unifies Windows separators (``/``-> backslash, identity on
          POSIX); casefold handles case-insensitive comparison. Windows NTFS / macOS APFS default volumes are
          case-insensitive, and ``PROJECT.JSON`` and ``project.json`` point to the same physical file. On Linux
          case-sensitive volumes the Agent does not actually use case variants, and an occasional over-match does
          not break the fail-loud semantics.

        把路径字符串归一化为受保护区比对用的统一键。

        三步处理，覆盖三类形态漂移：

        - Windows ``\\\\?\\`` 扩展长度前缀：``Path.resolve`` 在路径接近 MAX_PATH 或
          UNC 共享时返回 ``\\\\?\\C:\\...`` / ``\\\\?\\UNC\\server\\...`` 形式，与常规
          形式混入 bases 时 startswith 失配——剥成常规形式再比；
        - ``unicodedata.normalize("NFC", ...)``：macOS HFS+ 按 NFD 存储文件名，
          resolve 返回的 NFD 形式与 NFC 输入即使 casefold 后仍是不同字符串；
        - ``os.path.normcase`` + ``casefold``：normcase 统一 Windows 分隔符
          （``/``→``\\``，POSIX 上恒等）；casefold 承担大小写不敏感比较——
          Windows NTFS / macOS APFS 默认卷大小写不敏感，``PROJECT.JSON`` 与
          ``project.json`` 指向同一物理文件。Linux case-sensitive 卷上 Agent
          实际不会用大小写变体，偶尔 over-match 不破坏 fail-loud 语义。
        """
        s = str(path)
        if s.startswith("\\\\?\\"):
            rest = s[4:]
            # \\?\UNC\server\share → \\server\share；\\?\C:\... → C:\...
            s = "\\\\" + rest[4:] if rest[:4].casefold() == "unc\\" else rest
        s = unicodedata.normalize("NFC", s)
        return os.path.normcase(s).casefold()

    @classmethod
    def _is_within_for_compare(cls, target: Path, base: Path) -> bool:
        """Whether ``target`` is ``base`` itself or a subpath of it, comparing both sides after normalizing with
        ``_normalize_path_for_protected_compare``.

        ``target`` 是否为 ``base`` 本身或其子路径，两侧按 ``_normalize_path_for_protected_compare`` 归一化后比对。"""
        target_s = cls._normalize_path_for_protected_compare(target)
        base_s = cls._normalize_path_for_protected_compare(base)
        return target_s == base_s or target_s.startswith(base_s.rstrip(os.sep) + os.sep)

    @classmethod
    def _is_protected_project_json(cls, target: Path, bases: list[Path]) -> bool:
        """Hits a protected project JSON (any .json under ``scripts/``, or the root ``project.json``).

        The caller should call it once with the "logical target" (normpath collapses `.`/`..` but does not expand
        symlinks) and once with the "resolved real target": either one falling into the protected area counts as a
        hit. This covers two kinds of bypass inside the project: a symlink start pointing at a protected path
        (resolved jumps outside) and a symlink end pointing at a protected path (logically outside, resolved jumps
        in).

        ``bases`` is passed once by the caller (`_check_write_access`) as the list of project_cwd in raw + resolved
        forms (comparing raw/resolved against the target by the same convention, avoiding misses under macOS
        ``/var↔/private/var`` and Linux symlinked project roots); this predicate consumes the ready list and does
        not resolve on its own (removing a redundant lstat).

        Both sides of the comparison are normalized by ``_normalize_path_for_protected_compare`` (NFC + normcase +
        casefold + stripping the extended-length prefix), handling three kinds of form drift: case, Unicode
        normalization form, and the Windows extended-length prefix.

        Same source as the sandbox ``denyWrite``; this predicate covers built-in Write/Edit (permission system, all
        platforms) and forms two layers with denyWrite (Bash subprocesses, kernel level).

        命中受保护的项目 JSON（``scripts/`` 下任意 .json，或根 ``project.json``）。

        caller 应分别对「逻辑目标」（normpath 收敛 `.`/`..` 但不展开 symlink）和「resolve
        后的真实目标」各调一次：任一落入 protected 区都判定命中——覆盖项目内 symlink 起点
        指 protected 路径（resolved 跳到外）与终点指 protected 路径（逻辑在外、resolved 跳入）
        两类绕过。

        ``bases`` 由 caller(`_check_write_access`)一次性传入 raw + resolved 两种形式的
        project_cwd 列表（同口径 raw/resolved 与 target 比对，避免 macOS ``/var↔/private/var``、
        Linux symlinked 项目根下漏判），本谓词消费现成 list 不再自行 resolve（消除冗余 lstat）。

        比对两侧都经 ``_normalize_path_for_protected_compare`` 归一化（NFC + normcase +
        casefold + 剥 ``\\\\?\\`` 前缀），处理大小写、Unicode 归一化形式与 Windows
        扩展长度前缀三类形态漂移。

        与 sandbox ``denyWrite`` 同源；此谓词覆盖内置 Write/Edit（权限系统，全平台），
        与 denyWrite（Bash 子进程，内核级）构成双层。
        """
        target_s = cls._normalize_path_for_protected_compare(target)

        for base in bases:
            if target_s == cls._normalize_path_for_protected_compare(base / "project.json"):
                return True
            scripts_dir = cls._normalize_path_for_protected_compare(base / "scripts")
            # Deny the scripts/ subtree (including the directory itself): sandbox denyWrite puts all of scripts/ under
            # kernel-level deny, and the hook layer must match. Otherwise the Agent could use Write to put
            # scripts/foo.bak / .tmp / .md into the script directory and break the project structure convention
            # (scripts/ is only for script .json; drafts go in drafts/). Also explicitly cover the directory path
            # itself (target == scripts_dir): if the Agent Writes using the directory name as a file path the
            # filesystem would refuse, but the hook layer fails fast first rather than relying on the OS backstop.
            # 拒绝 scripts/ 子树（含目录本身）：sandbox denyWrite 把整个 scripts/ 列入内核级 deny，
            # hook 层须保持一致——否则 Agent 用 Write 写 scripts/foo.bak / .tmp / .md 会污染剧本
            # 目录，破坏项目结构约定（scripts/ 是剧本 .json 专属，drafts/ 才放草稿）。
            # 同时显式覆盖目录路径本身（target == scripts_dir）：Agent 把目录名当文件路径 Write 时
            # 文件系统会拒，但 hook 层 fail-fast 优先，不依赖 OS 兜底。
            if target_s == scripts_dir or target_s.startswith(scripts_dir + os.sep):
                return True
        return False

    #: Normalized form of the write-denied script_plan file names (measured with the same ruler as the path
    #: comparison). The class body cannot call a classmethod, so it is declared here as a placeholder and the real
    #: value is assigned after ``PROTECTED_WRITE_RULES``.
    #: 写禁 script_plan 文件名的归一化形态（与路径比对同一把尺）。类体内不能调 classmethod，
    #: 故占位声明在此、实际值在 ``PROTECTED_WRITE_RULES`` 之后一并赋。
    _PROTECTED_SCRIPT_PLAN_FILENAMES_NORM: ClassVar[frozenset[str]] = frozenset()
    _PROTECTED_QUARANTINE_FILENAMES_NORM: ClassVar[frozenset[str]] = frozenset()

    @classmethod
    def _is_protected_edit_timeline(cls, target: Path, bases: list[Path]) -> bool:
        """Hits the edit timeline directory (the whole ``edit_timelines/`` subtree, including the directory itself).

        The revision chain and optimistic concurrency of edit timelines are maintained only by the edit timeline
        commands; editing directly would bypass revisions and the per-episode lock. ``bases`` and the target follow
        the same raw/resolved dual-form convention as ``_is_protected_project_json``.

        命中剪辑时间线目录（``edit_timelines/`` 整子树，含目录本身）。

        剪辑时间线的修订链与乐观并发只由剪辑时间线命令维护，直改会绕过修订与集内锁。
        ``bases`` 与 target 的 raw/resolved 双形式口径同 ``_is_protected_project_json``。
        """
        target_s = cls._normalize_path_for_protected_compare(target)
        for base in bases:
            timelines_dir = cls._normalize_path_for_protected_compare(base / "edit_timelines")
            if target_s == timelines_dir or target_s.startswith(timelines_dir + os.sep):
                return True
        return False

    @classmethod
    def _is_protected_source(cls, target: Path, bases: list[Path]) -> bool:
        """Hits the source directory (the whole ``source/`` subtree, including the directory itself).

        The whole source, episode sources and snapshots are written only through service commands: a change must
        remap the episode ledger according to the alignment before and after; editing directly would leave the
        ledger out of sync with the source. ``bases`` and the target follow the same raw/resolved dual-form
        convention as ``_is_protected_project_json``.

        命中源文目录（``source/`` 整子树，含目录本身）。

        整本源文、集原文与快照只经服务命令写入：改动要按改动前后的对齐重映射分集账本，直改会让账本与源文对不上。
        ``bases`` 与 target 的 raw/resolved 双形式口径同 ``_is_protected_project_json``。
        """
        target_s = cls._normalize_path_for_protected_compare(target)
        for base in bases:
            source_dir = cls._normalize_path_for_protected_compare(base / "source")
            if target_s == source_dir or target_s.startswith(source_dir + os.sep):
                return True
        return False

    @classmethod
    def _is_protected_trash(cls, target: Path, bases: list[Path]) -> bool:
        """Hits the project trash (the whole ``.arcreel/trash/`` subtree, including the directory itself).

        Deletion records are added and removed only by the trash module; writing directly could bypass "emptying and
        permanent deletion belong only to the creator". ``bases`` and the target follow the same raw/resolved
        dual-form convention as ``_is_protected_project_json``.

        命中项目回收站（``.arcreel/trash/`` 整子树，含目录本身）。

        删除记录只经回收站模块增删；直写能绕过「清空与彻底删除只属于创作者」。
        ``bases`` 与 target 的 raw/resolved 双形式口径同 ``_is_protected_project_json``。
        """
        target_s = cls._normalize_path_for_protected_compare(target)
        for base in bases:
            trash_dir = cls._normalize_path_for_protected_compare(base / ARCREEL_DIRNAME / TRASH_DIRNAME)
            if target_s == trash_dir or target_s.startswith(trash_dir + os.sep):
                return True
        return False

    @classmethod
    def _is_protected_media(cls, target: Path, bases: list[Path]) -> bool:
        """Hits a media directory (each whole subtree in ``AGENT_PROTECTED_MEDIA_DIRS``, including the directory
        itself).

        Media is written only through the generation and editing tools; writing or deleting directly would bypass
        the project trash, and accidental deletions could not be recovered (``docs/adr/0107``).

        命中媒体目录（``AGENT_PROTECTED_MEDIA_DIRS`` 各整子树，含目录本身）。

        媒体只经生成与编辑工具写入；直写或删除会绕过项目回收站，误删无法找回（``docs/adr/0107``）。
        """
        return any(
            cls._is_within_for_compare(target, base / name) for base in bases for name in AGENT_PROTECTED_MEDIA_DIRS
        ) or any(
            cls._normalize_path_for_protected_compare(target) == cls._normalize_path_for_protected_compare(base / name)
            for base in bases
            for name in AGENT_PROTECTED_MEDIA_FILES
        )

    @classmethod
    def _is_protected_versions(cls, target: Path, bases: list[Path]) -> bool:
        """Hits the version history directory (the whole ``versions/`` subtree, including the directory itself):
        version records and snapshots are maintained only by version management.

        命中版本历史目录（``versions/`` 整子树，含目录本身）：版本记录与快照只经版本管理维护。"""
        return any(cls._is_within_for_compare(target, base / "versions") for base in bases)

    @classmethod
    def _is_protected_formal_script_plan(cls, target: Path, bases: list[Path]) -> bool:
        """Hits a write-denied final script_plan (``AGENT_PROTECTED_SCRIPT_PLAN_FILENAMES`` under
        ``drafts/episode_N/``).

        Write-denied for the same reason as ``scripts/*.json`` / ``project.json``: these files have several write
        paths (migration read-modify-write, Web saves, regeneration / promotion writes, Agent edits), and all except
        the Agent hold the same per-path lock, ``ProjectManager.file_lock``. The Agent's Write/Edit runs inside the
        sandbox and cannot take that lock, so between a direct edit and a concurrent Web save there is a lost-update
        window. Use ``open_draft`` -> ``patch_draft`` -> promotion instead; disk writes only happen on the
        lock-holding promotion side.

        Match by file name, not by resolving the project variant: the write deny must hold before the session is
        assembled, while the project's content_mode / generation_mode can change at runtime. Recognizing one or two
        script_plan file names this project does not use is harmless; those files have no legitimate writer in that
        project anyway.

        Both final files and ``.invalid.json`` drafts are blocked: draft edits must go through the revisioned MCP
        tools so they share the per-path lock and OCC with Web/remote patch, promotion and generation, keeping
        direct writes from bypassing concurrency control.

        ``bases`` and the target follow the same raw/resolved dual-form convention as
        ``_is_protected_project_json``. Episode numbers are not enumerated; match on ``episode_*`` directory names,
        again because episodes are added and removed at runtime.

        命中受写禁的正式 script_plan（``drafts/episode_N/`` 下 ``AGENT_PROTECTED_SCRIPT_PLAN_FILENAMES``）。

        与 ``scripts/*.json`` / ``project.json`` 同一条理由收进写禁：这些文件各有多条写入路径
        （迁移读改写、Web 端保存、重生成 / 晋升写盘、Agent 修改），除 Agent 外都持
        ``ProjectManager.file_lock`` 的同一把 per-path 锁；Agent 的 Write/Edit 跑在沙箱里、
        取不到这把锁，直改与并发的 Web 端保存之间就是一个丢失更新窗口。改走
        ``open_draft`` → ``patch_draft`` → 晋升，写盘只发生在持锁的晋升侧。

        按文件名匹配、不按项目变体解析：写禁在会话装配前就要成立，而项目的 content_mode /
        generation_mode 运行时可变。多认一两个本项目用不到的 script_plan 文件名无害——那些文件在
        该项目里本就没有合法写入者。

        正式文件与 ``.invalid.json`` 草稿均拦截：草稿修改必须走 revisioned MCP 工具，才能与
        Web/remote patch、promotion 和 generation 共用 per-path 锁与 OCC，避免直写绕过并发控制。

        ``bases`` 与 target 的 raw/resolved 双形式口径同 ``_is_protected_project_json``。
        集号不枚举、按 ``episode_*`` 目录名匹配：同上，集是运行时增删的。
        """
        target_s = cls._normalize_path_for_protected_compare(target)
        for base in bases:
            drafts_dir = cls._normalize_path_for_protected_compare(base / "drafts")
            if not target_s.startswith(drafts_dir + os.sep):
                continue
            parts = target_s[len(drafts_dir) + 1 :].split(os.sep)
            if (
                len(parts) == 2
                and parts[0].startswith("episode_")
                and parts[1] in cls._PROTECTED_SCRIPT_PLAN_FILENAMES_NORM | cls._PROTECTED_QUARANTINE_FILENAMES_NORM
            ):
                return True
        return False


#: Single source of truth for protected write paths: each row declares the hook predicate, the deny message and the
#: sandbox denyWrite projection; ``_check_write_access`` (built-in Write/Edit) and ``_build_protected_write_abs_paths``
#: (Bash subprocesses, kernel level) project from the same table. The predicates reference class classmethods, so it is
#: assigned after the class body.
#:
#: - ``project_json``: "consolidated write entry": ``scripts/*.json`` and ``project.json`` can only go through MCP
#:   tools; both layers project the same coverage (the whole ``scripts/`` subtree + ``project.json``).
#: - ``edit_timeline``: "consolidated write entry": edit timelines can only get appended revisions through the edit
#:   timeline tools; both layers have the same coverage.
#: - ``source``: "consolidated write entry": the source can only be written through the tools that upload and edit
#:   sources, and changes remap the episode ledger by alignment; both layers have the same coverage.
#: - ``trash``: the project trash is added to and removed from only by the trash module; emptying and permanent
#:   deletion are open only to the creator; both layers have the same coverage.
#: - ``media`` / ``versions``: media and version history are written only by the generation tools and version
#:   management, and deleted only through the project trash; both layers have the same coverage.
#: - ``formal_script_plan``: "write entry holds the lock": the final script_plan has several other write paths that
#:   hold the same per-path lock; Write/Edit cannot take the lock, so a direct edit opens a lost-update window. The two
#:   layers are deliberately asymmetric: the sandbox denies the whole ``drafts/`` directory (the list is built once at
#:   session assembly and episodes are added and removed at runtime, so per-file enumeration would always miss; Bash
#:   has no legitimate writer anyway), while the hook denies the final script_plan and the four kinds of revisioned
#:   quarantine drafts.
#: 受保护写路径的单一真相源：每行声明 hook 谓词、拒绝文案与 sandbox denyWrite 投影，
#: ``_check_write_access``（内置 Write/Edit）与 ``_build_protected_write_abs_paths``
#: （Bash 子进程内核级）同表投影。谓词引用类的 classmethod，故在类体之后赋值。
#:
#: - ``project_json``：「写入口收归」——``scripts/*.json`` 与 ``project.json`` 只能走 MCP
#:   工具；两层投影同覆盖面（``scripts/`` 整子树 + ``project.json``）。
#: - ``edit_timeline``：「写入口收归」——剪辑时间线只能经剪辑时间线工具追加修订；两层同覆盖面。
#: - ``source``：「写入口收归」——源文只能经上传与编辑源文的工具写入，改动按对齐重映射分集账本；两层同覆盖面。
#: - ``trash``：项目回收站只经回收站模块增删，清空与彻底删除只开放给创作者；两层同覆盖面。
#: - ``media`` / ``versions``：媒体与版本历史只经生成工具与版本管理写入，删除只经项目回收站；两层同覆盖面。
#: - ``formal_script_plan``：「写入口持锁」——正式 script_plan 另有多条持同一把 per-path 锁的写入
#:   路径，Write/Edit 取不到锁，直改即丢失更新窗口。两层刻意不对称：sandbox 按 ``drafts/``
#:   整目录 deny（清单在会话装配期一次性构造，集是运行时增删的，逐文件枚举必然落空；Bash
#:   本就没有合法写入者），hook 拒正式 script_plan 与四类 revisioned quarantine 草稿。
AgentAccessPolicy.PROTECTED_WRITE_RULES = (
    ProtectedWriteRule(
        name="project_json",
        matches=AgentAccessPolicy._is_protected_project_json,
        deny_message=(
            "Access denied: scripts/*.json and project.json cannot be edited directly with Write/Edit; "
            "use the MCP tools instead -- script edits go through mcp__arcreel__patch_episode_script, "
            "characters/scenes/props through mcp__arcreel__patch_project, asset renames through "
            "mcp__arcreel__rename_asset."
        ),
        sandbox_subpaths=("scripts", "project.json"),
    ),
    ProtectedWriteRule(
        name="edit_timeline",
        matches=AgentAccessPolicy._is_protected_edit_timeline,
        deny_message=(
            "Access denied: edit timelines under edit_timelines/ cannot be written directly; every edit must "
            "append a revision through the edit timeline tools; "
            "create and copy with mcp__arcreel__create_timeline, view with mcp__arcreel__read_timeline, "
            "edit with mcp__arcreel__edit_timeline, rename with mcp__arcreel__rename_timeline, "
            "roll back with mcp__arcreel__restore_revision."
        ),
        sandbox_subpaths=("edit_timelines",),
    ),
    ProtectedWriteRule(
        name="source",
        matches=AgentAccessPolicy._is_protected_source,
        deny_message=(
            "Access denied: source texts under source/ cannot be written directly; changes must remap the "
            "episode ledger by alignment; "
            "add or fully replace a source with mcp__arcreel__upload_source; edit a whole-book source file or the "
            "original text of an episode that carries its own text with mcp__arcreel__edit_source_text. "
            "To delete or reorder whole-book source files, ask the user to do it in the \"Episodes\" view."
        ),
        sandbox_subpaths=("source",),
    ),
    ProtectedWriteRule(
        name="trash",
        matches=AgentAccessPolicy._is_protected_trash,
        deny_message=(
            "Access denied: .arcreel/trash/ is the project trash and cannot be written to or deleted from directly. "
            "Emptying the trash and permanent deletion can only be done by the user in the files view."
        ),
        sandbox_subpaths=(f"{ARCREEL_DIRNAME}/{TRASH_DIRNAME}",),
    ),
    ProtectedWriteRule(
        name="media",
        matches=AgentAccessPolicy._is_protected_media,
        deny_message=(
            "Access denied: files in the media directories ("
            + ", ".join(f"{name}/" for name in AGENT_PROTECTED_MEDIA_DIRS)
            + ") and the style_reference image in the root cannot be written, overwritten or deleted directly; "
            "media is only written by the generation and editing tools. "
            "Delete unreferenced files with mcp__arcreel__delete_project_file; the file moves to the project trash "
            "and can be restored with mcp__arcreel__restore_trash_record."
        ),
        sandbox_subpaths=(*AGENT_PROTECTED_MEDIA_DIRS, *AGENT_PROTECTED_MEDIA_FILES),
    ),
    ProtectedWriteRule(
        name="versions",
        matches=AgentAccessPolicy._is_protected_versions,
        deny_message=(
            "Access denied: versions/ is the version history and cannot be written, overwritten or deleted "
            "directly; version records and snapshots are only maintained by version management. "
            "Switch video versions with mcp__arcreel__select_video_version."
        ),
        sandbox_subpaths=("versions",),
    ),
    ProtectedWriteRule(
        name="formal_script_plan",
        matches=AgentAccessPolicy._is_protected_formal_script_plan,
        deny_message=(
            "Access denied: the final script_plan and drafts awaiting repair ("
            + " / ".join(sorted(AGENT_PROTECTED_SCRIPT_PLAN_FILENAMES))
            + ") cannot be edited directly with Write/Edit. "
            "These files share a file lock with web saves, migration read-modify-write and regeneration, and "
            "Write/Edit cannot take that lock, so direct edits and concurrent saves would lose each other's updates. "
            "Use the MCP tools instead -- "
            f'mcp__arcreel__{OPEN_DRAFT_TOOL_NAME}({{"episode_id": N, "doc_type": "..."}}) '
            "to read an editable draft, mcp__arcreel__patch_draft to submit changes, then "
            f"mcp__arcreel__{PROMOTE_TOOL_NAME} to validate and promote it back to the final file."
        ),
        sandbox_subpaths=("drafts",),
    ),
)

#: Normalized form of the write-denied file names (measured with the same ruler as the path comparison). The class body
#: cannot reference a classmethod, so it is assigned after the table.
#: 写禁文件名的归一化形态（与路径比对同一把尺）。类体内不能引用 classmethod，故在表之后赋值。
AgentAccessPolicy._PROTECTED_SCRIPT_PLAN_FILENAMES_NORM = frozenset(
    AgentAccessPolicy._normalize_path_for_protected_compare(Path(name))
    for name in AGENT_PROTECTED_SCRIPT_PLAN_FILENAMES
)
AgentAccessPolicy._PROTECTED_QUARANTINE_FILENAMES_NORM = frozenset(
    AgentAccessPolicy._normalize_path_for_protected_compare(Path(name))
    for name in (
        DRAMA_SCRIPT_PLAN_QUARANTINE_FILENAME,
        NARRATION_SCRIPT_PLAN_QUARANTINE_FILENAME,
        REFERENCE_VIDEO_SCRIPT_PLAN_QUARANTINE_FILENAME,
        REFERENCE_VIDEO_PROMPT_AUTHORING_QUARANTINE_FILENAME,
    )
)
