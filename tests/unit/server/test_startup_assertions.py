"""Startup assertion tests: the parent process env must not contain provider keys."""

from __future__ import annotations

import platform
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib.config.env_keys import PROVIDER_SECRET_KEYS
from server.app import (
    _log_profile_sync_outcome,
    assert_no_provider_secrets_in_environ,
    check_sandbox_available,
    detect_docker_environment,
)


def _bwrap_probe_stub(returncode: int = 0, stderr: bytes = b""):
    """Build a subprocess.run stand-in to stub bwrap trial-run results."""

    def _stub(cmd, *args, **kwargs):
        assert cmd[0] == "bwrap"
        # The probe must use unshare-user + unshare-net + unshare-pid to catch three typical failures at startup:
        # userns creation denied / loopback config denied (missing NET_ADMIN) / pid namespace denied.
        # Without any one assertion, this test would miss it if the probe command accidentally regressed to a weaker form.
        assert "--unshare-user" in cmd
        assert "--unshare-net" in cmd
        assert "--unshare-pid" in cmd
        # Lock the key kwargs of the probe call, which decide "startup does not hang + failures yield stderr for diagnosis":
        # without timeout a hung bwrap would block startup forever; without capture_output there is no
        # real bwrap stderr for ops to diagnose; check=False lets returncode!=0 also go through
        # our own SANDBOX_BWRAP_BROKEN wrapping instead of raising CalledProcessError, which would leave
        # _diagnose_bwrap_failure no chance to run.
        assert kwargs["timeout"] == 5
        assert kwargs["capture_output"] is True
        assert kwargs["check"] is False
        return SimpleNamespace(returncode=returncode, stderr=stderr, stdout=b"")

    return _stub


# Reuse the same source of truth that the production code (assert_no_provider_secrets_in_environ) is based on,
# avoiding drift between the test and the runtime key list. sorted() keeps parametrize test IDs stable.
_SECRET_KEYS_SORTED = sorted(PROVIDER_SECRET_KEYS)


def _clear_secret_envs(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in PROVIDER_SECRET_KEYS:
        monkeypatch.delenv(k, raising=False)


def test_clean_environ_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_secret_envs(monkeypatch)
    assert_no_provider_secrets_in_environ()  # no raise


@pytest.mark.parametrize("leaked_key", _SECRET_KEYS_SORTED)
def test_any_single_secret_triggers_raise(monkeypatch: pytest.MonkeyPatch, leaked_key: str) -> None:
    _clear_secret_envs(monkeypatch)
    monkeypatch.setenv(leaked_key, "leaked-value")
    with pytest.raises(RuntimeError, match="SECURITY"):
        assert_no_provider_secrets_in_environ()


def test_empty_string_value_not_treated_as_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty string is not a leak (after os.environ.pop the SDK subprocess skips empty values)."""
    _clear_secret_envs(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    assert_no_provider_secrets_in_environ()


def test_claude_code_oauth_token_does_not_trigger_startup_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Claude login state is cleared in the session environment but is not a startup provider key."""
    _clear_secret_envs(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "user-login-token")
    assert_no_provider_secrets_in_environ()


def test_sandbox_available_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None)
    assert check_sandbox_available() is True


def test_sandbox_missing_macos_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr("shutil.which", lambda _name: None)
    with pytest.raises(RuntimeError, match="SANDBOX_UNAVAILABLE"):
        check_sandbox_available()


def _linux_which_stub(present: set[str]):
    """Build a shutil.which stand-in: only binaries in the present set count as installed."""

    def _stub(name: str):
        return f"/usr/bin/{name}" if name in present else None

    return _stub


def test_sandbox_available_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr("shutil.which", _linux_which_stub({"bwrap", "socat"}))
    monkeypatch.setattr("server.app.subprocess.run", _bwrap_probe_stub(returncode=0))
    assert check_sandbox_available() is True


def test_sandbox_missing_linux_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr("shutil.which", _linux_which_stub(set()))
    with pytest.raises(RuntimeError, match="bwrap, socat"):
        check_sandbox_available()


def test_sandbox_missing_socat_only_linux_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Linux sandbox also needs socat installed for the network proxy.

    https://code.claude.com/docs/en/sandboxing#set-up-linux-and-wsl2


    https://code.claude.com/docs/en/sandboxing#set-up-linux-and-wsl2
    """
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr("shutil.which", _linux_which_stub({"bwrap"}))
    with pytest.raises(RuntimeError, match="missing in PATH: socat"):
        check_sandbox_available()


def _patch_sysctls(
    monkeypatch: pytest.MonkeyPatch,
    *,
    apparmor_userns: str | None = None,
    userns_clone: str | None = None,
    max_user_ns: str | None = None,
) -> None:
    """Stub the three host sysctl reads to simulate different failure topologies.

    None means the sysctl does not exist on the test system (read_text raises OSError),
    consistent with mac / old kernel behavior.
    """

    def _stub(self: Path, *args, **kwargs):
        mapping = {
            "/proc/sys/kernel/apparmor_restrict_unprivileged_userns": apparmor_userns,
            "/proc/sys/kernel/unprivileged_userns_clone": userns_clone,
            "/proc/sys/user/max_user_namespaces": max_user_ns,
        }
        val = mapping.get(str(self))
        if val is None:
            raise OSError("simulated missing sysctl")
        return val

    monkeypatch.setattr("server.app.Path.read_text", _stub)


def test_sandbox_bwrap_probe_apparmor_userns_diagnoses_ubuntu_2404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ubuntu 24.04 defaults to kernel.apparmor_restrict_unprivileged_userns=1 ->
    the exception message must pass through "disable the sysctl on the host" as the root-cause path, because this is the real root cause
    that PR #534 hit in production on Oracle Cloud Ubuntu 24.04, which docker compose cannot change.
    """
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr("shutil.which", _linux_which_stub({"bwrap", "socat"}))
    monkeypatch.setattr(
        "server.app.subprocess.run",
        _bwrap_probe_stub(
            returncode=1,
            stderr=b"bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted",
        ),
    )
    _patch_sysctls(monkeypatch, apparmor_userns="1", userns_clone="1", max_user_ns="95499")
    with pytest.raises(RuntimeError, match="SANDBOX_BWRAP_BROKEN") as exc_info:
        check_sandbox_available()
    msg = str(exc_info.value)
    assert "Ubuntu 24.04" in msg
    assert "apparmor_restrict_unprivileged_userns=0" in msg
    assert "60-arcreel-bwrap.conf" in msg


def test_sandbox_bwrap_probe_userns_clone_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Old kernel / hardened system: kernel.unprivileged_userns_clone=0 -> give the old sysctl fix path."""
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr("shutil.which", _linux_which_stub({"bwrap", "socat"}))
    monkeypatch.setattr(
        "server.app.subprocess.run",
        _bwrap_probe_stub(
            returncode=1,
            stderr=b"bwrap: Creating new namespace failed",
        ),
    )
    _patch_sysctls(monkeypatch, userns_clone="0")
    with pytest.raises(RuntimeError, match="SANDBOX_BWRAP_BROKEN") as exc_info:
        check_sandbox_available()
    msg = str(exc_info.value)
    assert "unprivileged_userns_clone=1" in msg


def test_sandbox_bwrap_probe_fallback_container_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    """All sysctls are fine but bwrap still cannot run -> fall back to docker compose fix suggestions
    (seccomp/apparmor unconfined + NET_ADMIN).
    """
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr("shutil.which", _linux_which_stub({"bwrap", "socat"}))
    monkeypatch.setattr(
        "server.app.subprocess.run",
        _bwrap_probe_stub(returncode=1, stderr=b"bwrap: some other error"),
    )
    _patch_sysctls(monkeypatch, apparmor_userns="0", userns_clone="1", max_user_ns="15000")
    with pytest.raises(RuntimeError, match="SANDBOX_BWRAP_BROKEN") as exc_info:
        check_sandbox_available()
    msg = str(exc_info.value)
    assert "seccomp:unconfined" in msg
    assert "NET_ADMIN" in msg
    assert "Ubuntu 24.04" not in msg


@pytest.mark.parametrize(
    "exc",
    [
        subprocess.TimeoutExpired(cmd=["bwrap"], timeout=5),
        OSError("simulated bwrap exec failure"),
    ],
    ids=["timeout", "oserror"],
)
def test_sandbox_bwrap_probe_exec_failure_linux_raises(
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
) -> None:
    """Execution-type exceptions raised by subprocess.run (OSError / TimeoutExpired) must both be wrapped as
    SANDBOX_BWRAP_BROKEN. Production uses ``except (OSError, subprocess.TimeoutExpired)``,
    so both must be exercised: covering only the timeout half, CI would stay green if OSError were removed from the tuple later.
    """
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr("shutil.which", _linux_which_stub({"bwrap", "socat"}))

    def _raises(*args, **kwargs):
        raise exc

    monkeypatch.setattr("server.app.subprocess.run", _raises)
    with pytest.raises(RuntimeError, match="SANDBOX_BWRAP_BROKEN"):
        check_sandbox_available()


def test_sandbox_windows_warns_not_raises(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """On Windows the SDK does not support the sandbox: return False + warning, do not raise."""
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    with caplog.at_level("WARNING", logger="server.app"):
        result = check_sandbox_available()
    assert result is False
    assert any("SANDBOX_UNSUPPORTED" in record.message for record in caplog.records)


def test_detect_docker_via_dockerenv(tmp_path) -> None:
    fake_dockerenv = tmp_path / ".dockerenv"
    fake_dockerenv.touch()
    assert detect_docker_environment(dockerenv_path=fake_dockerenv, cgroup_path=tmp_path / "nonexistent") is True


def test_detect_docker_via_cgroup(tmp_path) -> None:
    fake_cgroup = tmp_path / "cgroup"
    fake_cgroup.write_text("12:cpu:/docker/abc123\n")
    assert detect_docker_environment(dockerenv_path=tmp_path / "nope", cgroup_path=fake_cgroup) is True


def test_detect_no_docker(tmp_path) -> None:
    assert detect_docker_environment(dockerenv_path=tmp_path / "nope", cgroup_path=tmp_path / "also_nope") is False


# bool is an int subclass, so ``isinstance(True, int) and True > 0`` is true; this trio of tests
# prevents the startup log check from regressing to the naive isinstance form and misreporting an abort signal as "sync completed".
def test_log_profile_sync_outcome_aborted_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stats = {
        "created": 0,
        "repaired": 0,
        "skipped": 0,
        "errors": 0,
        "failed_projects": 0,
        "aborted": True,
    }
    with caplog.at_level("WARNING", logger="server.app"):
        _log_profile_sync_outcome(stats)
    assert any("materialization aborted" in r.message for r in caplog.records)
    assert not any("materialization complete" in r.message for r in caplog.records)


def test_log_profile_sync_outcome_success_counts_logs_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stats = {
        "created": 3,
        "repaired": 0,
        "skipped": 0,
        "errors": 0,
        "failed_projects": 0,
        "aborted": False,
    }
    with caplog.at_level("INFO", logger="server.app"):
        _log_profile_sync_outcome(stats)
    assert any("materialization complete" in r.message for r in caplog.records)


def test_log_profile_sync_outcome_all_zero_is_silent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No abort and all counts 0 -> no log (to avoid printing a line on every empty startup)."""
    stats = {
        "created": 0,
        "repaired": 0,
        "skipped": 0,
        "errors": 0,
        "failed_projects": 0,
        "aborted": False,
    }
    with caplog.at_level("INFO", logger="server.app"):
        _log_profile_sync_outcome(stats)
    assert caplog.records == []
