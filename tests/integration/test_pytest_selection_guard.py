"""When a targeted test selection contains a nonexistent path, the root conftest reports a usage error before
collection.

Without -n, pytest has its own "file or directory not found"; under xdist the controller only aggregates
worker results, so the missing path is dropped together with the real files in the same batch, leaving only
"no tests ran" and exit code 5. Both modes must terminate with exit code 4 and a clear error line, and real
files must not be silently run either. Under ``--pyargs`` positional args are judged as module names:
existing modules are collected as usual, while missing modules, namespace packages when
``consider_namespace_packages`` is off, and selections empty before ``::`` (such as ``::test_x``) also error
before collection.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EXISTING = "tests/integration/test_imports.py"
_MISSING = "tests/integration/does_not_exist_test.py"
_EXISTING_MODULE = "tests.integration.test_imports"
_MISSING_MODULE = "tests.integration.does_not_exist_test"
_NODE_ONLY = "::test_does_not_exist"
_NAMESPACE_PKG = "arcreel_guard_ns_pkg"
_USAGE_ERROR_EXIT = 4


def _run_pytest(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        env=None if env is None else {**os.environ, **env},
    )


@pytest.mark.parametrize("dist_args", [(), ("-n", "2", "--dist", "loadfile")], ids=["plain", "xdist"])
def test_missing_selection_path_fails_before_collection(dist_args: tuple[str, ...]):
    completed = _run_pytest(*dist_args, _EXISTING, _MISSING)

    assert completed.returncode == _USAGE_ERROR_EXIT, completed.stdout + completed.stderr
    assert _MISSING in completed.stderr
    assert "passed" not in completed.stdout


def test_pyargs_existing_module_is_collected():
    completed = _run_pytest("--pyargs", _EXISTING_MODULE, "--collect-only")

    assert completed.returncode == 0, completed.stdout + completed.stderr


@pytest.mark.parametrize("dist_args", [(), ("-n", "2", "--dist", "loadfile")], ids=["plain", "xdist"])
def test_node_only_selector_fails_before_collection(dist_args: tuple[str, ...]):
    completed = _run_pytest(*dist_args, _EXISTING, _NODE_ONLY)

    assert completed.returncode == _USAGE_ERROR_EXIT, completed.stdout + completed.stderr
    assert _NODE_ONLY in completed.stderr
    assert "passed" not in completed.stdout


@pytest.mark.parametrize("dist_args", [(), ("-n", "2", "--dist", "loadfile")], ids=["plain", "xdist"])
def test_pyargs_missing_module_fails_before_collection(dist_args: tuple[str, ...]):
    completed = _run_pytest(*dist_args, "--pyargs", _EXISTING_MODULE, _MISSING_MODULE)

    assert completed.returncode == _USAGE_ERROR_EXIT, completed.stdout + completed.stderr
    assert _MISSING_MODULE in completed.stderr
    assert "passed" not in completed.stdout


@pytest.mark.parametrize("dist_args", [(), ("-n", "2", "--dist", "loadfile")], ids=["plain", "xdist"])
def test_pyargs_unusable_namespace_package_fails_before_collection(dist_args: tuple[str, ...], tmp_path: Path):
    (tmp_path / _NAMESPACE_PKG).mkdir()
    (tmp_path / _NAMESPACE_PKG / "mod.py").write_text("", encoding="utf-8")

    completed = _run_pytest(
        *dist_args,
        "--pyargs",
        _EXISTING_MODULE,
        _NAMESPACE_PKG,
        env={"PYTHONPATH": str(tmp_path)},
    )

    assert completed.returncode == _USAGE_ERROR_EXIT, completed.stdout + completed.stderr
    assert _NAMESPACE_PKG in completed.stderr
    assert "passed" not in completed.stdout
