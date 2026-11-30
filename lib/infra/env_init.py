"""
Environment initialization module

Loads the .env file.

The source of truth for provider keys is the DB. If leftover provider keys in .env were written to os.environ, Bash
sandbox subprocesses forked from the parent would inherit them, violating a security red line --
`server.app.assert_no_provider_secrets_in_environ()` fails fast during lifespan startup.
"""

import logging
import os
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import find_dotenv
    from dotenv.main import DotEnv
# python-dotenv is a runtime dependency; when missing, .env is not loaded
except ImportError:  # pragma: no cover - python-dotenv 是运行依赖，缺失时不加载 .env
    DotEnv = None
    find_dotenv = None

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _EnvFileLoad:
    """Result of the last .env read, for logging warnings after startup (the read happens at import time, before logging is configured)."""

    path: Path | None
    diverged_keys: tuple[str, ...]


_last_load = _EnvFileLoad(path=None, diverged_keys=())


def load_env_file(env_path: Path) -> tuple[str, ...]:
    """Load the variables in ``env_path`` into the process environment; return the key names whose values differ from the process environment.

    Override rules:
    - keys absent from the process environment take the .env value (including empty values);
    - keys that are empty strings in the process environment count as unset, and a non-empty .env value takes effect.
      Docker Compose ``env_file`` injects the template's ``AUTH_PASSWORD=`` as an empty string; without this, values
      later written to .env would never get in;
    - non-empty values explicitly set in the process environment win and are not overridden by .env. Key names whose
      value differs from the file go into the return value.

    Returns an empty tuple when the file can't be read (sandbox read denial, missing) or PYTHON_DOTENV_DISABLED is on.
    """
    global _last_load
    if DotEnv is None:
        return ()
    if os.environ.get("PYTHON_DOTENV_DISABLED", "").casefold() in {"1", "true", "t", "yes", "y"}:
        return ()
    try:
        # Interpolation keeps load_dotenv's process-environment precedence, so references in the file don't change explicit config.
        file_values = DotEnv(env_path, encoding="utf-8", override=False).dict()
    except OSError:
        return ()
    diverged: list[str] = []
    for key, value in file_values.items():
        if value is None:
            continue
        current = os.environ.get(key)
        if current is None or (current == "" and value):
            os.environ[key] = value
        elif current and current != value:
            diverged.append(key)
    _last_load = _EnvFileLoad(path=Path(env_path), diverged_keys=tuple(diverged))
    return _last_load.diverged_keys


def reset_env_file_load_for_tests() -> None:
    """Clear the record of the last .env read."""
    global _last_load
    _last_load = _EnvFileLoad(path=None, diverged_keys=())


def warn_if_env_diverges_from_file() -> None:
    """Log one warning when the process environment and .env values differ; only key names are listed, never values."""
    if not _last_load.diverged_keys:
        return
    logger.warning(
        "Process environment variables differ from the values in %s; the process environment wins: %s. "
        "For Docker deployments, after editing .env run docker compose up -d in the Compose directory to "
        "recreate the containers; docker compose restart does not reload .env",
        _last_load.path,
        ", ".join(_last_load.diverged_keys),
    )


def init_environment():
    """Initialize the project environment: locate the project root + load .env.

    In an Agent Bash sandbox subprocess, ``.env`` is read-denied by the sandbox (macOS sandbox-exec / Linux bwrap deny
    list), and ``env_path.exists()`` raises PermissionError. Sandbox subprocesses don't need .env -- provider/Anthropic
    env is injected explicitly by SessionManager via ``options.env``. OSError is swallowed here so the ``import lib``
    chain is not blocked by the sandbox.
    """
    lib_dir = Path(__file__).parent.parent
    project_root = lib_dir.parent

    if find_dotenv is None:
        return project_root

    env_path = project_root / ".env"
    # In the sandbox, stat and open are two separate syscalls: exists() may pass while
    # the read is still blocked by denyRead. The whole block falls back on OSError;
    # any file access failure counts as ".env unavailable" and import continues degraded.
    try:
        if not env_path.exists():
            found = find_dotenv()
            env_path = Path(found) if found else None
        if env_path is not None:
            load_env_file(env_path)
    except OSError:
        pass

    return project_root


PROJECT_ROOT = init_environment()
