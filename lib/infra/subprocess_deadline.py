"""Run external subprocesses (ffmpeg etc.) with a deadline.

On timeout or when the owning task is cancelled: ``terminate()`` -> wait for exit within a grace period -> ``kill()``
if still running -> ``wait()`` to reap, and delete the output files the caller declared, so no leftover processes or
half-finished artifacts remain. The subprocess stdin is always DEVNULL; it reads no input from the parent.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)

DEFAULT_TERMINATE_GRACE_SECONDS = 2.0


class SubprocessDeadlineExceeded(TimeoutError):
    """The subprocess did not exit within the deadline and was terminated."""


class _Process(Protocol):
    @property
    def returncode(self) -> int | None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    async def wait(self) -> int: ...

    async def communicate(self) -> tuple[bytes | None, bytes | None]: ...


Spawner = Callable[..., Awaitable[_Process]]


@dataclass(frozen=True)
class SubprocessResult:
    returncode: int
    stdout: bytes
    stderr: bytes = b""


async def _reap(proc: _Process, grace: float, cleanup: list[Path]) -> None:
    try:
        await _terminate(proc, grace)
    finally:
        # Only run under shield via _reap_to_completion, so cancellation can't interrupt this deletion
        await asyncio.to_thread(_remove, cleanup)


async def _terminate(proc: _Process, grace: float) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()


async def _reap_to_completion(proc: _Process, grace: float, cleanup: list[Path]) -> None:
    """Don't return before cleanup finishes; a cancellation received during cleanup is re-raised after cleanup."""
    reap = asyncio.ensure_future(_reap(proc, grace, cleanup))
    cancelled = False
    while not reap.done():
        try:
            await asyncio.shield(reap)
        except asyncio.CancelledError:
            cancelled = True
    reap.result()
    if cancelled:
        raise asyncio.CancelledError


def _remove(paths: Iterable[Path]) -> None:
    """Best-effort delete; a delete failure is only logged and doesn't override a propagating timeout or cancellation."""
    for path in paths:
        try:
            path.unlink(missing_ok=True)  # hard-delete: temp -- 超时被杀的子进程留下的输出
        except OSError:
            logger.warning("could not delete subprocess output %s", path, exc_info=True)


async def run_with_deadline(
    args: Sequence[str],
    *,
    deadline_seconds: float,
    grace: float = DEFAULT_TERMINATE_GRACE_SECONDS,
    capture_stdout: bool = False,
    capture_stderr: bool = False,
    cleanup_paths: Iterable[Path] = (),
    spawn: Spawner | None = None,
    cwd: Path | None = None,
) -> SubprocessResult:
    """Run the subprocess until it exits or ``deadline_seconds`` seconds pass.

    ``spawn`` defaults to ``asyncio.create_subprocess_exec`` taken at call time; ``cwd`` is the subprocess working dir,
    inherited from the current process by default.

    Raises:
        SubprocessDeadlineExceeded: deadline reached; the subprocess is terminated and reaped, ``cleanup_paths`` deleted.
        asyncio.CancelledError: the owning task was cancelled; same cleanup, then propagated as is.



    Raises:
    """
    cleanup = list(cleanup_paths)
    proc = await (spawn or asyncio.create_subprocess_exec)(
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE if capture_stdout else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE if capture_stderr else asyncio.subprocess.DEVNULL,
        cwd=cwd,
    )
    try:
        if capture_stdout or capture_stderr:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=deadline_seconds)
        else:
            await asyncio.wait_for(proc.wait(), timeout=deadline_seconds)
            stdout = stderr = b""
    except TimeoutError:
        await _reap_to_completion(proc, grace, cleanup)
        raise SubprocessDeadlineExceeded(f"{args[0]} did not exit within {deadline_seconds}s") from None
    except asyncio.CancelledError:
        await _reap_to_completion(proc, grace, cleanup)
        raise

    assert proc.returncode is not None
    return SubprocessResult(returncode=proc.returncode, stdout=stdout or b"", stderr=stderr or b"")
