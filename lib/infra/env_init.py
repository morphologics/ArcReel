"""
Environment initialization module

Loads the .env file.

The source of truth for provider keys is the DB. If leftover provider keys in .env were written to os.environ, Bash
sandbox subprocesses forked from the parent would inherit them, violating a security red line --
`server.app.assert_no_provider_secrets_in_environ()` fails fast during lifespan startup.

环境初始化模块

加载 .env 文件。

provider 密钥的真相源是 DB。如果 .env 残留 provider key 写入 os.environ，
父进程 fork 出的 Bash 沙箱子进程会继承到，违反安全红线 — 由
`server.app.assert_no_provider_secrets_in_environ()` 在 lifespan 启动期 fail-fast。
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
    """Result of the last .env read, for logging warnings after startup (the read happens at import time, before logging is configured).

    最近一次读取 .env 的结果，供启动后补记告警（读取发生在 import 期，日志尚未配置）。"""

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

    把 ``env_path`` 中的变量载入进程环境，返回与进程环境取值不一致的键名。

    覆盖规则：
    - 进程环境里不存在的键，取 .env 中的值（含空值）；
    - 进程环境里为空串的键视为未设置，.env 中的非空值生效。Docker Compose 的 ``env_file``
      会把模板里的 ``AUTH_PASSWORD=`` 注入为空串，不这样处理时 .env 里后来写入的值永远进不来；
    - 进程环境里显式设置的非空值优先，不被 .env 覆盖。与文件值不同的键名记入返回值。

    文件读不了（沙箱拒读、不存在）或 PYTHON_DOTENV_DISABLED 开启时，返回空元组。
    """
    global _last_load
    if DotEnv is None:
        return ()
    if os.environ.get("PYTHON_DOTENV_DISABLED", "").casefold() in {"1", "true", "t", "yes", "y"}:
        return ()
    try:
        # Interpolation keeps load_dotenv's process-environment precedence, so references in the file don't change explicit config.
        # 插值沿用 load_dotenv 的进程环境优先级，避免文件中的引用改变显式配置。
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
    """Clear the record of the last .env read. / 清掉最近一次读取 .env 的记录。"""
    global _last_load
    _last_load = _EnvFileLoad(path=None, diverged_keys=())


def warn_if_env_diverges_from_file() -> None:
    """Log one warning when the process environment and .env values differ; only key names are listed, never values.

    进程环境与 .env 取值不一致时记一条警告；只列键名，不输出取值。"""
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

    初始化项目环境：定位项目根 + load .env。

    在 Agent Bash 沙箱子进程里，``.env`` 会被沙箱拒读（macOS sandbox-exec /
    Linux bwrap deny list），``env_path.exists()`` 会抛 PermissionError。
    沙箱子进程不需要 .env —— provider/Anthropic env 已由 SessionManager
    通过 ``options.env`` 显式注入。这里吞掉 OSError 让 ``import lib`` 链
    不被沙箱拦截。
    """
    lib_dir = Path(__file__).parent.parent
    project_root = lib_dir.parent

    if find_dotenv is None:
        return project_root

    env_path = project_root / ".env"
    # In the sandbox, stat and open are two separate syscalls: exists() may pass while
    # the read is still blocked by denyRead. The whole block falls back on OSError;
    # any file access failure counts as ".env unavailable" and import continues degraded.
    # 沙箱里 stat 与 open 是两次独立 syscall：exists() 可能放行而
    # 读取仍被 denyRead 拦截。整段统一用 OSError 兜底，
    # 任何文件访问失败都视为 ".env 不可用"，降级继续 import。
    try:
        if not env_path.exists():
            # When the project root has no .env, keep python-dotenv's default upward search / 项目根没有 .env 时沿用 python-dotenv 默认的向上回溯查找
            found = find_dotenv()
            env_path = Path(found) if found else None
        if env_path is not None:
            load_env_file(env_path)
    except OSError:
        pass

    return project_root


PROJECT_ROOT = init_environment()
