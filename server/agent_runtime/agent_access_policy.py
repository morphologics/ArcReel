"""Source of truth for Agent access rules: compiling the kernel sandbox settings and the application-layer hook
decisions share the same rules.

Zero I/O, built purely from process-level root paths (fake root paths work too); does not import SDK types. The SDK
wrapping (hook signatures, permission result types, permission chain order) stays in a thin adapter on the
session-management side (``server/agent_runtime/session_manager.py``).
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
from lib.episode.episode_paths import AGENT_PROTECTED_SCRIPT_PLAN_FILENAMES
from lib.infra.data_root_layout import DataRootLayout
from lib.project.project_trash import TRASH_DIRNAME

logger = logging.getLogger(__name__)

#: Media directories the Agent may not write directly: generated artifacts, asset sheets, grids, music and final cuts
#: all live here and are written only through the main process's tools.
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
    """Base directory where the SDK stores per-project session data."""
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
    """

    #: Rule name: a readable identifier for each row in the table; no runtime consumer (neither predicate nor
    #: projection looks up by name).
    name: str
    #: Hook-layer predicate: ``(target, bases) -> matched?``. The caller calls it once with the "logical target" and
    #: once with the "resolved target"; bases are the raw + resolved forms of project_cwd.
    matches: Callable[[Path, list[Path]], bool]
    deny_message: str
    #: Sandbox denyWrite projection: subpaths relative to the project_cwd base (a directory means the whole subtree is
    #: denied).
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
    """

    # Source repo root (resolved): ``.env`` / ``.env.*`` are relative to this root (dotenv loads from the repo root);
    # it is also the fence base for "allow reference material inside the repo".
    project_root: Path
    # Data root (resolved, app_data_dir() in production): reads denied by default, only the current project and the
    # current user's memory are allowed; the location of each entry under it is given by the data root layout.
    data_root: Path
    # Agent profile root (resolved, controlled by the caller's env resolution): where ``.claude/settings.json`` lives.
    agent_profile_root: Path
    # False means the kernel sandbox does not support the current platform (currently only Windows); Bash falls back
    # to the code whitelist.
    sandbox_enabled: bool = True
    in_docker: bool = False
    # Base directory where the SDK stores per-project session data (base for the tool-results read exception).
    claude_projects_dir: Path = field(default_factory=_default_claude_projects_dir)

    # Bash family tools: with the sandbox enabled they go into allowed_tools (allowed together with
    # autoAllowBashIfSandboxed); with the sandbox off (Windows fallback) they are stripped and commands fall through
    # to can_use_tool and the prefix whitelist (see ``filter_allowed_tools`` / ``is_bash_command_whitelisted``).
    BASH_TOOLS: ClassVar[tuple[str, ...]] = ("Bash", "BashOutput", "KillBash")

    # Entry prefix for python skills. Expected form ``python .claude/skills/<skill>/scripts/<script>.py <args>``: the
    # script path must be under some skill's scripts/ (checked by _SKILL_SCRIPT_RE), which stops any existing or
    # future file in the skills directory from being used as an executable entry. The Windows fallback has no sandbox
    # denyExec backstop, so a prefix-only allow would expose the whole skills tree as executable surface.
    _PYTHON_SKILLS_PREFIX: ClassVar[str] = "python .claude/skills/"
    _SKILL_SCRIPT_RE: ClassVar["re.Pattern[str]"] = re.compile(r"^\.claude/skills/[^/]+/scripts/[^/]+\.py$")

    # Bash command whitelist for the Windows fallback (sandbox_enabled=False): equivalent to the permissions.allow
    # section of settings.json before sandboxing. Also the single source of truth for the can_use_tool deny hint text
    # (format_bash_whitelist_deny_message derives from it).
    WINDOWS_BASH_PREFIX_WHITELIST: ClassVar[tuple[str, ...]] = (_PYTHON_SKILLS_PREFIX,)

    # Shell metachar blacklist for the Windows fallback whitelist: ``;`` ``&`` ``|`` ``<`` ``>`` `` ` `` ``$`` and
    # newline can all hang an arbitrary command after a whitelisted prefix (chaining/pipes/redirection/command
    # substitution). Quoting context is not parsed; an occurrence inside quotes also rejects the whole string. Better
    # a false reject (fail-closed); the deny message guides the Agent to rewrite the command.
    _BASH_METACHARS_RE: ClassVar["re.Pattern[str]"] = re.compile(r"[;&|<>`$\r\n]")

    # ``..`` path segments: ``python .claude/skills/../../evil.py`` has no metachar and satisfies the ``python
    # .claude/skills/`` prefix, but ``..`` escapes the skills directory to run any script. The Windows fallback has no
    # sandbox denyWrite/denyExec backstop, so the whole string is rejected. Only ``..`` segments bounded by
    # separators/whitespace/string start or end match, so file names like ``my..name`` are not hit.
    _BASH_PATH_TRAVERSAL_RE: ClassVar["re.Pattern[str]"] = re.compile(r"(?:^|[\s/\\])\.\.(?:[\s/\\]|$)")

    # Env var name patterns additionally matched when unsetting for Bash: a backstop for secret-like variables that
    # may be injected into the SDK subprocess or inherited from the host (e.g. GEMINI_CLI_IDE_AUTH_TOKEN); when the
    # list does not cover them, the pattern catches them.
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
    _SEARCH_TOOLS: ClassVar[set[str]] = {"Glob", "Grep"}
    #: Protected write path rule table: the single source of truth for hook denial and sandbox denyWrite. The
    #: predicates reference this class's classmethods, so it is assigned after the class body (see the end of the
    #: module); a new protected category only adds a row to that table.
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
        """
        try:
            p = Path(file_path)
            logical = p if p.is_absolute() else project_cwd / p
            # normpath collapses `.`/`..` but does not expand symlinks: keep both views, the "logical target" and the
            # "resolved real target", to detect two kinds of bypass: symlink start (logically in the protected area,
            # resolves outside) and symlink end (logically outside, resolves into the protected area).
            logical_norm = Path(os.path.normpath(str(logical)))
            resolved = logical.resolve()
        except (ValueError, OSError):
            return False, "Access denied: invalid file path"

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
        """
        layout = self._layout
        for system_dir in layout.system_dirs:
            try:
                system_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                logger.warning("Could not create data-root system directory, the CLI may skip the sandbox deny: %s", system_dir)
        entries: set[Path] = set(layout.system_dirs)
        try:
            entries.update(self.data_root.iterdir())
        except OSError:
            logger.warning("Could not list the data root, sandbox deny only covers the layout's registered system dirs: %s", self.data_root)
        entries.discard(layout.projects_dir)
        return sorted(str(entry) for entry in entries)

    def _user_memory_dir_or_none(self, user_id: str) -> Path | None:
        """The current user's memory directory; returns None when ``user_id`` is not a single path segment.

        The fence must fail closed: a directory derived from an invalid ``user_id`` would escape the data root and
        widen the allowed scope to arbitrary paths, so rather not allow the memory directory at all. Log a warning
        to keep the diagnostic signal.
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
        """
        parts = normalized_cmd.split(maxsplit=2)
        if len(parts) < 2:
            return False
        return cls._SKILL_SCRIPT_RE.match(parts[1]) is not None

    @classmethod
    def format_bash_whitelist_deny_message(cls, command: str) -> str:
        """Deny message for the Windows fallback Bash whitelist. The allowed list is derived from
        WINDOWS_BASH_PREFIX_WHITELIST so the constant and the message cannot drift apart.
        """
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
    READ_ONLY_SUBAGENT_TOOLS: ClassVar[dict[str, frozenset[str]]] = {
        "review-footage": frozenset({"Read", "Glob", "Grep", "mcp__arcreel__inspect_video_units"}),
        "review-images": frozenset({"Read", "Glob", "Grep", "mcp__arcreel__inspect_images"}),
    }

    def check_subagent_tool(self, agent_type: object, tool_name: str) -> str | None:
        """Return a deny explanation when a read-only subagent calls a tool not on its list; other calls (including the
        main conversation) return None.
        """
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
        """
        if self._is_user_memory_path(resolved, user_id=user_id):
            return True, None
        if resolved.is_relative_to(project_cwd):
            return True, None
        # SDK tool-results exception (for the resolved base see _claude_projects_dir_resolved).
        claude_projects_dir = self._claude_projects_dir_resolved
        if claude_projects_dir is not None:
            sdk_project_dir = claude_projects_dir / self.encode_sdk_project_path(project_cwd)
            if resolved.is_relative_to(sdk_project_dir) and "tool-results" in resolved.parts:
                return True, None
        # SDK background task output exception (for the prefix computation see _sdk_tmp_prefixes, cached once per
        # instance).
        if str(resolved).startswith(self._sdk_tmp_prefixes) and "tasks" in resolved.parts:
            return True, None
        # Inside the data root: the current project and the current user's memory were allowed above; everything else
        # is denied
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
        if resolved.is_relative_to(self.project_root):
            return True, None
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
        """
        # Both raw + resolved base forms are enumerated once by _enumerate_cwd_bases, so under a symlinked
        # project_cwd, is_relative_to / the protected predicates do not miss because of a base<->target form mismatch.
        # bases are reused by each predicate in the rule table, which consume the list directly without a second
        # resolve (removing a redundant lstat).
        bases = self._enumerate_cwd_bases(project_cwd)

        # The user memory directory is outside cwd but is an Agent-writable area (project memory is inside cwd and
        # takes the regular path below); the code extension deny still applies: memory holds notes, and loosening
        # extensions would hand Bash executable scripts.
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
        """
        bases: list[Path] = [project_cwd]
        try:
            resolved_cwd = project_cwd.resolve(strict=False)
            if resolved_cwd != project_cwd:
                bases.append(resolved_cwd)
        except (OSError, RuntimeError) as exc:
            logger.warning("Failed to resolve project_cwd, path fence falls back to raw base only: %s (%s)", project_cwd, exc)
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
        """
        s = str(path)
        if s.startswith("\\\\?\\"):
            rest = s[4:]
            s = "\\\\" + rest[4:] if rest[:4].casefold() == "unc\\" else rest
        s = unicodedata.normalize("NFC", s)
        return os.path.normcase(s).casefold()

    @classmethod
    def _is_within_for_compare(cls, target: Path, base: Path) -> bool:
        """Whether ``target`` is ``base`` itself or a subpath of it, comparing both sides after normalizing with
        ``_normalize_path_for_protected_compare``.
        """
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
            if target_s == scripts_dir or target_s.startswith(scripts_dir + os.sep):
                return True
        return False

    #: Normalized form of the write-denied script_plan file names (measured with the same ruler as the path
    #: comparison). The class body cannot call a classmethod, so it is declared here as a placeholder and the real
    #: value is assigned after ``PROTECTED_WRITE_RULES``.
    _PROTECTED_SCRIPT_PLAN_FILENAMES_NORM: ClassVar[frozenset[str]] = frozenset()

    @classmethod
    def _is_protected_edit_timeline(cls, target: Path, bases: list[Path]) -> bool:
        """Hits the edit timeline directory (the whole ``edit_timelines/`` subtree, including the directory itself).

        The revision chain and optimistic concurrency of edit timelines are maintained only by the edit timeline
        commands; editing directly would bypass revisions and the per-episode lock. ``bases`` and the target follow
        the same raw/resolved dual-form convention as ``_is_protected_project_json``.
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
        """
        return any(cls._is_within_for_compare(target, base / "versions") for base in bases)

    @classmethod
    def _matches_episode_draft(cls, target: Path, bases: list[Path], *, filenames: frozenset[str]) -> bool:
        """Match an episode-level filename under a project drafts directory."""
        target_s = cls._normalize_path_for_protected_compare(target)
        for base in bases:
            drafts_dir = cls._normalize_path_for_protected_compare(base / "drafts")
            if not target_s.startswith(drafts_dir + os.sep):
                continue
            parts = target_s[len(drafts_dir) + 1 :].split(os.sep)
            if len(parts) == 2 and parts[0].startswith("episode_") and parts[1] in filenames:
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
#:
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
        matches=lambda target, bases: AgentAccessPolicy._matches_episode_draft(
            target, bases, filenames=AgentAccessPolicy._PROTECTED_SCRIPT_PLAN_FILENAMES_NORM
        ),
        deny_message=(
            "Access denied: the final script plan ("
            + " / ".join(sorted(AGENT_PROTECTED_SCRIPT_PLAN_FILENAMES))
            + ") cannot be edited directly with Write/Edit. "
            "These files share a file lock with web saves, migration read-modify-write and regeneration, and "
            "Write/Edit cannot take that lock, so direct edits and concurrent saves would lose each other's updates. "
            "First read the script plan and its revision with mcp__arcreel__get_script_plan_content, "
            "then submit incremental changes with mcp__arcreel__patch_script_plan."
        ),
        sandbox_subpaths=("drafts",),
    ),
)

#: Normalized form of the write-denied file names (measured with the same ruler as the path comparison). The class body
#: cannot reference a classmethod, so it is assigned after the table.
AgentAccessPolicy._PROTECTED_SCRIPT_PLAN_FILENAMES_NORM = frozenset(
    AgentAccessPolicy._normalize_path_for_protected_compare(Path(name))
    for name in AGENT_PROTECTED_SCRIPT_PLAN_FILENAMES
)
