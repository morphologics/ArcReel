"""Event-loop blocking guard for tests: blocking calls made by lib/server code on the event-loop thread fail the test.

Loaded by the root conftest's ``pytest_plugins`` and active for the whole session, covering both sync and async
tests: the app code of a sync ``TestClient`` runs on the anyio portal thread's own event loop and is checked too.

Detection borrows blockbuster's interception points (files, ``os``, socket, sqlite, ``time.sleep``, contended
``threading.Lock``) and adds four kinds of lock waits: blocking-mode portalocker file locks (project file lock,
generation-admission sync lock, etc.), the polling wait of the artifact manifest lock, and the version-management
thread lock. Non-blocking try-locks are not violations.

**Record, don't raise.** By default blockbuster raises ``BlockingError`` at an interception point; broad exception
handling in business code swallows it (an inference failure falls back to a default, an executor records the
exception as a task failure), and the violation disappears. Here each interception point's allow predicate is
replaced with "judge, record, allow": the call proceeds as usual, the violation is recorded on the current test,
and when the test reports each phase, violations not on the exemption list turn it into a failure. There is no
other way to exempt.

**Attribution.** Walking outward from the blocking point along the call stack, the first lib/server async function
is the violation entry (file + qualified name), even when the walk passes ``tests/`` frames: a test double that a
lib/server async function calls reads and writes disk under ``tests/``, and with the production dependency the same
place blocks the event loop just the same. When the double itself does I/O the production implementation would not,
make the double an in-memory implementation. When the whole stack has no lib/server async frame, passing through a
``tests/`` frame means the test itself drives the blocking (the test calls sync lib code directly) and it does not
count; otherwise it is a sync function called back directly by the event loop, and the outermost lib/server frame
is taken. A ``to_thread`` inlined in a test runs on a worker thread and is not checked anyway.

**Always allowed**: writing logs to disk, traceback reading source lines, ``realpath`` resolving symlinks, deferred
imports inside functions, asyncpg parsing connection parameters when connecting, coverage waiting for its own data
lock while recording coverage data, and the bodies of module-level unbounded caches (``functools.cache``) or
parameterless cached loaders. The last two run only once per process, and which test hits the first call depends
on scheduling order; functions with a bounded, per-argument cache get evicted and re-read, so they are not allowed.

**Stack preview.** The error lists lib/server/tests frames, and additionally keeps, in real call order, the
innermost few non-repo frames (stdlib, third-party packages) between the interception point and the first repo
frame; when the blocking is triggered by non-repo code invoked at a business-code await, they show who it was.

The permanent exemption list ``exemptions.toml`` holds only one-off blocking on the app startup and shutdown paths,
each with a stated reason. At the end of a full run (no selection or filtering), entries on the exemption list that
were not triggered make the session fail; with ``--blocking-guard-expect-all-exemptions`` a filtered run does the
same (in CI only the unit job passes it): when the startup and shutdown paths change, delete the matching entries
along with them.

**Known limits.** The unbounded-cache allowance cannot tell a fixed key set from keys that grow with input: the
latter block once per new key, which review must catch by the rule "the event-loop thread only schedules". The
guard only covers paths the tests run: routes without tests, or routes whose tests replace the whole file system
with a double, still let blocking slip through; when adding tests for such routes, keep the real-I/O step in the
double.
"""

from __future__ import annotations

import inspect
import logging
import os
import sys
import sysconfig
import threading
import tomllib
from collections import defaultdict
from collections.abc import Callable, Generator, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import Any

import blockbuster
import pytest
from blockbuster import BlockBuster, BlockBusterFunction

EXEMPTIONS_RELPATH = "tests/blocking_guard/exemptions.toml"
EXPECT_ALL_EXEMPTIONS_OPTION = "--blocking-guard-expect-all-exemptions"
SCANNED_DIRS = ("lib", "server")
TESTS_DIR = "tests"

_ASYNC_CODE_FLAGS = inspect.CO_COROUTINE | inspect.CO_ITERABLE_COROUTINE | inspect.CO_ASYNC_GENERATOR
_GUARD_DIR = str(Path(__file__).resolve().parent) + os.sep
_GUARD_MODULE = __name__
_LOGGING_DIR = str(Path(logging.__file__).resolve().parent) + os.sep
_BLOCKBUSTER_DIR = str(Path(blockbuster.__file__).resolve().parent) + os.sep
# Non-repo frames drop these prefixes in the preview, keeping only the path relative to the package or stdlib.
_STDLIB_DIRS = tuple(
    sorted(
        {
            str(path) + os.sep
            for name in ("stdlib", "platstdlib")
            for path in (Path(sysconfig.get_paths()[name]), Path(sysconfig.get_paths()[name]).resolve())
        },
        key=len,
        reverse=True,
    )
)

# Frames allowed on any stack, unrelated to business blocking: writing logs to disk, traceback reading source lines,
# deferred imports inside functions.
# realpath lstat()s segment by segment (not an interception point) and only calls readlink when the path goes through
# a symlink: the macOS temp dir lives under /var -> /private/var and Linux's does not, so without allowing it the same
# code would violate only on macOS.
# When parsing connection parameters, asyncpg probes ~/.pgpass and the certificate files under ~/.postgresql on the
# event loop, once per new connection. The violation would be charged to whichever caller happened to make the pool
# open a new connection, varying with run order, and it only shows up under PostgreSQL; violations that only show up
# under PostgreSQL are invisible in SQLite runs.
# Each time coverage's tracer enters or resumes a traced frame, it acquires its own data lock blocking via lock_data
# (the lock exists only when concurrency includes thread); when a tracer on a worker thread happens to hold the lock,
# the event-loop thread waits for it. The violation lands on an arbitrary traced coroutine depending on thread
# interleaving, commonly the generation-queue worker main loop at the moment it resumes at an await; this lock only
# exists in coverage runs and not on production paths. Only this one path through lock_data is allowed; a
# lock.acquire without lock_data on the stack is still recorded as a violation, and the non-repo frame taking the lock
# is shown in the stack preview.
_ALWAYS_ALLOWED_FRAMES: tuple[tuple[str, frozenset[str] | None], ...] = (
    ("posixpath.py", frozenset({"realpath", "_joinrealpath"})),
    ("<frozen posixpath>", frozenset({"realpath", "_joinrealpath"})),
    ("linecache.py", frozenset({"getlines", "updatecache", "checkcache", "lazycache"})),
    ("<frozen importlib._bootstrap>", None),
    ("<frozen importlib._bootstrap_external>", None),
    ("asyncpg/connect_utils.py", frozenset({"_parse_connect_arguments"})),
    ("coverage/collector.py", frozenset({"lock_data"})),
)

# The two budgets of the stack preview do not crowd each other out: at most this many repo frames (lib/server/tests),
# enough to see the caller; the non-repo frames between the interception point and the first repo frame get their own
# innermost few, enough to see what actually blocked, with the number of omitted frames noted.
_REPO_PREVIEW_FRAMES = 6
_NON_REPO_PREVIEW_FRAMES = 4


@dataclass(frozen=True, slots=True)
class Violation:
    """One intercepted blocking call."""

    key: str
    call: str
    thread: str
    stack: tuple[str, ...]


@dataclass(slots=True)
class BlockingGuard:
    """Session-level state: interception points, violations pending settlement, and which exemptions were triggered."""

    root: Path
    exemptions: dict[str, str]
    scanned_prefixes: tuple[str, ...] = ()
    tests_prefix: str = ""
    pending: list[Violation] = field(default_factory=list)
    triggered: set[str] = field(default_factory=set)
    deselected: int = 0
    _blockbuster: BlockBuster | None = None
    _extra_functions: list[BlockBusterFunction] = field(default_factory=list)
    _restore: list[Callable[[], None]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.scanned_prefixes = tuple(str(self.root / name) + os.sep for name in SCANNED_DIRS)
        self.tests_prefix = str(self.root / TESTS_DIR) + os.sep

    def activate(self) -> None:
        blockbuster = BlockBuster()
        # abspath of an absolute path only normalizes the string and does not touch the file system; only relative paths read
        # cwd.
        blockbuster.functions["os.path.abspath"].can_block_predicate = _absolute_path_arg
        self._blockbuster = blockbuster
        self._extra_functions = _lock_rules(self._restore)
        for function in [*blockbuster.functions.values(), *self._extra_functions]:
            function.can_block_predicate = self._recording_predicate(function)
            function.activate()

    def deactivate(self) -> None:
        for function in self._extra_functions:
            function.deactivate()
        if self._blockbuster is not None:
            self._blockbuster.deactivate()
        while self._restore:
            self._restore.pop()()

    def _recording_predicate(self, function: BlockBusterFunction) -> Callable[..., bool]:
        allowed = function.can_block_predicate
        allowed_frames = function.can_block_functions
        call = function.full_name

        def predicate(*args: Any, **kwargs: Any) -> bool:
            # blockbuster only gets here when the current thread has a running event loop, and suppresses nested interception
            # during the predicate; returning True allows the original call, so this only judges and records, never raises.
            if not allowed(*args, **kwargs):
                self._inspect(call, allowed_frames, sys._getframe(1))
            return True

        return predicate

    def _inspect(self, call: str, allowed_frames: Iterable[tuple[str, Iterable[str]]], frame: FrameType | None) -> None:
        frames: list[FrameType] = []
        while frame is not None:
            filename = frame.f_code.co_filename
            if _frame_allowed(filename, frame.f_code.co_name, allowed_frames) or _runs_once_per_process(frame):
                return
            frames.append(frame)
            frame = frame.f_back

        key: str | None = None
        outermost_scanned: FrameType | None = None
        driven_by_tests = False
        for candidate in frames:
            filename = candidate.f_code.co_filename
            if _is_guard_frame(candidate):
                continue
            if self._is_tests_frame(candidate):
                # Frames of doubles and test helpers do not end the search: if there is a lib/server async function further out, the
                # same place would block the event loop with production dependencies too, so it is charged to that function.
                driven_by_tests = True
                continue
            if filename.startswith(self.scanned_prefixes):
                if candidate.f_code.co_flags & _ASYNC_CODE_FLAGS:
                    key = self._key(candidate)
                    break
                outermost_scanned = candidate
        if key is None:
            # No lib/server async function wraps the blocking point: passing through a tests/ frame means the test itself drives it
            # (the test calls sync lib code directly), so it does not count; otherwise it is a sync function called back directly
            # by the event loop, and the outermost frame is taken.
            if outermost_scanned is None or driven_by_tests:
                return
            key = self._key(outermost_scanned)

        self.pending.append(Violation(key, call, threading.current_thread().name, self._stack_preview(frames)))

    def _stack_preview(self, frames: list[FrameType]) -> tuple[str, ...]:
        """Stack preview from inside out: the innermost non-repo frames between the interception point and the first repo
        frame, followed by the repo frames.
        """
        non_repo: list[FrameType] = []
        repo: list[FrameType] = []
        for frame in frames:
            if _is_guard_frame(frame) or frame.f_code.co_filename.startswith(_BLOCKBUSTER_DIR):
                continue
            if frame.f_code.co_filename.startswith(self.scanned_prefixes) or self._is_tests_frame(frame):
                repo.append(frame)
            elif not repo:
                non_repo.append(frame)
        lines = [self._describe_frame(f) for f in non_repo[:_NON_REPO_PREVIEW_FRAMES]]
        if len(non_repo) > _NON_REPO_PREVIEW_FRAMES:
            lines.append(f"…（省略 {len(non_repo) - _NON_REPO_PREVIEW_FRAMES} 个非仓库帧）")
        lines.extend(self._describe_frame(f) for f in repo[:_REPO_PREVIEW_FRAMES])
        return tuple(lines)

    def _describe_frame(self, frame: FrameType) -> str:
        return f"{self._display_path(frame.f_code.co_filename)}:{frame.f_lineno} in {frame.f_code.co_qualname}"

    def _display_path(self, filename: str) -> str:
        normalized = filename.replace(os.sep, "/")
        _, marker, inside = normalized.rpartition("/site-packages/")
        if marker:
            return inside
        for stdlib_dir in _STDLIB_DIRS:
            if filename.startswith(stdlib_dir):
                return filename.removeprefix(stdlib_dir).replace(os.sep, "/")
        return self._relpath(filename)

    def _is_tests_frame(self, frame: FrameType) -> bool:
        # Module-name fallback: pytest's assertion-rewrite cache does not fix co_filename, so paths do not match when the cache
        # is reused across machines.
        return frame.f_code.co_filename.startswith(self.tests_prefix) or frame.f_globals.get("__name__", "").startswith(
            f"{TESTS_DIR}."
        )

    def _relpath(self, filename: str) -> str:
        return filename.removeprefix(str(self.root) + os.sep).replace(os.sep, "/")

    def _key(self, frame: FrameType) -> str:
        return f"{self._relpath(frame.f_code.co_filename)}::{frame.f_code.co_qualname}"

    def settle(self) -> list[Violation]:
        """Take the violations pending settlement, record which exemptions were triggered, and return the part outside the
        exemptions.
        """
        drained, self.pending[:] = list(self.pending), []
        unexpected = []
        for violation in drained:
            if violation.key in self.exemptions:
                self.triggered.add(violation.key)
            else:
                unexpected.append(violation)
        return unexpected


def _is_guard_frame(frame: FrameType) -> bool:
    return frame.f_code.co_filename.startswith(_GUARD_DIR) or frame.f_globals.get("__name__", "").startswith(
        _GUARD_MODULE
    )


def _runs_once_per_process(frame: FrameType) -> bool:
    """Whether the frame is the body of a module-level cached loader that runs once per process per argument.

    Such loaders (packaged schemas, rule tables) are like deferred imports inside functions: which test hits the first
    call depends on xdist scheduling, and without allowing them violations would appear or vanish with run order. Only
    unbounded ``functools.cache`` (``lru_cache(maxsize=None)``) and parameterless functions are recognized: functions
    with a bounded, per-argument cache get evicted and re-read, and every re-read is a real blocking call.
    """
    code = frame.f_code
    candidate = frame.f_globals.get(code.co_name)
    if candidate is None or not hasattr(candidate, "cache_info"):
        return False
    if getattr(getattr(candidate, "__wrapped__", None), "__code__", None) is not code:
        return False
    takes_no_arguments = not (
        code.co_argcount or code.co_kwonlyargcount or code.co_flags & (inspect.CO_VARARGS | inspect.CO_VARKEYWORDS)
    )
    return candidate.cache_info().maxsize is None or takes_no_arguments


def _absolute_path_arg(path: object, *_: object, **__: object) -> bool:
    return isinstance(path, (str, bytes, os.PathLike)) and os.path.isabs(path)


def _frame_allowed(filename: str, function: str, allowed_frames: Iterable[tuple[str, Iterable[str]]]) -> bool:
    if filename.startswith(_LOGGING_DIR):
        return True
    normalized = filename.replace("\\", "/")
    for suffix, names in _ALWAYS_ALLOWED_FRAMES:
        if normalized.endswith(suffix) and (names is None or function in names):
            return True
    return any(normalized.endswith(suffix) and function in names for suffix, names in allowed_frames)


class _WatchedRLock:
    """Wrap version management's ``RLock`` so that ``with`` locking goes through an interceptable Python-level
    ``acquire``.

    The C implementation of ``RLock.__enter__`` does not go through the ``acquire`` attribute, and blockbuster's lock
    rules do not cover RLock either.
    """

    __slots__ = ("_lock",)

    def __init__(self, lock: Any) -> None:
        self._lock = lock

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *exc_info: object) -> None:
        self.release()


def _lock_rules(restore: list[Callable[[], None]]) -> list[BlockBusterFunction]:
    """Blocking-wait rules for the project file lock, generation-admission lock, artifact manifest lock and
    version-management lock.
    """
    import portalocker
    import portalocker.portalocker as portalocker_impl

    import lib.artifacts.version_manager as version_manager
    from lib.artifacts.artifact_manifest import ProjectArtifactManifestAdapter

    def portalocker_nonblocking(_file: object, flags: int, *_: object, **__: object) -> bool:
        return bool(flags & portalocker.LOCK_NB)

    def rlock_nonblocking(_lock: object, blocking: bool = True, timeout: float = -1) -> bool:
        return not blocking or timeout == 0

    # The version-management lock caches an RLock per versions.json path; swap in an interceptable wrapper at the factory,
    # and instances still share the same lock.
    original_factory = version_manager._get_versions_file_lock

    watched: dict[int, _WatchedRLock] = {}

    def watched_factory(versions_file: Path) -> Any:
        # The original factory caches per path and never releases, so the same lock has a stable id; the wrapper is likewise
        # reused per lock, keeping "same file, same lock".
        lock = original_factory(versions_file)
        return watched.setdefault(id(lock), _WatchedRLock(lock))

    version_manager._get_versions_file_lock = watched_factory
    restore.append(lambda: setattr(version_manager, "_get_versions_file_lock", original_factory))

    rules = [
        # The project file lock, ProjectManager.file_lock and the generation-admission sync lock all end up in flock via
        # portalocker's blocking mode.
        (
            "文件锁（portalocker 阻塞模式）",
            BlockBusterFunction(portalocker, "lock", can_block_predicate=portalocker_nonblocking),
        ),
        (
            "文件锁（portalocker 阻塞模式）",
            BlockBusterFunction(portalocker_impl, "lock", can_block_predicate=portalocker_nonblocking),
        ),
        # The artifact manifest lock polls with a non-blocking try plus time.sleep, waiting at most 10 seconds; entering it is
        # one lock wait.
        ("产物清单锁（轮询等待）", BlockBusterFunction(ProjectArtifactManifestAdapter, "_locked")),
        ("版本管理锁（RLock）", BlockBusterFunction(_WatchedRLock, "acquire", can_block_predicate=rlock_nonblocking)),
    ]
    for label, function in rules:
        function.full_name = label
    return [function for _, function in rules]


def load_exemptions(root: Path) -> dict[str, str]:
    exemptions: dict[str, str] = {}
    exemptions_path = root / EXEMPTIONS_RELPATH
    if exemptions_path.exists():
        with exemptions_path.open("rb") as fh:
            data = tomllib.load(fh)
        for item in data.get("exemption", []):
            key, reason = item.get("key", ""), str(item.get("reason", "")).strip()
            if not key or not reason:
                raise pytest.UsageError(f"{EXEMPTIONS_RELPATH}: 每条豁免都要有 key 与 reason：{item!r}")
            exemptions[key] = reason
    return exemptions


_GUARD_KEY = pytest.StashKey[BlockingGuard]()
_SESSION_KEY = pytest.StashKey["_SessionTotals"]()


@dataclass(slots=True)
class _SessionTotals:
    triggered: set[str] = field(default_factory=set)
    deselected: int = 0
    full_run: bool = False
    expect_all: bool = False
    errors: list[str] = field(default_factory=list)


def _is_xdist_worker(config: pytest.Config) -> bool:
    return hasattr(config, "workerinput")


def _is_xdist_controller(config: pytest.Config) -> bool:
    return not _is_xdist_worker(config) and bool(getattr(config.option, "dist", "no") != "no")


def _executes_tests(config: pytest.Config) -> bool:
    # --collect-only/--setup-only/--setup-plan do not run tests and cannot record any violation.
    return not any(getattr(config.option, name, None) for name in ("collectonly", "setuponly", "setupplan"))


def _selects_whole_suite(config: pytest.Config) -> bool:
    """Whether the command line selects all of testpaths without any filtering."""
    root = config.rootpath.resolve()
    targets = {root, *((root / p).resolve() for p in config.getini("testpaths"))}
    for arg in config.args:
        if "::" in arg:
            return False
        path = Path(arg)
        resolved = (path if path.is_absolute() else config.invocation_params.dir / path).resolve()
        if resolved not in targets:
            return False
    # --ignore/--ignore-glob skip paths at collection time; they neither change config.args nor go through
    # pytest_deselected.
    filters = ("keyword", "markexpr", "lf", "stepwise", "testmon", "deselect", "ignore", "ignore_glob")
    return not any(getattr(config.option, name, None) for name in filters)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        EXPECT_ALL_EXEMPTIONS_OPTION,
        action="store_true",
        default=False,
        help="本次运行应触发永久豁免清单的每一条：不论路径或关键字筛选，结束时未触发的豁免都让会话失败。",
    )


def pytest_configure(config: pytest.Config) -> None:
    executes = _executes_tests(config)
    config.stash[_SESSION_KEY] = _SessionTotals(
        full_run=executes and _selects_whole_suite(config),
        expect_all=executes and bool(config.getoption(EXPECT_ALL_EXEMPTIONS_OPTION)),
    )
    if config.option.collectonly or _is_xdist_controller(config):
        return
    guard = BlockingGuard(root=config.rootpath, exemptions=load_exemptions(config.rootpath))
    guard.activate()
    config.stash[_GUARD_KEY] = guard


def pytest_unconfigure(config: pytest.Config) -> None:
    guard = config.stash.get(_GUARD_KEY, None)
    if guard is not None:
        guard.deactivate()


def pytest_deselected(items: list[pytest.Item]) -> None:
    if items:
        guard = items[0].config.stash.get(_GUARD_KEY, None)
        if guard is not None:
            guard.deselected += len(items)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    guard = item.config.stash.get(_GUARD_KEY, None)
    if guard is None:
        return report
    unexpected = guard.settle()
    if unexpected:
        text = _describe(unexpected)
        if report.failed:
            report.sections.append(("blocking guard", text))
        else:
            report.outcome = "failed"
            report.longrepr = text
    return report


def _describe(violations: list[Violation]) -> str:
    grouped: dict[str, list[Violation]] = defaultdict(list)
    for violation in violations:
        grouped[violation.key].append(violation)
    lines = ["事件循环线程上发生了阻塞调用（不在永久豁免清单内）："]
    for key, items in grouped.items():
        calls = ", ".join(sorted({v.call for v in items}))
        lines.append(f"  {key}  ← {calls}  [线程 {items[0].thread}]")
        lines.extend(f"      {frame}" for frame in items[0].stack)
    lines.append(
        "把这段同步工作整体放进 asyncio.to_thread（写正式文件用 run_sync_transaction），"
        "或改用异步锁；见 docs/standards/backend.md「事件循环线程只做调度」。"
    )
    return "\n".join(lines)


def pytest_sessionfinish(session: pytest.Session) -> None:
    config = session.config
    totals = config.stash[_SESSION_KEY]
    guard = config.stash.get(_GUARD_KEY, None)
    if guard is not None:
        guard.settle()
        totals.triggered |= guard.triggered
        totals.deselected += guard.deselected
    if _is_xdist_worker(config):
        config.workeroutput["blocking_guard"] = {"triggered": sorted(totals.triggered), "deselected": totals.deselected}
        return
    _finish(config, session, totals)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: object) -> None:
    payload = getattr(node, "workeroutput", {}).get("blocking_guard")
    if not payload:
        return
    totals = node.config.stash[_SESSION_KEY]
    totals.triggered |= set(payload["triggered"])
    totals.deselected += payload["deselected"]


def _finish(config: pytest.Config, session: pytest.Session, totals: _SessionTotals) -> None:
    # The explicit option declares "this batch of tests should trigger every exemption"; filtered-out tests do not affect
    # the verdict.
    complete = (
        (totals.expect_all or (totals.full_run and totals.deselected == 0))
        and not session.shouldstop
        and not session.shouldfail
        and session.exitstatus not in (pytest.ExitCode.INTERRUPTED, pytest.ExitCode.USAGE_ERROR)
    )
    if not complete:
        return
    stale = sorted(set(load_exemptions(config.rootpath)) - totals.triggered)
    if stale:
        totals.errors.extend(f"永久豁免未触发，请从 {EXEMPTIONS_RELPATH} 删除：{key}" for key in stale)
        if session.exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter: Any, config: pytest.Config) -> None:
    totals = config.stash.get(_SESSION_KEY, None)
    if totals is None or not totals.errors:
        return
    terminalreporter.write_sep("=", "blocking guard", red=True)
    for line in totals.errors:
        terminalreporter.write_line(line, red=True)
