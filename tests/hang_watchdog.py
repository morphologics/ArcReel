"""Hang diagnostics: when the process makes no test progress for a long time, write all threads' stacks to the dump
directory.

Loaded by the root conftest's ``pytest_plugins``, enabled only when the env var ``ARCREEL_TEST_HANG_DUMP_DIR`` names a
directory (the CI backend test job); local runs are unaffected. The xdist controller and each worker write their own
set of files, with the worker id and pid in the name, so a worker restarted after a crash is told apart from the
original:

- ``<id>-<pid>.progress``: the process running tests records each test as it starts. When a worker is killed
  outright, the last line is the test it was running.
- ``<id>-<pid>.stacks``: when the process makes no progress within ``IDLE_DUMP_SECONDS``, record the current phase and
  dump all threads' stacks; if there is still no progress, dump again at the same interval. When the process calls
  ``os._exit``, it likewise first records the exit code and all threads' stacks, then exits.
- ``<id>-<pid>.<signal name>``: all threads' stacks when the process receives a signal in ``CRASH_SIGNALS``; then it
  is handed to the original handling as usual (SIGTERM still ends the process, SIGINT still raises
  KeyboardInterrupt).
- The controller's ``.progress`` also records each worker that went down, with its exit code or the signal that
  killed it.

pytest-timeout only covers a single test's setup/call/teardown, and its signal method only takes effect once the
main thread is back in bytecode; it cannot see sticking points like session teardown or a worker waiting for
non-daemon threads on exit. The watchdog here is an independent daemon thread covering those phases. It does not
borrow faulthandler's ``dump_traceback_later``: that has only one timer per process, and the dump is lost once any
other caller resets or cancels it.
"""

from __future__ import annotations

import faulthandler
import os
import signal
import subprocess
import threading
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any, NoReturn, TextIO

import pytest

DUMP_DIR_ENV = "ARCREEL_TEST_HANG_DUMP_DIR"
# Override the no-progress threshold (seconds), so this plugin's own contract tests can shorten the wait.
IDLE_SECONDS_ENV = "ARCREEL_TEST_HANG_IDLE_SECONDS"
# A single test's timeout is 120s (pyproject's timeout); leave headroom here and dump only when even the test timeout
# failed to wrap things up.
IDLE_DUMP_SECONDS = 180.0
# Signals on which to dump stacks: SIGTERM and SIGHUP, which end the process silently, and SIGINT, sent when execnet
# loses contact and when CI cancels.
# Fatal signals like SIGSEGV belong to pytest's faulthandler plugin, which writes stacks to stderr; it only prepared an
# alternate signal stack for the thread that enabled it, so when another thread overflows its stack the handler cannot
# run and the process dies silently.
CRASH_SIGNALS = ("SIGTERM", "SIGHUP", "SIGINT")
# Upper limit (seconds) on waiting for a dead worker's process to end and fetching its exit status.
EXIT_STATUS_WAIT_SECONDS = 5.0

_real_os_exit = os._exit

# One watchdog per process; the controller's report hook has no access to config, so it lives at module level.
_watchdog: HangWatchdog | None = None


class HangWatchdog:
    """Record progress; when there is no progress within ``idle_seconds``, write all threads' stacks to ``stacks``."""

    def __init__(self, progress: TextIO, stacks: TextIO, idle_seconds: float) -> None:
        self._progress = progress
        self._stacks = stacks
        self._idle_seconds = idle_seconds
        self.pid = os.getpid()
        self._phase = "startup"
        self._last_progress = time.monotonic()
        self._thread = threading.Thread(target=self._run, name="hang-watchdog", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def mark(self, phase: str, *, record: bool = False) -> None:
        """Record the current phase and restart the timer; when ``record`` is true, also append it to the progress file."""
        self._phase = phase
        self._last_progress = time.monotonic()
        if record:
            self.note(phase)

    def note(self, line: str) -> None:
        """Append one line to the progress file without changing the current phase."""
        self._progress.write(f"{_timestamp()} {line}\n")

    def dump(self, reason: str) -> None:
        """Write the reason, the current phase and all threads' stacks to ``stacks``."""
        self._stacks.write(f"===== {_timestamp()} {reason}，当前阶段：{self._phase}\n")
        self._stacks.flush()
        faulthandler.dump_traceback(file=self._stacks, all_threads=True)

    def _run(self) -> None:
        while True:
            time.sleep(min(self._idle_seconds / 4, 5.0))
            idle = time.monotonic() - self._last_progress
            if idle < self._idle_seconds:
                continue
            self.dump(f"已 {idle:.0f}s 无进展")
            self._last_progress = time.monotonic()


def _timestamp() -> str:
    return time.strftime("%H:%M:%S", time.gmtime())


def _traced_os_exit(status: int) -> NoReturn:
    # os._exit runs no finally or atexit, and the process just vanishes; first leave a record of who called it and on which
    # path.
    # Child processes forked by tests finish with os._exit as usual and are not dumped.
    # The exit must still happen even if dumping fails (e.g. disk full).
    try:
        if _watchdog is not None and _watchdog.pid == os.getpid():
            _watchdog.dump(f"调用 os._exit({status})")
    finally:
        _real_os_exit(status)


def _dump_stacks_on_signals(directory: Path, stem: str) -> None:
    if not hasattr(faulthandler, "register"):
        return
    for name in CRASH_SIGNALS:
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        # faulthandler writes directly to the fd inside the signal handler, so it can dump even when the main thread is stuck in
        # C code; faulthandler holds a reference to the file object, so it is not collected. chain=True keeps the original
        # handling in effect.
        file = (directory / f"{stem}.{name}").open("a", encoding="utf-8")
        faulthandler.register(signum, file=file, all_threads=True, chain=True)


def _describe_exit(node: Any) -> str:
    """Get the exit status of a dead worker process; when unavailable, say why."""
    # execnet does not expose the subprocess behind the popen gateway; get it via its internal structure, and fall back to
    # an explanation if that structure changes.
    popen = getattr(getattr(getattr(node, "gateway", None), "_io", None), "popen", None)
    if not isinstance(popen, subprocess.Popen):
        return "取不到进程退出状态"
    try:
        returncode = popen.wait(timeout=EXIT_STATUS_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        return f"进程 {EXIT_STATUS_WAIT_SECONDS:.0f}s 内未退出"
    if returncode < 0:
        return f"进程被信号 {signal.Signals(-returncode).name} 终止"
    return f"进程退出码 {returncode}"


def pytest_configure(config: pytest.Config) -> None:
    global _watchdog
    dump_dir = os.environ.get(DUMP_DIR_ENV, "").strip()
    if not dump_dir:
        return
    directory = Path(dump_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"{os.environ.get('PYTEST_XDIST_WORKER', 'controller')}-{os.getpid()}"
    # Line-buffered: when the process is killed outright, every line already written has reached the kernel.
    progress = (directory / f"{stem}.progress").open("a", buffering=1, encoding="utf-8")
    stacks = (directory / f"{stem}.stacks").open("a", buffering=1, encoding="utf-8")
    idle_seconds = float(os.environ.get(IDLE_SECONDS_ENV) or IDLE_DUMP_SECONDS)
    _watchdog = HangWatchdog(progress, stacks, idle_seconds)
    _watchdog.mark("configure")
    _watchdog.start()
    os._exit = _traced_os_exit
    _dump_stacks_on_signals(directory, stem)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Generator[None, object, object]:
    if _watchdog is not None:
        _watchdog.mark(f"run {item.nodeid}", record=True)
    try:
        return (yield)
    finally:
        if _watchdog is not None:
            _watchdog.mark(f"after {item.nodeid}")


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    # The xdist controller runs no tests; it counts progress from reports sent back by workers.
    if _watchdog is not None:
        _watchdog.mark(f"report {report.nodeid} {report.when}")


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: object | None) -> None:
    # Only the xdist controller has this hook; an empty error means a normal finish.
    if _watchdog is not None and error is not None:
        worker_id = getattr(getattr(node, "gateway", None), "id", "?")
        _watchdog.note(f"worker {worker_id} 宕机（{error}），{_describe_exit(node)}")


def pytest_sessionfinish() -> None:
    if _watchdog is not None:
        _watchdog.mark("sessionfinish", record=True)


def pytest_unconfigure() -> None:
    # Do not stop the watchdog: after unconfigure the process still waits for non-daemon threads and runs atexit, and
    # getting stuck there must be dumped too.
    if _watchdog is not None:
        _watchdog.mark("unconfigure，等待进程退出", record=True)
