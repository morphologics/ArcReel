"""Unified logging config."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

import httpx

from lib.infra.data_root_layout import PROJECT_FILENAME, DataRootLayout, is_project_dir
from lib.infra.env_init import PROJECT_ROOT

_HANDLER_ATTR = "_arcreel_logging"
_FILE_HANDLER_ATTR = "_arcreel_file_logging"
_DISABLED_TRUTHY = frozenset({"1", "true", "yes"})


class _StripUrlQueryFilter(logging.Filter):
    """httpx 在 INFO 级别记录每个请求的完整 URL。预签名 URL 的 query 在有效期内等同下载凭证，记录前去掉 query。"""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and any(isinstance(arg, httpx.URL) and arg.query for arg in args):
            record.args = tuple(
                arg.copy_with(query=None) if isinstance(arg, httpx.URL) and arg.query else arg for arg in args
            )
        return True


def _install_httpx_url_redaction() -> None:
    httpx_logger = logging.getLogger("httpx")
    if not any(isinstance(f, _StripUrlQueryFilter) for f in httpx_logger.filters):
        httpx_logger.addFilter(_StripUrlQueryFilter())


def _file_logging_disabled() -> bool:
    return os.environ.get("ARCREEL_LOG_FILE_DISABLED", "").strip().lower() in _DISABLED_TRUTHY


def resolve_log_dir() -> Path:
    """文件日志目录：``<数据根>/logs``（``DataRootLayout.log_dir``）。"""
    return DataRootLayout.current().log_dir


LEGACY_LOG_DIR = PROJECT_ROOT / "logs"
"""代码目录下的旧日志位置；Docker 旧卷 ``./logs:/app/logs`` 的挂载点同在此处。"""


def warn_if_log_dir_env_set() -> None:
    """Log location does not read ``ARCREEL_LOG_DIR``; if it is still set, say once where logs actually go."""
    raw = os.environ.get("ARCREEL_LOG_DIR", "").strip()
    if not raw:
        return
    destination = (
        "file logging is disabled by ARCREEL_LOG_FILE_DISABLED"
        if _file_logging_disabled()
        else f"file logs are written to {resolve_log_dir()}"
    )
    logging.getLogger(__name__).warning(
        "ARCREEL_LOG_DIR=%s no longer takes effect; %s. Existing files under %s are not moved.",
        raw,
        destination,
        raw,
    )


def migrate_legacy_log_dir(*, legacy_dir: Path = LEGACY_LOG_DIR) -> None:
    """Move logs from the old location item by item into the log dir under the data root; must be called before the file log handler is attached.

    - old and new location are the same, contain each other, or the old one doesn't exist -> do nothing
    - old location not writable (read-only code dir) -> warn, keep as is, no half migration that copies without
      deleting the source
    - item by item ``shutil.move``: rename on the same device, copy then delete source across devices (old Docker volume)
    - new location already has a same-named entry -> that entry stays at the old location with a warning, no overwrite;
      a rerun just skips it again
    - a single entry fails to migrate -> that entry stays at the old location with an ERROR, other entries migrate as usual
    - after the old location is emptied, try to delete it; if it can't be deleted (mount point EBUSY), leave the empty dir
    - new location occupied by a project -> do nothing (the warning is logged by :func:`attach_file_handler`)
    - OSError logs ERROR and does not abort startup: logs left at the old location don't affect the data root layout
    """
    logger = logging.getLogger(__name__)
    old_dir = legacy_dir
    new_dir = resolve_log_dir()
    try:
        if not old_dir.is_dir() or is_project_dir(new_dir):
            return
        old_resolved, new_resolved = old_dir.resolve(), new_dir.resolve()
        if old_resolved == new_resolved:
            return
        if new_resolved.is_relative_to(old_resolved) or old_resolved.is_relative_to(new_resolved):
            logger.warning(
                "legacy log dir %s and log dir %s contain each other; leaving both in place", old_dir, new_dir
            )
            return
        if not os.access(old_dir, os.W_OK | os.X_OK):
            logger.warning(
                "legacy log dir %s is not writable; leaving it in place, copy its files to %s manually if needed",
                old_dir,
                new_dir,
            )
            return
        new_dir.mkdir(parents=True, exist_ok=True)
        moved = 0
        for entry in sorted(old_dir.iterdir()):
            target = new_dir / entry.name
            if target.exists() or target.is_symlink():
                logger.warning(
                    "legacy log entry %s not migrated: %s already exists; please merge manually", entry, target
                )
                continue
            try:
                shutil.move(entry, target)
            except OSError as exc:
                logger.error("legacy log entry %s not migrated to %s: %s; please move it manually", entry, target, exc)
                continue
            moved += 1
        if moved:
            logger.info("migrated %d legacy log entries %s -> %s", moved, old_dir, new_dir)
        with contextlib.suppress(OSError):
            old_dir.rmdir()  # hard-delete: infra -- 迁走后的空旧日志目录
    except OSError as exc:
        logger.error(
            "legacy log dir migration FAILED (logs remain at %s; please move them to %s manually): %s",
            old_dir,
            new_dir,
            exc,
        )


def setup_logging(level: str | None = None, *, file: bool = True) -> None:
    """Configure the root logger.

    Args:
        level: log level string (DEBUG/INFO/WARNING/ERROR).
               If not given, read from env var LOG_LEVEL, default INFO.
        file: whether to attach TimedRotatingFileHandler. Pass False at module import time to defer attaching until
              after lifespan -- avoids creating logs/ under the data root at import time, and lets
              migrate_legacy_log_dir() move old same-named log files in before the handler.


    Args:
    """
    if level is None:
        level = os.environ.get("LOG_LEVEL", "INFO")

    numeric_level = getattr(logging, level.upper(), logging.INFO)

    root = logging.getLogger()
    root.setLevel(numeric_level)

    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if not any(getattr(h, _HANDLER_ATTR, False) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        setattr(handler, _HANDLER_ATTR, True)
        root.addHandler(handler)

    if file:
        attach_file_handler(formatter)

    for name in ("uvicorn", "uvicorn.error"):
        uv_logger = logging.getLogger(name)
        uv_logger.handlers.clear()
        uv_logger.propagate = True

    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers.clear()
    access_logger.disabled = True

    logging.getLogger("aiosqlite").setLevel(max(numeric_level, logging.INFO))

    # TOS SDK 在 INFO 级别记录重试时会带上请求体（上传的对象内容），DEBUG 级别记录签名过程；
    # 媒体内容与签名不进普通诊断日志，只放行 WARNING 及以上。
    logging.getLogger("tos").setLevel(max(numeric_level, logging.WARNING))

    _install_httpx_url_redaction()


def attach_file_handler(formatter: logging.Formatter | None = None) -> None:
    """Attach a TimedRotatingFileHandler to the root logger (on by default, rotates daily, keeps 7).

    Idempotent: returns directly if already attached. Called by setup_logging, and can also be triggered on its own in
    lifespan -- the latter is used to run migrate_legacy_log_dir() first to move old logs in, then attach the file
    handler, so the handler doesn't create arcreel.log first and leave the old same-named file behind.
    """
    if _file_logging_disabled():
        return

    root = logging.getLogger()
    if any(getattr(h, _FILE_HANDLER_ATTR, False) for h in root.handlers):
        return

    if formatter is None:
        formatter = logging.Formatter(
            fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

    try:
        log_dir = resolve_log_dir()
        if is_project_dir(log_dir):
            logging.getLogger(__name__).warning(
                "file logging disabled for this run: %s contains %s; "
                "file logging resumes once that directory no longer holds a project",
                log_dir,
                PROJECT_FILENAME,
            )
            return
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = TimedRotatingFileHandler(
            filename=str(log_dir / "arcreel.log"),
            when="midnight",
            backupCount=7,
            encoding="utf-8",
            utc=False,
        )
        file_handler.setFormatter(formatter)
        setattr(file_handler, _FILE_HANDLER_ATTR, True)
        root.addHandler(file_handler)
    except Exception as exc:
        logging.getLogger(__name__).warning("file logging disabled: %s", exc)
