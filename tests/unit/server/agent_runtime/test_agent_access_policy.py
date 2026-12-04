"""Pure rule tests for AgentAccessPolicy: feed constructor arguments, assert allow/deny, no env/private-method monkeypatching.

Four path-ruling rules: deny sensitive files outside the data root + deny reads of the data root by default + deny writes outside cwd + deny code extensions.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from lib.agent.agent_memory_paths import project_memory_dir
from lib.infra.data_root_layout import DataRootLayout
from server.agent_runtime.agent_access_policy import AgentAccessPolicy

# Current user id passed per call (in production it comes from SessionManager's CurrentUser context).
_USER_ID = "default"


def _make_policy(tmp_path: Path, **overrides: object) -> AgentAccessPolicy:
    """Build a policy purely from tmp root paths: repo layout matches the old SessionManager fixture."""
    project_root = (tmp_path / "repo").resolve()
    kwargs: dict[str, object] = {
        "project_root": project_root,
        "data_root": project_root / "projects",
        "agent_profile_root": (tmp_path / "agent_runtime_profile").resolve(),
    }
    kwargs.update(overrides)
    return AgentAccessPolicy(**kwargs)


@pytest.fixture
def policy(tmp_path: Path) -> AgentAccessPolicy:
    project_root = tmp_path / "repo"
    project_root.mkdir()
    policy = _make_policy(tmp_path)
    (_projects_dir(policy) / "selfproj").mkdir(parents=True)
    (_projects_dir(policy) / "other").mkdir()
    (project_root / "lib").mkdir()
    return policy


def _projects_dir(policy: AgentAccessPolicy) -> Path:
    return DataRootLayout(policy.data_root).projects_dir


def _cwd(policy: AgentAccessPolicy) -> Path:
    return _projects_dir(policy) / "selfproj"


def test_pure_construction_with_fake_roots() -> None:
    """Fake root paths (not on disk) + sandbox_enabled are enough for pure construction; rulings work as usual."""
    fake = Path("/nonexistent/fake-root")
    policy = AgentAccessPolicy(
        project_root=fake / "repo",
        data_root=fake / "repo" / "projects",
        agent_profile_root=fake / "profile",
        sandbox_enabled=False,
        claude_projects_dir=fake / "claude" / "projects",
    )
    assert policy.sandbox_enabled is False
    cwd = DataRootLayout(fake / "repo" / "projects").projects_dir / "demo"
    allowed, _ = policy.check_path_access(str(cwd / "data.json"), "Read", cwd, user_id=_USER_ID)
    assert allowed
    allowed, reason = policy.check_path_access(str(fake / "repo" / ".env"), "Read", cwd, user_id=_USER_ID)
    assert not allowed
    assert reason
    assert "sensitive files" in reason


def test_policy_module_does_not_import_sdk_types() -> None:
    """The rule source of truth does not import SDK types; the SDK wrapper (permission result types, hook signatures) stays in the adapter."""
    module = sys.modules[AgentAccessPolicy.__module__]
    source = Path(module.__file__).read_text(encoding="utf-8")
    assert "claude_agent_sdk" not in source


def test_read_cwd_internal_passes(policy: AgentAccessPolicy) -> None:
    cwd = _cwd(policy)
    allowed, _ = policy.check_path_access(str(cwd / "data.json"), "Read", cwd, user_id=_USER_ID)
    assert allowed


def test_read_other_project_denied(policy: AgentAccessPolicy) -> None:
    cwd = _cwd(policy)
    allowed, reason = policy.check_path_access(
        str(_projects_dir(policy) / "other" / "x.json"), "Read", cwd, user_id=_USER_ID
    )
    assert not allowed
    assert "cross-project" in reason or "project" in reason


def test_read_lib_passes(policy: AgentAccessPolicy) -> None:
    """Non-projects paths outside cwd are readable (so the Agent can consult reference material such as docs/lib)."""
    cwd = _cwd(policy)
    allowed, _ = policy.check_path_access(str(policy.project_root / "lib" / "foo.py"), "Read", cwd, user_id=_USER_ID)
    assert allowed


def test_write_cwd_external_denied(policy: AgentAccessPolicy) -> None:
    cwd = _cwd(policy)
    allowed, reason = policy.check_path_access(
        str(policy.project_root / "lib" / "foo.json"), "Write", cwd, user_id=_USER_ID
    )
    assert not allowed
    assert "项目目录之外" in reason or "cwd" in reason or "project" in reason


def test_write_cwd_internal_code_ext_denied(policy: AgentAccessPolicy) -> None:
    cwd = _cwd(policy)
    for ext in (".py", ".js", ".ts", ".tsx", ".sh", ".yaml", ".yml", ".toml"):
        allowed, reason = policy.check_path_access(str(cwd / f"test{ext}"), "Write", cwd, user_id=_USER_ID)
        assert not allowed, f"扩展名 {ext} 应被拒"
        assert "code files" in reason or "扩展名" in reason


def test_write_cwd_internal_data_ext_allowed(policy: AgentAccessPolicy) -> None:
    cwd = _cwd(policy)
    for ext in (".json", ".md", ".txt", ".html", ".csv"):
        allowed, _ = policy.check_path_access(str(cwd / f"data{ext}"), "Write", cwd, user_id=_USER_ID)
        assert allowed, f"扩展名 {ext} 应允许"


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize("relative", ["scripts/episode_1.json", "scripts/episode_10.json", "project.json"])
def test_write_protected_project_json_denied(policy: AgentAccessPolicy, tool: str, relative: str) -> None:
    """scripts/*.json and project.json cannot be edited directly with Write/Edit; the error points to the MCP tools."""
    cwd = _cwd(policy)
    allowed, reason = policy.check_path_access(str(cwd / relative), tool, cwd, user_id=_USER_ID)
    assert not allowed, f"{tool} {relative} 应被拒"
    assert (reason and "patch_episode_script" in reason) or "patch_project" in (reason or "")


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize("relative", ["edit_timelines/episode_1/tl-0000abcd.json", "edit_timelines/notes.md"])
def test_write_edit_timeline_denied(policy: AgentAccessPolicy, tool: str, relative: str) -> None:
    """The edit timeline can only be written through the edit-timeline tools; the error points to the tools."""
    cwd = _cwd(policy)
    allowed, reason = policy.check_path_access(str(cwd / relative), tool, cwd, user_id=_USER_ID)
    assert not allowed, f"{tool} {relative} 应被拒"
    assert "get_timeline" in (reason or "")
    assert "manage_timeline" in (reason or "")
    assert "edit_timeline" in (reason or "")


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize(
    "relative", [".arcreel/trash/20261025T000000Z-0000abcd/record.json", ".arcreel/trash/x/files/notes.txt"]
)
def test_write_trash_denied(policy: AgentAccessPolicy, tool: str, relative: str) -> None:
    """The project trash is only modified through the trash module; a direct Agent write would bypass "emptying is creator-only". Project memory is unaffected."""
    cwd = _cwd(policy)
    allowed, reason = policy.check_path_access(str(cwd / relative), tool, cwd, user_id=_USER_ID)
    assert not allowed, f"{tool} {relative} 应被拒"
    assert ".arcreel/trash/" in (reason or "")
    assert policy.check_path_access(str(cwd / ".arcreel/memory/MEMORY.md"), tool, cwd, user_id=_USER_ID)[0]


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize(
    "relative",
    [
        "storyboards/scene_E1S01.png",
        "videos/scene_E1S01.mp4",
        "characters/derivatives/Alice/young.png",
        "reference_videos/thumbnails/E1U1.jpg",
        "renders/episode_1/final.mp4",
        "style_reference.png",
        "style_reference.jpg",
        "style_reference.jpeg",
        "style_reference.webp",
        "STYLE_REFERENCE.PNG",
    ],
)
def test_write_media_denied(policy: AgentAccessPolicy, tool: str, relative: str) -> None:
    """Media is only written through the generation and editing tools; a direct Agent write or delete would bypass the project trash. The error points to the trash delete tool."""
    cwd = _cwd(policy)
    allowed, reason = policy.check_path_access(str(cwd / relative), tool, cwd, user_id=_USER_ID)
    assert not allowed, f"{tool} {relative} 应被拒"
    assert "delete_project_file" in (reason or "")


def test_protected_media_covers_every_public_media_location() -> None:
    """The write-protection table is enumerated from the single definition of media: every media directory readable
    via the public endpoint and the media files at the project root are under Agent write protection. If a new
    media location were registered only with the public endpoint, the Agent could bypass the project trash and overwrite or delete it.
    """
    from lib.project.data_validator import DataValidator
    from server.agent_runtime.agent_access_policy import AGENT_PROTECTED_MEDIA_DIRS, AGENT_PROTECTED_MEDIA_FILES
    from server.routers.files import PUBLIC_MEDIA_DIRS, is_public_media_path

    assert set(AGENT_PROTECTED_MEDIA_DIRS) >= PUBLIC_MEDIA_DIRS
    root_media = {name for name in DataValidator.ALLOWED_ROOT_ENTRIES if is_public_media_path((name,))}
    assert root_media
    assert root_media <= set(AGENT_PROTECTED_MEDIA_FILES)


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize("relative", ["versions/versions.json", "versions/storyboards/scene_E1S01_v1_20261025.png"])
def test_write_version_history_denied(policy: AgentAccessPolicy, tool: str, relative: str) -> None:
    """Version history is only maintained through version management; a direct Agent write or delete would bypass the project trash."""
    cwd = _cwd(policy)
    allowed, reason = policy.check_path_access(str(cwd / relative), tool, cwd, user_id=_USER_ID)
    assert not allowed, f"{tool} {relative} 应被拒"
    assert "versions/" in (reason or "")


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize(
    "relative", ["source/novel.txt", "source/episode_1.txt", "source/snapshots/novel.txt", "source/new.md"]
)
def test_write_source_denied(policy: AgentAccessPolicy, tool: str, relative: str) -> None:
    """source/ can only be written through service commands; the error points to the tools for uploading and editing source text."""
    cwd = _cwd(policy)
    allowed, reason = policy.check_path_access(str(cwd / relative), tool, cwd, user_id=_USER_ID)
    assert not allowed, f"{tool} {relative} 应被拒"
    assert "upload_source" in (reason or "")
    assert "edit_source_text" in (reason or "")


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize(
    "relative",
    [
        "drafts/episode_1/script_plan_reference_units.json",
        "drafts/episode_12/script_plan_reference_units.json",
        "drafts/episode_1/SCRIPT_PLAN_REFERENCE_UNITS.JSON",
        "drafts/episode_1/script_plan_normalized_script.json",
        "drafts/episode_12/script_plan_normalized_script.json",
        "drafts/episode_1/SCRIPT_PLAN_NORMALIZED_SCRIPT.JSON",
        "drafts/episode_1/script_plan_segments.json",
        "drafts/episode_12/script_plan_segments.json",
        "drafts/episode_1/SCRIPT_PLAN_SEGMENTS.JSON",
    ],
)
def test_write_formal_script_plan_denied(policy: AgentAccessPolicy, tool: str, relative: str) -> None:
    """三条路线的正式 script_plan 都不可用 Write/Edit 直改：它另有几条持同一把 per-path 锁的写入路径
    （迁移 / Web 端保存 / 晋升），沙箱内的 Write/Edit 取不到锁，直改即丢失更新窗口。
    报错要指向脚本规划增量编辑工具，否则 Agent 只知被拒、不知改道哪里。"""
    cwd = _cwd(policy)
    allowed, reason = policy.check_path_access(str(cwd / relative), tool, cwd, user_id=_USER_ID)
    assert not allowed, f"{tool} {relative} 应被拒"
    assert reason
    assert "mcp__arcreel__get_script_plan_content" in reason
    assert "mcp__arcreel__patch_script_plan" in reason


def test_protected_script_plan_filenames_match_shared_constant() -> None:
    """The write-deny list only trusts the one constant in lib.episode.episode_paths: if the rule table and the file-name
    source of truth were declared separately, a rename or new variant would land in only one place, leaving a silent
    bypass where "the file was renamed but the deny still blocks the old name".
    """
    from lib.episode.episode_paths import AGENT_PROTECTED_SCRIPT_PLAN_FILENAMES

    assert (
        frozenset(
            AgentAccessPolicy._normalize_path_for_protected_compare(Path(name))
            for name in AGENT_PROTECTED_SCRIPT_PLAN_FILENAMES
        )
        == AgentAccessPolicy._PROTECTED_SCRIPT_PLAN_FILENAMES_NORM
    )


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize(
    "relative",
    [
        "drafts/episode_1/script_plan_narration_segments.json",
        "drafts/script_plan_reference_units.json",
        "drafts/episode_1/sub/script_plan_reference_units.json",
    ],
)
def test_write_near_formal_script_plan_allowed(policy: AgentAccessPolicy, tool: str, relative: str) -> None:
    """The write deny does not spill over to unregistered neighbors in the same directory."""
    cwd = _cwd(policy)
    allowed, reason = policy.check_path_access(str(cwd / relative), tool, cwd, user_id=_USER_ID)
    assert allowed, f"{tool} {relative} 应允许，却被拒：{reason}"


@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_write_protected_scripts_dir_itself_denied(policy: AgentAccessPolicy, tool: str) -> None:
    """The `scripts/` directory path itself (without trailing sep) must also be denied: defense in depth,
    without relying on the OS to catch an Agent typo that uses the directory name as a file path.
    """
    cwd = _cwd(policy)
    allowed, reason = policy.check_path_access(str(cwd / "scripts"), tool, cwd, user_id=_USER_ID)
    assert not allowed
    assert reason
    assert "patch_episode_script" in reason or "patch_project" in reason


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize(
    "relative",
    ["scripts/episode_1.bak", "scripts/notes.md", "scripts/.tmp", "scripts/subdir/anything.txt"],
)
def test_write_protected_scripts_non_json_denied(policy: AgentAccessPolicy, tool: str, relative: str) -> None:
    """Any file type under `scripts/` must be denied (not just .json): sandbox denyWrite puts the whole scripts/ into
    a kernel-level deny; the hook layer must stay consistent so the Agent cannot pollute the script directory with Write.
    """
    cwd = _cwd(policy)
    allowed, reason = policy.check_path_access(str(cwd / relative), tool, cwd, user_id=_USER_ID)
    assert not allowed, f"{tool} {relative} 应被拒"
    assert reason
    assert "patch_episode_script" in reason or "patch_project" in reason


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize(
    "relative",
    ["PROJECT.JSON", "Project.Json", "scripts/EPISODE_1.JSON", "Scripts/episode_1.json"],
)
def test_write_protected_case_variants_denied(policy: AgentAccessPolicy, tool: str, relative: str) -> None:
    """Case variants (PROJECT.JSON / Scripts/x.json) point to the same physical file on default Windows NTFS / macOS APFS
    volumes; a case-sensitive Path string comparison would miss them. With `_is_protected_project_json`
    comparing via casefold, such variants must also be denied, otherwise the Agent could bypass the guard by changing case.
    """
    cwd = _cwd(policy)
    allowed, reason = policy.check_path_access(str(cwd / relative), tool, cwd, user_id=_USER_ID)
    assert not allowed, f"{tool} {relative} 应被拒"
    assert reason
    assert "patch_episode_script" in reason or "patch_project" in reason


@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_write_protected_via_symlink_project_json_denied(policy: AgentAccessPolicy, tool: str) -> None:
    """When `project.json` itself is made into an in-project symlink (pointing to another in-project file), it must still be denied,
    to prevent bypassing the protected-area check by "swapping the entry point for a symlink". Comparing only resolved paths would mismatch.
    """
    cwd = _cwd(policy)
    real = cwd / "other.json"
    real.write_text("{}", encoding="utf-8")
    link = cwd / "project.json"
    link.symlink_to(real)
    allowed, reason = policy.check_path_access(str(link), tool, cwd, user_id=_USER_ID)
    assert not allowed, "symlink 形态的 project.json 写入应被拒"
    assert reason
    assert "patch_project" in reason or "patch_episode_script" in reason


@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_write_protected_via_symlink_scripts_dir_denied(policy: AgentAccessPolicy, tool: str) -> None:
    """When the whole `scripts/` directory is made into an in-project symlink, writes to .json files under it must still be denied."""
    cwd = _cwd(policy)
    real_dir = cwd / "data"
    real_dir.mkdir()
    link_dir = cwd / "scripts"
    link_dir.symlink_to(real_dir)
    target = link_dir / "episode_1.json"
    allowed, reason = policy.check_path_access(str(target), tool, cwd, user_id=_USER_ID)
    assert not allowed, "symlink 形态的 scripts/ 下 .json 写入应被拒"
    assert reason
    assert "patch_episode_script" in reason or "patch_project" in reason


@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_write_protected_with_symlinked_project_cwd_denied(
    policy: AgentAccessPolicy, tmp_path: Path, tool: str
) -> None:
    """When project_cwd itself is a symlink to the real project directory (macOS /var to /private/var, Linux
    symlinked project root), `_is_protected_project_json` must resolve the base once before joining the protected
    paths, to avoid a bypass where the resolved target and the raw base strings differ.
    """
    real_root = tmp_path / "real_data"
    (real_root / "projects" / "selfproj").mkdir(parents=True)
    link_cwd = _projects_dir(policy) / "selfproj_link"
    link_cwd.symlink_to(real_root / "projects" / "selfproj")

    # The caller passes the symlinked cwd; logical.resolve() inside check_path_access expands the symlink,
    # then _check_write_access compares the resolved target with the original link_cwd. If the base is not
    # resolved too, the strings differ and the check misses.
    allowed, reason = policy.check_path_access(str(link_cwd / "project.json"), tool, link_cwd, user_id=_USER_ID)
    assert not allowed, "symlinked project_cwd 下 project.json 写入应被拒"
    assert reason
    assert "patch_project" in reason or "patch_episode_script" in reason

    allowed, reason = policy.check_path_access(
        str(link_cwd / "scripts" / "episode_1.json"), tool, link_cwd, user_id=_USER_ID
    )
    assert not allowed, "symlinked project_cwd 下 scripts/*.json 写入应被拒"
    assert reason
    assert "patch_episode_script" in reason or "patch_project" in reason


def test_protected_json_predicate_normalizes_nfd_and_case() -> None:
    """NFC/NFD and mixed-case forms must all match: macOS HFS+ stores file names as NFD, so the target returned by
    resolve and the NFC base are still different strings even after casefold. The protected comparison
    must normalize to NFC first, then compare case-insensitively.
    """
    base_nfc = Path("/data/projects/café")
    target_nfd = Path("/data/projects/café/project.json")
    assert AgentAccessPolicy._is_protected_project_json(target_nfd, [base_nfc])

    target_mixed = Path("/data/projects/CAFÉ/SCRIPTS/EPISODE_1.JSON")
    assert AgentAccessPolicy._is_protected_project_json(target_mixed, [base_nfc])

    base_nfd = Path("/data/projects/café")
    target_nfc = Path("/data/projects/café/scripts/episode_1.json")
    assert AgentAccessPolicy._is_protected_project_json(target_nfc, [base_nfd])

    other = Path("/data/projects/cafe_other/project.json")
    assert not AgentAccessPolicy._is_protected_project_json(other, [base_nfc])


def test_normalize_path_for_protected_compare_strips_windows_extended_prefix() -> None:
    """The Windows extended-length path prefix (returned by resolve for long/UNC paths) and the regular form
    must normalize to the same comparison key, otherwise startswith mismatches when bases mix both forms.
    Helper-level unit test; real-machine Windows end-to-end verification is tracked separately.
    """
    norm = AgentAccessPolicy._normalize_path_for_protected_compare
    assert norm("\\\\?\\C:\\data\\projects\\demo") == norm("C:\\data\\projects\\demo")
    assert norm("\\\\?\\UNC\\server\\share\\proj") == norm("\\\\server\\share\\proj")
    assert norm("/data/projects/demo") == norm("/data/projects/demo")


def test_write_drafts_still_allowed(policy: AgentAccessPolicy) -> None:
    """Legitimate draft writes are unaffected (drafts/*.md, .json outside scripts)."""
    cwd = _cwd(policy)
    for relative in ("drafts/episode_1/script_plan_segments.md", "config_data.json"):
        allowed, _ = policy.check_path_access(str(cwd / relative), "Write", cwd, user_id=_USER_ID)
        assert allowed, f"{relative} 应允许"


@pytest.mark.parametrize(
    "relative",
    [
        ".env",
        ".env.local",
        ".env.production",
    ],
)
@pytest.mark.parametrize("tool", ["Read", "Write", "Edit", "Glob", "Grep"])
def test_sensitive_file_denied(policy: AgentAccessPolicy, tool: str, relative: str) -> None:
    """敏感文件无论 Read 还是 Write 一律拒，且报错信息包含"sensitive files"。"""
    cwd = _cwd(policy)
    # Whether the file actually exists does not affect the deny ruling (resolve() still returns an absolute path for nonexistent paths)
    target = policy.project_root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    allowed, reason = policy.check_path_access(str(target), tool, cwd, user_id=_USER_ID)
    assert not allowed, f"{tool} {relative} 应被拒"
    assert reason
    assert "sensitive files" in reason


@pytest.mark.parametrize("tool", ["Read", "Write", "Edit", "Glob", "Grep"])
def test_agent_profile_settings_denied(policy: AgentAccessPolicy, tool: str) -> None:
    """The sensitive check targets the agent_profile_root passed at construction, not a hard-coded path under the source root."""
    cwd = _cwd(policy)
    target = policy.agent_profile_root / ".claude" / "settings.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    allowed, reason = policy.check_path_access(str(target), tool, cwd, user_id=_USER_ID)
    assert not allowed, f"{tool} agent_profile settings.json 应被拒"
    assert reason
    assert "sensitive files" in reason


def test_read_host_file_outside_project_root_denied(policy: AgentAccessPolicy, tmp_path: Path) -> None:
    """Host files outside project_root (~/.ssh, /etc, etc.) may not be Read/Glob/Grep'd."""
    cwd = _cwd(policy)
    # tmp_path is outside policy.project_root (project_root = tmp_path / "repo")
    outside = tmp_path / "host_fake_ssh"
    outside.mkdir()
    (outside / "id_rsa").write_text("secret", encoding="utf-8")
    for tool in ("Read", "Glob", "Grep"):
        allowed, reason = policy.check_path_access(str(outside / "id_rsa"), tool, cwd, user_id=_USER_ID)
        assert not allowed, f"{tool} 不应允许读 project_root 外的 host 文件"
        assert reason
        assert "outside the project root" in reason


def test_sensitive_glob_pattern_does_not_overmatch(policy: AgentAccessPolicy) -> None:
    """`.env.*` must not hit legitimate directories/files named like `.environment`."""
    cwd = _cwd(policy)
    legal = policy.project_root / ".environment"
    legal.parent.mkdir(parents=True, exist_ok=True)
    allowed, _ = policy.check_path_access(str(legal), "Read", cwd, user_id=_USER_ID)
    assert allowed, ".environment 是合法文件，不应被 `.env.*` glob 误伤"


@pytest.mark.parametrize("tool", ["Read", "Glob", "Grep"])
def test_read_of_data_root_outside_current_project_and_memory_denied(policy: AgentAccessPolicy, tool: str) -> None:
    """When the data root lives inside the repo root (default dev layout), entries in the data root are not allowed just for being "reference material inside the repo root":
    system entries registered in the layout, old-layout leftovers, entries not registered in the layout, and loose files under the root and project directory are all denied.
    """
    layout = DataRootLayout(policy.data_root)
    assert policy.data_root.is_relative_to(policy.project_root)
    entries = [entry for entry in layout.top_level_entries if entry != layout.projects_dir]
    entries += [
        policy.data_root / name
        for name in (".arcreel.db", ".arcreel", ".system_config.json", "stray.txt", "future_dir")
    ]
    entries += [layout.projects_dir, layout.projects_dir / "stray.txt"]
    for entry in entries:
        for target in (entry, entry / "nested.json"):
            allowed, reason = policy.check_path_access(str(target), tool, _cwd(policy), user_id=_USER_ID)
            assert not allowed, f"{tool} {target} 应被拒"
            assert reason


def test_build_sandbox_settings_disabled_returns_only_enabled_false(tmp_path: Path) -> None:
    """With sandbox_enabled=False (Windows fallback) only {"enabled": False} is returned."""
    policy = _make_policy(tmp_path, sandbox_enabled=False)
    cwd = _projects_dir(policy) / "demo"
    assert policy.build_sandbox_settings(cwd) == {"enabled": False}


def test_build_sandbox_settings_enabled_returns_full_config(tmp_path: Path) -> None:
    """With sandbox_enabled=True both outbound traffic and loopback are explicitly allowed, and the file fence stays complete."""
    policy = _make_policy(tmp_path, sandbox_enabled=True)
    cwd = _projects_dir(policy) / "demo"
    settings = policy.build_sandbox_settings(cwd)
    assert settings["enabled"] is True
    assert settings["autoAllowBashIfSandboxed"] is True
    assert settings["allowUnsandboxedCommands"] is False
    # Omitting the network key means zero pre-allowance (all outbound cut off); allowing everything must explicitly write ``*``;
    # loopback is controlled separately by allowLocalBinding, which allowedDomains does not cover.
    assert settings["network"] == {"allowedDomains": ["*"], "allowLocalBinding": True}
    assert "denyRead" in settings["filesystem"]
    assert str(cwd / "project.json") in settings["filesystem"]["denyWrite"]


def test_build_sandbox_settings_in_docker_enables_weaker_nested(tmp_path: Path) -> None:
    """in_docker passes through to enableWeakerNestedSandbox; defaults to False outside Docker."""
    cwd = _projects_dir(_make_policy(tmp_path)) / "demo"
    assert _make_policy(tmp_path).build_sandbox_settings(cwd)["enableWeakerNestedSandbox"] is False
    assert _make_policy(tmp_path, in_docker=True).build_sandbox_settings(cwd)["enableWeakerNestedSandbox"] is True


def test_build_sandbox_settings_denies_write_to_project_json(policy: AgentAccessPolicy) -> None:
    """With the sandbox enabled, denyWrite covers scripts/, project.json, edit_timelines/, drafts/, source/, .arcreel/trash/, media directories and versions/ (kernel-level block for Bash subprocesses)."""
    cwd = _cwd(policy)
    settings = policy.build_sandbox_settings(cwd)
    deny_write = settings["filesystem"]["denyWrite"]
    assert str(cwd / "scripts") in deny_write
    assert str(cwd / "project.json") in deny_write
    assert str(cwd / "drafts") in deny_write
    assert str(cwd / "edit_timelines") in deny_write
    assert str(cwd / "source") in deny_write
    assert str(cwd / ".arcreel/trash") in deny_write
    assert str(cwd / "storyboards") in deny_write
    assert str(cwd / "characters") in deny_write
    assert str(cwd / "versions") in deny_write
    for ext in ("png", "jpg", "jpeg", "webp"):
        assert str(cwd / f"style_reference.{ext}") in deny_write


def test_build_sandbox_settings_denies_drafts_dir_not_per_episode_files(policy: AgentAccessPolicy) -> None:
    """``drafts/`` is denied as a whole directory, not enumerated per file: the list is built once when the session is assembled, while episodes are
    added and removed at runtime. On the main flow "split off episode N, then edit it, within the same session", per-file enumeration would always miss.
    Deliberately asymmetric with the hook layer (the hook only denies the final script_plan; drafts are left to the built-in Edit).
    """
    cwd = _cwd(policy)
    deny_write = policy.build_sandbox_settings(cwd)["filesystem"]["denyWrite"]
    assert str(cwd / "drafts") in deny_write
    assert not any("episode_" in p for p in deny_write)


def test_build_sandbox_settings_deny_write_includes_resolved_paths(policy: AgentAccessPolicy, tmp_path: Path) -> None:
    """When project_cwd is a symlink entry point (macOS /var to /private/var, Linux symlinked
    project root), denyWrite must enumerate both the raw and resolved forms: if the sandbox implementation
    compares string paths, registering only the raw form would mismatch when a Bash subprocess writes the
    resolved path after symlink resolution. Same basis as the bases in _check_write_access.
    """
    real_root = tmp_path / "real_data"
    (real_root / "projects" / "selfproj").mkdir(parents=True)
    link_cwd = _projects_dir(policy) / "selfproj_link"
    link_cwd.symlink_to(real_root / "projects" / "selfproj")

    settings = policy.build_sandbox_settings(link_cwd)
    deny_write = settings["filesystem"]["denyWrite"]
    resolved_cwd = link_cwd.resolve()
    assert resolved_cwd != link_cwd
    assert str(link_cwd / "scripts") in deny_write
    assert str(link_cwd / "project.json") in deny_write
    assert str(link_cwd / "drafts") in deny_write
    assert str(resolved_cwd / "scripts") in deny_write
    assert str(resolved_cwd / "project.json") in deny_write
    assert str(resolved_cwd / "drafts") in deny_write
    assert len(deny_write) == len(set(deny_write))


def test_sandbox_denies_read_of_existing_sensitive_files_outside_data_root(tmp_path: Path) -> None:
    """Sensitive files outside the data root go into denyRead one by one if they currently exist; nonexistent ones are skipped."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".env").write_text("X=1", encoding="utf-8")
    (root / ".env.local").write_text("Y=2", encoding="utf-8")
    profile_dir = tmp_path / "agent_runtime_profile"
    (profile_dir / ".claude").mkdir(parents=True)
    (profile_dir / ".claude" / "settings.json").write_text("{}", encoding="utf-8")

    policy = _make_policy(tmp_path)
    deny_read = policy.build_sandbox_settings(_projects_dir(policy) / "demo")["filesystem"]["denyRead"]

    assert str(root.resolve() / ".env") in deny_read
    assert str(root.resolve() / ".env.local") in deny_read
    assert str(profile_dir.resolve() / ".claude" / "settings.json") in deny_read
    assert all(".env.production" not in p for p in deny_read)


def test_sandbox_denies_read_of_every_data_root_entry_but_projects(policy: AgentAccessPolicy) -> None:
    """Bash does not go through the read hook: top-level entries in the data root other than the project directory, including old-layout leftovers and entries not registered in the layout,
    are all in denyRead; the project directory is not, so Bash reads and writes the current project as usual.
    """
    root = policy.data_root
    (root / "arcreel.db").write_bytes(b"db")
    (root / ".arcreel.db-wal").write_bytes(b"wal")
    (root / ".arcreel" / "users").mkdir(parents=True)
    (root / ".system_config.json").write_text("{}", encoding="utf-8")
    (root / "future_dir").mkdir()

    deny_read = policy.build_sandbox_settings(_cwd(policy))["filesystem"]["denyRead"]

    for name in ("arcreel.db", ".arcreel.db-wal", ".arcreel", ".system_config.json", "future_dir"):
        assert str(root / name) in deny_read
    for system_dir in DataRootLayout(root).system_dirs:
        assert str(system_dir) in deny_read
    assert not any(_cwd(policy).is_relative_to(path) for path in deny_read)


def test_sandbox_denies_system_dirs_created_after_session_start(policy: AgentAccessPolicy) -> None:
    """The CLI skips nonexistent deny paths, while the fence is compiled only once at session start: system directories that do not yet exist
    at session start (other users' memory on a fresh install, first-uploaded credentials) are created up front, so the deny is effective from the start.
    """
    system_dirs = DataRootLayout(policy.data_root).system_dirs
    assert not any(system_dir.exists() for system_dir in system_dirs)

    deny_read = policy.build_sandbox_settings(_cwd(policy))["filesystem"]["denyRead"]

    for system_dir in system_dirs:
        assert system_dir.is_dir(), f"{system_dir} 应在会话启动时建出"
        assert str(system_dir) in deny_read


def test_filter_allowed_tools_strips_bash_family_when_sandbox_disabled(tmp_path: Path) -> None:
    """With the sandbox off, Bash/BashOutput/KillBash are stripped (falling back to the can_use_tool allowlist); with it on they are kept."""
    base = ["Skill", "Bash", "BashOutput", "KillBash", "Read"]
    enabled = _make_policy(tmp_path, sandbox_enabled=True)
    assert enabled.filter_allowed_tools(base) == base
    disabled = _make_policy(tmp_path, sandbox_enabled=False)
    assert disabled.filter_allowed_tools(base) == ["Skill", "Read"]


def test_env_scrub_collects_pattern_matched_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Besides the fixed list, the unset list must also dynamically match patterns such as *_API_KEY / *_AUTH_TOKEN."""
    monkeypatch.setenv("GEMINI_CLI_IDE_AUTH_TOKEN", "abc")
    monkeypatch.setenv("RANDOM_VENDOR_API_KEY", "def")
    monkeypatch.setenv("PATH", "/usr/bin")

    AgentAccessPolicy._collect_env_keys_to_scrub.cache_clear()
    AgentAccessPolicy._env_scrub_wrap_prefix.cache_clear()
    try:
        keys = AgentAccessPolicy._collect_env_keys_to_scrub()
        assert "GEMINI_CLI_IDE_AUTH_TOKEN" in keys
        assert "RANDOM_VENDOR_API_KEY" in keys
        assert "PATH" not in keys
        assert "ANTHROPIC_API_KEY" in keys
        assert "ARK_API_KEY" in keys
    finally:
        AgentAccessPolicy._collect_env_keys_to_scrub.cache_clear()
        AgentAccessPolicy._env_scrub_wrap_prefix.cache_clear()


def test_wrap_bash_command_unsets_provider_keys(tmp_path: Path) -> None:
    """POSIX (sandbox enabled): the command is wrapped as ``env -u ANTHROPIC_* sh -c '<orig>'``."""
    from lib.config.env_keys import ANTHROPIC_ENV_KEYS

    policy = _make_policy(tmp_path)
    wrapped = policy.wrap_bash_command_for_env_scrub("env | grep ANTHROPIC")

    assert wrapped is not None
    for key in ANTHROPIC_ENV_KEYS:
        assert f"-u {key}" in wrapped
    assert "sh -c " in wrapped
    assert "'env | grep ANTHROPIC'" in wrapped


def test_wrap_bash_command_preserves_short_lived_arcreel_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Skill scripts can read a dedicated short-lived JWT from the Bash subprocess; other secret-like env is still stripped."""
    monkeypatch.setenv("ARCREEL_API_TOKEN", "session-jwt")
    monkeypatch.setenv("RANDOM_VENDOR_AUTH_TOKEN", "provider-secret")
    AgentAccessPolicy._collect_env_keys_to_scrub.cache_clear()
    AgentAccessPolicy._env_scrub_wrap_prefix.cache_clear()
    try:
        wrapped = _make_policy(tmp_path).wrap_bash_command_for_env_scrub("python skill.py validate x.json")
        assert wrapped is not None
        assert "-u ARCREEL_API_TOKEN" not in wrapped
        assert "-u RANDOM_VENDOR_AUTH_TOKEN" in wrapped
    finally:
        AgentAccessPolicy._collect_env_keys_to_scrub.cache_clear()
        AgentAccessPolicy._env_scrub_wrap_prefix.cache_clear()


def test_wrap_bash_command_skips_when_sandbox_disabled(tmp_path: Path) -> None:
    """Windows fallback: ``env -u``/``sh -c`` are POSIX mechanisms that native Windows cannot execute;
    also, the wrapped command starts with ``env -u``, so the allowlist would never match. Returning None means
    no wrapping, and the original command falls back to can_use_tool for allowlist matching.
    """
    policy = _make_policy(tmp_path, sandbox_enabled=False)
    assert policy.wrap_bash_command_for_env_scrub("python .claude/skills/x/scripts/run.py") is None


def test_wrap_bash_command_handles_single_quotes(tmp_path: Path) -> None:
    """A command containing single quotes must not break shell quote closing."""
    policy = _make_policy(tmp_path)
    wrapped = policy.wrap_bash_command_for_env_scrub("echo 'hello world'")
    assert wrapped is not None
    assert wrapped.endswith("'\"'\"'hello world'\"'\"''")


def test_wrap_bash_command_passthrough_when_no_command(tmp_path: Path) -> None:
    """An empty command is not wrapped."""
    policy = _make_policy(tmp_path)
    assert policy.wrap_bash_command_for_env_scrub(None) is None
    assert policy.wrap_bash_command_for_env_scrub("   ") is None


def test_protected_write_rules_project_new_rule_in_both_layers(
    policy: AgentAccessPolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adding a new class of protected path only needs one row in PROTECTED_WRITE_RULES: the hook deny and sandbox denyWrite
    are both projected from the same table and take effect together. Declared separately, missing either one leaves a single-layer bypass.
    """
    from server.agent_runtime.agent_access_policy import ProtectedWriteRule

    def _matches_meta_lock(target: Path, bases: list[Path]) -> bool:
        return any(str(target) == str(base / "meta.lock") for base in bases)

    synthetic = ProtectedWriteRule(
        name="meta_lock",
        matches=_matches_meta_lock,
        deny_message="访问被拒绝：meta.lock 不可直改（合成规则）",
        sandbox_subpaths=("meta.lock",),
    )
    monkeypatch.setattr(
        AgentAccessPolicy, "PROTECTED_WRITE_RULES", (*AgentAccessPolicy.PROTECTED_WRITE_RULES, synthetic)
    )

    cwd = _cwd(policy)
    allowed, reason = policy.check_path_access(str(cwd / "meta.lock"), "Write", cwd, user_id=_USER_ID)
    assert not allowed
    assert reason == synthetic.deny_message
    deny_write = policy.build_sandbox_settings(cwd)["filesystem"]["denyWrite"]
    assert str(cwd / "meta.lock") in deny_write
    assert str(cwd / "project.json") in deny_write
    assert str(cwd / "scripts") in deny_write
    assert str(cwd / "drafts") in deny_write


@pytest.mark.parametrize("tool", ["Read", "Glob", "Grep", "Write", "Edit"])
def test_user_memory_dir_allowed_for_all_path_tools(policy: AgentAccessPolicy, tool: str) -> None:
    """The user memory directory is outside cwd and under the data root: all five tools must explicitly allow it,
    otherwise reads are denied by cross-project isolation and writes by the outside-cwd rule.
    """
    cwd = _cwd(policy)
    target = DataRootLayout(policy.data_root).user_memory_dir(_USER_ID) / "MEMORY.md"
    allowed, reason = policy.check_path_access(str(target), tool, cwd, user_id=_USER_ID)
    assert allowed, f"{tool} 访问用户记忆应放行：{reason}"


@pytest.mark.parametrize("tool", ["Read", "Glob", "Grep", "Write", "Edit"])
def test_user_memory_subdirectory_allowed(policy: AgentAccessPolicy, tool: str) -> None:
    """The allowance is per subtree, not per file: note files besides the memory index are also readable and writable."""
    cwd = _cwd(policy)
    target = DataRootLayout(policy.data_root).user_memory_dir(_USER_ID) / "notes" / "style.md"
    allowed, _ = policy.check_path_access(str(target), tool, cwd, user_id=_USER_ID)
    assert allowed


@pytest.mark.parametrize("tool", ["Read", "Glob", "Grep", "Write", "Edit"])
def test_other_users_memory_dir_denied(policy: AgentAccessPolicy, tool: str) -> None:
    """The allowance only covers the current user_id's subtree; other users' memory directories are still denied."""
    cwd = _cwd(policy)
    target = DataRootLayout(policy.data_root).user_memory_dir("someone-else") / "MEMORY.md"
    allowed, reason = policy.check_path_access(str(target), tool, cwd, user_id=_USER_ID)
    assert not allowed, f"{tool} 访问他人记忆应被拒"
    assert reason


@pytest.mark.parametrize("tool", ["Read", "Write"])
def test_users_namespace_root_outside_memory_denied(policy: AgentAccessPolicy, tool: str) -> None:
    """What is allowed is ``<user_id>/memory/``; other subtrees in the same user directory are not."""
    cwd = _cwd(policy)
    target = DataRootLayout(policy.data_root).users_dir / _USER_ID / "secrets" / "x.md"
    allowed, _ = policy.check_path_access(str(target), tool, cwd, user_id=_USER_ID)
    assert not allowed


@pytest.mark.parametrize("tool", ["Read", "Write"])
def test_data_root_other_paths_still_denied_with_memory_allowance(policy: AgentAccessPolicy, tool: str) -> None:
    """The memory allowance does not spill over to other paths under the data root: other project directories are still denied."""
    cwd = _cwd(policy)
    allowed, _ = policy.check_path_access(str(_projects_dir(policy) / "other" / "x.json"), tool, cwd, user_id=_USER_ID)
    assert not allowed


@pytest.mark.parametrize("tool", ["Read", "Glob", "Grep", "Write", "Edit"])
def test_project_memory_dir_allowed(policy: AgentAccessPolicy, tool: str) -> None:
    """Project memory is ``<cwd>/.arcreel/memory/``, allowed by the cwd fence; all five tools can read and write it."""
    cwd = _cwd(policy)
    target = project_memory_dir(cwd) / "MEMORY.md"
    allowed, reason = policy.check_path_access(str(target), tool, cwd, user_id=_USER_ID)
    assert allowed, f"{tool} 访问项目记忆应放行：{reason}"


def test_memory_dirs_still_reject_code_extensions(policy: AgentAccessPolicy) -> None:
    """Memory holds notes: relaxing the extension rule would hand executable scripts to Bash inside the sandbox."""
    cwd = _cwd(policy)
    for target in (
        project_memory_dir(cwd) / "hack.sh",
        DataRootLayout(policy.data_root).user_memory_dir(_USER_ID) / "hack.sh",
    ):
        allowed, reason = policy.check_path_access(str(target), "Write", cwd, user_id=_USER_ID)
        assert not allowed, f"{target} 应被代码扩展名规则拒"
        assert "code files" in reason


@pytest.mark.parametrize("bad_user_id", ["", "..", "../other", "a/b", "\x00"])
def test_invalid_user_id_denies_memory_instead_of_widening(policy: AgentAccessPolicy, bad_user_id: str) -> None:
    """Fail closed when user_id is not a single path segment: no memory path is allowed, and nothing escapes the data root."""
    cwd = _cwd(policy)
    escaped = DataRootLayout(policy.data_root).user_memory_dir("victim") / "MEMORY.md"
    allowed, _ = policy.check_path_access(str(escaped), "Write", cwd, user_id=bad_user_id)
    assert not allowed


@pytest.mark.parametrize(
    "in_docker",
    [pytest.param(False, id="macos-seatbelt-or-linux-bwrap"), pytest.param(True, id="docker-linux-bwrap")],
)
def test_build_sandbox_settings_gives_bash_no_access_to_user_memory(tmp_path: Path, in_docker: bool) -> None:
    """The kernel sandbox layer opens no hole for the user memory directory; Bash reads and writes are both denied, and both platforms compile the same result.

    bwrap compiles ``allowWrite`` into a writable bind mount, which would override the ``denyRead`` on ``users/``; Seatbelt
    denies reads but allows writes. The built-in Read/Write/Edit/Glob/Grep do not go through the kernel sandbox; the hook layer allows the memory directory for them.
    """
    policy = _make_policy(tmp_path, in_docker=in_docker)
    cwd = _cwd(policy)
    layout = DataRootLayout(policy.data_root)
    filesystem = policy.build_sandbox_settings(cwd)["filesystem"]

    assert "allowWrite" not in filesystem
    assert str(layout.users_dir) in filesystem["denyRead"]
    memory_file = layout.user_memory_dir(_USER_ID) / "MEMORY.md"
    for tool in ("Read", "Write", "Edit", "Glob", "Grep"):
        allowed, reason = policy.check_path_access(str(memory_file), tool, cwd, user_id=_USER_ID)
        assert allowed, f"{tool} 访问用户记忆应放行：{reason}"


@pytest.mark.parametrize("tool", ["Read", "Glob", "Grep"])
@pytest.mark.parametrize(
    "relative",
    ["PROJECTS/vertex_keys/key.json", "Projects/users/bob/memory/a.md", "PROJECTS/projects/other/project.json"],
)
def test_read_of_data_root_case_variant_denied(policy: AgentAccessPolicy, tool: str, relative: str) -> None:
    """On case-insensitive volumes ``<repo root>/PROJECTS`` is the data root: case variants are not allowed for being "reference material inside the repo root"."""
    target = policy.project_root / relative
    allowed, reason = policy.check_path_access(str(target), tool, _cwd(policy), user_id=_USER_ID)
    assert not allowed
    assert reason


@pytest.mark.parametrize("tool", ["Glob", "Grep"])
def test_search_rooted_above_data_root_denied(policy: AgentAccessPolicy, tool: str) -> None:
    """When the data root lives inside the repo root, searching from the repo root would recurse into the data root and must be denied; other reference directories in the repo remain searchable."""
    for search_root in (policy.project_root, policy.project_root / "."):
        allowed, reason = policy.check_path_access(str(search_root), tool, _cwd(policy), user_id=_USER_ID)
        assert not allowed
        assert reason
    allowed, _ = policy.check_path_access(str(policy.project_root / "lib"), tool, _cwd(policy), user_id=_USER_ID)
    assert allowed
