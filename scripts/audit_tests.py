#!/usr/bin/env python3
"""Statically audit `tests/` for two mechanically detectable kinds of negative-value tests.

Class 1 "tests the mock itself": every assertion in a test function targets the call records of a
test double (`assert_called*` / `assert_awaited*` / `call_args*` / `call_count` / `await_count`,
or a call-record container injected by monkeypatch), with no assertion on return values, state or
side effects.

Class 2 "patches a public entry point or private symbol of the code under test": the target of
`patch(...)` / `patch.object(...)` / `monkeypatch.setattr(...)` starts with a production package
(`lib.` / `server.` / `arcreel_market_core.`) and hits a `_`-prefixed private symbol;
also integration-marked cases that patch the public entry point of the module under test itself.

Class 3 "shared infrastructure structure": conftest is imported; a test file defines a fixture with the
same name as an effective conftest; a same-named fixture is defined in 3 or more test files; a local
conftest and an ancestor conftest define a same-named fixture.
Only module-level fixtures are counted; a fixture inside a class is scoped to that class and is not
cross-file duplication of shared infrastructure.
The same `patch` / `patch.object` target appears in 3 or more test files; public symbols of
`tests/fakes.py` and `tests/factories.py` are used by fewer than 2 other test files.

Class 4 "file shape": split suffixes `_more` / `_full` / `_coverage` / `_extra` / `_additional`;
the 3000-line per-file circuit breaker; frontend test files located under a `__tests__/` directory.
Backend `tests/**/*.py` and frontend `frontend/src/**/*.test.*` are both bound by this class;
frontend semantic rules belong to eslint and are not in this script.

Class 5 "duplicate cases": within one test file, two cases whose function bodies, with the docstring
removed, have the same `ast.unparse` normalized form; or one case whose body equals one row of the
`@parametrize` table of another case in the same file. The check is limited to the same file and
requires identical parameter names (with defaults), non-parametrize decorators and class-level context.

`--check` is the gate form: it lists all hits above as `rule-number file:line fix-guidance` and exits
with code 1 if there is any. Zero tolerance, no baseline, no exemption annotations: false positives are
fixed by changing this script.

The default backend test directories are `tests/` and the workspace subpackages' `packages/*/tests/`;
repeat `--tests` to specify them.

No third-party dependencies, only `ast`. See `--help` for usage.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Container, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass
from fnmatch import fnmatch
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple, TypeGuard

MOCK_FACTORIES = {
    "MagicMock",
    "AsyncMock",
    "Mock",
    "NonCallableMock",
    "NonCallableMagicMock",
    "PropertyMock",
    "create_autospec",
    "mock_open",
}

PATCH_FUNCS = {"patch", "mock.patch", "unittest.mock.patch", "mocker.patch"}

PATCH_OBJECT_FUNCS = {f"{prefix}.object" for prefix in PATCH_FUNCS}

DOUBLE_ASSERT_METHODS = {
    "assert_called",
    "assert_called_once",
    "assert_called_with",
    "assert_called_once_with",
    "assert_any_call",
    "assert_has_calls",
    "assert_not_called",
    "assert_awaited",
    "assert_awaited_once",
    "assert_awaited_with",
    "assert_awaited_once_with",
    "assert_any_await",
    "assert_has_awaits",
    "assert_not_awaited",
}

DOUBLE_ATTRS = {
    "call_args",
    "call_args_list",
    "call_count",
    "await_args",
    "await_args_list",
    "await_count",
    "mock_calls",
    "method_calls",
    "called",
    "awaited",
    "call_list",
}

# Assertion helper functions: a call counts as a substantive assertion (conservative, leaning toward lowering class 1 false positives).
ASSERT_HELPER_PREFIXES = ("assert", "_assert", "check_", "_check", "verify_", "_verify", "expect_")

FAIL_ASSERT_CALLS = {"fail"}
CALLABLE_ASSERT_CALLS = {"raises", "warns", "deprecated_call"}
PYTEST_MODULE = "pytest"


class PytestAssertNames(NamedTuple):
    """Visible spellings of the pytest assertion API in this module: module aliases + directly imported names mapped to canonical names."""

    module_aliases: set[str]
    direct: dict[str, str]

    def canonical(self, fname: str) -> str | None:
        """Resolve the dotted path of a call site to the canonical name of a pytest assertion; return None for anything not from pytest."""
        if "." in fname:
            root, last = fname.split(".", 1)[0], fname.split(".")[-1]
            return last if root in self.module_aliases else None
        return self.direct.get(fname)


def resolve_pytest_asserts(tree: ast.Module) -> PytestAssertNames:
    """Parse `import pytest [as pt]` and `from pytest import fail [as ...]`.

    Judging only by the last segment of the method name would treat a same-named method of any object
    (`worker.fail("network")`) as an assertion, which under a must-pass gate opens a hole in
    NO-ASSERTION that can be bypassed just by naming.
    """
    module_aliases: set[str] = set()
    direct: dict[str, str] = {}
    known = FAIL_ASSERT_CALLS | CALLABLE_ASSERT_CALLS
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == PYTEST_MODULE:
                    module_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == PYTEST_MODULE:
            for alias in node.names:
                if alias.name in known:
                    direct[alias.asname or alias.name] = alias.name
    return PytestAssertNames(module_aliases, direct)


BUILTIN_NAMES = {
    "len",
    "any",
    "all",
    "str",
    "int",
    "float",
    "bool",
    "list",
    "dict",
    "set",
    "tuple",
    "sorted",
    "isinstance",
    "type",
    "abs",
    "min",
    "max",
    "sum",
    "range",
    "enumerate",
    "zip",
    "repr",
    "getattr",
    "hasattr",
    "pytest",
    "math",
    "json",
    "re",
}

# Class 2 motivation tiers. Matched in order: polling/retry > external I/O > logic under test itself.
TIMING_RE = re.compile(
    r"(?i)(sleep|poll|interval|delay|timeout|backoff|retry|retries|max_attempts|attempts"
    r"|wait|deadline|_seconds$|_secs$|_ms$|tick|schedule|monotonic|perf_counter)"
)

IO_RE = re.compile(
    r"(?i)(http|requests?|aiohttp|client|session|urlopen|download|upload|fetch|subprocess"
    r"|popen|ffmpeg|ffprobe|probe|socket|smtp|s3|oss|bucket|storage|blob|boto|openai|anthropic"
    r"|dashscope|volc|ark|gemini|vertex|minimax|kling|veo|sdk|api|invoke|submit|dispatch"
    r"|_post|_get|_put|_delete|_request|_query|_execute|engine|connect|conn|cursor"
    r"|read_bytes|write_bytes|read_text|write_text|copy2|rmtree|unlink|which|check_output"
    r"|getenv|environ|utcnow|now$|uuid|token|credential|env$|load_env|shell|command|exec)"
)

IO_MODULE_HINTS = (
    "_backends",
    ".storage",
    ".db",
    ".database",
    ".http",
    ".client",
    "lib.generation.media_generator",
    "lib.artifacts.media_artifact_currency",
    "lib.ffmpeg",
    "server.db",
)

MOTIVE_TIMING = "bypass polling/retry wait constants"
MOTIVE_IO = "bypass external I/O"
MOTIVE_LOGIC = "bypass the logic under test itself"

# The regexes look only at symbol names, so their hit rate is limited. The table below is a manual
# judgment made after reading the production code symbol by symbol, covering targets the regexes get wrong;
# all other targets are filed by regex. Changing this table changes the three-tier numbers in the report;
# please attach the basis for the judgment when adding or removing entries.
MOTIVE_OVERRIDES = {
    # Name does not look like I/O, but actually goes through ConfigResolver / the filesystem / remote probing.
    "server.media_tools.image_edits._i2i_provider_available": MOTIVE_IO,
    "lib.artifacts.artifact_manifest._O_NOFOLLOW": MOTIVE_IO,
    "server.routers.system_config._read_app_version": MOTIVE_IO,
    "server.services.system.diagnostics._app_version": MOTIVE_IO,
    "server.app._DOCKERENV_PATH": MOTIVE_IO,
    "server.app._CGROUP_PATH": MOTIVE_IO,
    "server.app._migrate_source_encoding_on_startup": MOTIVE_IO,
    "server.routers.custom_providers._run_discover": MOTIVE_IO,
    "server.routers.custom_providers._test_google": MOTIVE_IO,
    "lib.project.project_manager.ProjectManager._write_script_unlocked": MOTIVE_IO,
    "lib.project.project_manager.ProjectManager._read_script_unlocked": MOTIVE_IO,
    "lib.artifacts.artifact_activation._ensure_activation_backup": MOTIVE_IO,
    "server.services.tasks.reference_video_tasks._stage_provider_media_for_task": MOTIVE_IO,
    "server.services.grid.grid_split._register_split_entries_atomically": MOTIVE_IO,
    "server.agent_runtime.event_log._is_client_key_violation": MOTIVE_LOGIC,
    "lib.backends.video_backends.v2_video_generations._LARGE_IMAGE_WARN_BYTES": MOTIVE_LOGIC,
    "server.services.admission.cost_estimation.quote_video_request_from_price": MOTIVE_LOGIC,
}

MONKEYPATCH_SETTERS = {"setattr", "delattr"}


def monkeypatch_context_aliases(tree: ast.Module) -> dict[str, list[tuple[int, int]]]:
    """Aliases bound by `with monkeypatch.context() as m` / `with pytest.MonkeyPatch.context() as m` and the line range of their with block.

    Only calls inside the with block that owns the alias count as monkeypatch; a same-named variable's
    setattr elsewhere is not counted.
    """
    aliases: dict[str, list[tuple[int, int]]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.With, ast.AsyncWith)):
            continue
        for item in node.items:
            opener = item.context_expr
            name = call_name(opener) if isinstance(opener, ast.Call) else None
            receiver, _, method = (name or "").rpartition(".")
            if (
                method == "context"
                and ("monkeypatch" in receiver or receiver in ("MonkeyPatch", "pytest.MonkeyPatch"))
                and isinstance(item.optional_vars, ast.Name)
            ):
                span = (node.lineno, node.end_lineno or node.lineno)
                aliases.setdefault(item.optional_vars.id, []).append(span)
    return aliases


@dataclass
class DoubleOnlyTest:
    path: str
    line: int
    func: str
    marks: list[str]
    double_assertions: int
    evidence: list[str]
    subjects: list[str]


@dataclass
class PatchSite:
    path: str
    line: int
    func: str
    marks: list[str]
    target: str
    kind: str
    private: bool
    module: str | None
    symbol_origin: str
    module_under_test: str | None
    hits_module_under_test: bool
    motive: str
    # The target root was resolved to an import (string-literal targets are always true); when false, the root is a local object and the same name does not mean the same object.
    import_rooted: bool


@dataclass
class NoAssertionTest:
    path: str
    line: int
    func: str
    marks: list[str]


@dataclass
class FileStat:
    path: str
    test_funcs: int = 0
    double_only: int = 0
    no_assertion: int = 0
    private_patches: int = 0
    integration_self_patches: int = 0


def dotted(node: ast.expr | None) -> str | None:
    """Resolve a Name / Attribute chain into a dotted string."""
    if node is None:
        return None
    parts: list[str] = []
    cur: ast.expr = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name):
        return None
    parts.append(cur.id)
    return ".".join(reversed(parts))


def const_str(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def call_name(node: ast.Call) -> str | None:
    return dotted(node.func)


def is_patch_object_call(node: ast.Call) -> bool:
    name = call_name(node)
    return name in PATCH_OBJECT_FUNCS


def is_patch_call(node: ast.Call) -> bool:
    """Strict allowlist. It cannot be decided by the `.patch` suffix: `client.patch(...)` is an HTTP method,
    and a misjudgment would treat a real HTTP response as a test double and wrongly file many valid cases
    under class 1.
    """
    name = call_name(node)
    return name in PATCH_FUNCS or name in PATCH_OBJECT_FUNCS


def is_mock_factory_call(node: ast.Call) -> bool:
    name = call_name(node)
    if name is None:
        return False
    return name.split(".")[-1] in MOCK_FACTORIES


def marks_of(decorators: list[ast.expr]) -> list[str]:
    out: list[str] = []
    for dec in decorators:
        target = dec.func if isinstance(dec, ast.Call) else dec
        name = dotted(target)
        if not name:
            continue
        parts = name.split(".")
        if "mark" in parts:
            idx = parts.index("mark")
            if idx + 1 < len(parts):
                out.append(parts[idx + 1])
    return out


COLLECTED_TEST_FILE_GLOBS = ("test_*.py", "*_test.py")


def is_collected_test_module(path: Path, tree: ast.Module) -> bool:
    """pytest collects cases only from `test_*.py` / `*_test.py`, and a module-level `__test__ = False` always opts out.

    Functions starting with `test` in conftest and support modules are utility functions; treating them as
    cases by name would inflate the class 1 count.
    Module collection goes through `PyCollector.collect`, which reads `__test__` in the same code as for
    classes, so the two levels of the marker are equivalent.
    """
    if not any(fnmatch(path.name, pattern) for pattern in COLLECTED_TEST_FILE_GLOBS):
        return False
    return not opts_out_of_collection(tree.body)


COLLECTED_TEST_CLASS_GLOB = "Test*"
UNITTEST_BASES = ("TestCase", "IsolatedAsyncioTestCase")


def resolve_unittest_cases(imports: list[ast.Import | ast.ImportFrom], classes: list[ast.ClassDef]) -> set[str]:
    """Names of unittest case classes resolvable within the module: import aliases + the inheritance closure within this module.

    The judgment grammar stops there: only evidence visible in this module is accepted. Cross-module
    inheritance (a base class in another module that inherits `TestCase`) cannot be resolved and is
    treated as a non-match; this is a deliberately kept false-negative residue, backstopped by manual
    review. The opposite direction (misjudging a same-named non-unittest base class as a case class)
    would turn legitimate code red on a must-pass gate, which costs more, so it is better to miss than
    to misreport.
    """
    direct: set[str] = set()
    module_aliases: set[str] = set()
    for node in imports:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "unittest" or alias.name.startswith("unittest."):
                    module_aliases.add(alias.asname or alias.name.split(".")[0])
        elif (node.module or "").split(".")[0] == "unittest":
            for alias in node.names:
                if alias.name in UNITTEST_BASES:
                    direct.add(alias.asname or alias.name)

    known = set(direct)
    changed = True
    while changed:
        changed = False
        for cls in classes:
            if cls.name in known:
                continue
            if any(_is_unittest_base(base, known, module_aliases) for base in cls.bases):
                known.add(cls.name)
                changed = True
    return known


def _is_unittest_base(base: ast.expr, known: set[str], module_aliases: set[str]) -> bool:
    if isinstance(base, ast.Name):
        return base.id in known
    if isinstance(base, ast.Attribute):
        root = (dotted(base.value) or "").split(".")[0]
        return base.attr in UNITTEST_BASES and root in module_aliases
    return False


class CollectionScope(NamedTuple):
    """Module-level pre-parsed collection criteria: the whole-module evidence that `is_collected_test_class` needs when judging each class."""

    unittest_cases: frozenset[str]
    opted_out_classes: frozenset[str]
    abstract_classes: frozenset[str]
    ctor_classes: frozenset[str]


def resolve_collection_scope(tree: ast.Module) -> CollectionScope:
    """One `ast.walk` pass gathers the whole-module evidence for every criterion: walking once per criterion is considerable repeated traversal at the scale of 500 files.

    Same-named classes (nested classes under different outer scopes) are merged here by bare name: base
    class references are written as bare names, so their lexical ownership cannot be statically
    recovered. Merging is always conservative: if any same-named class opts out of collection / is
    abstract / has a constructor, the name as a whole is treated as not collected, in the same direction
    as the other criteria in this section: better to miss than to misreport.
    """
    classes: list[ast.ClassDef] = []
    imports: list[ast.Import | ast.ImportFrom] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            classes.append(node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(node)
    by_name: dict[str, list[ast.ClassDef]] = defaultdict(list)
    for node in classes:
        by_name[node.name].append(node)
    return CollectionScope(
        frozenset(resolve_unittest_cases(imports, classes)),
        resolve_opted_out_classes(tree, by_name),
        resolve_abstract_classes(by_name),
        _inherited(by_name, {name for name, nodes in by_name.items() if any(_declares_ctor(n) for n in nodes)}),
    )


def base_names(node: ast.ClassDef) -> list[str]:
    """Base class names resolvable within this module.

    A generic base class `Base[int]` is an `ast.Subscript` whose real base is on `.value`; a dotted base
    class comes from another module, cannot be resolved statically and is treated as a non-match.
    """
    out: list[str] = []
    for base in node.bases:
        target = base.value if isinstance(base, ast.Subscript) else base
        if isinstance(target, ast.Name):
            out.append(target.id)
    return out


def _inherited(by_name: dict[str, list[ast.ClassDef]], seeds: set[str]) -> frozenset[str]:
    """The seed set propagates down the inheritance chain resolvable within this module to all subclasses."""
    known = set(seeds)
    changed = True
    while changed:
        changed = False
        for name, nodes in by_name.items():
            if name in known:
                continue
            if any(base in known for node in nodes for base in base_names(node)):
                known.add(name)
                changed = True
    return frozenset(known)


def resolve_opted_out_classes(tree: ast.Module, by_name: dict[str, list[ast.ClassDef]]) -> frozenset[str]:
    """Names of classes in this module for which `__test__ = False` is in effect, including inheritance resolvable within the module.

    pytest reads the attribute on the class object (`safe_getattr`); if a base class opts out and the
    subclass does not override it, the subclass is likewise not collected.
    Collection resumes when a subclass explicitly writes `__test__ = True` back, so take the first
    explicit value along the inheritance chain rather than just checking whether one exists.

    With multiple inheritance, take the first explicit value depth-first without solving C3 MRO: when two
    branches give opposite values it may opt out one time too many; the direction is under-reporting,
    the same direction as the other criteria in this section.
    """
    # `TestFoo.__test__ = ...` outside the class body executes after the class definition and overrides the value inside the class body.
    overrides = collection_overrides(tree.body)
    own = {name: _merge_flags(collection_flag(node.body) for node in nodes) for name, nodes in by_name.items()}

    def flag_of(name: str, seen: frozenset[str]) -> bool | None:
        override = overrides.get(name)
        if override is not None:
            return override
        flag = own.get(name)
        if flag is not None or name not in by_name or name in seen:
            return flag
        for base in (b for node in by_name[name] for b in base_names(node)):
            inherited = flag_of(base, seen | {name})
            if inherited is not None:
                return inherited
        return None

    return frozenset(name for name in by_name if flag_of(name, frozenset()) is False)


def _merge_flags(flags: Iterable[bool | None]) -> bool | None:
    """Merge of values for same-named classes: opt out if any opts out, otherwise take the explicitly written value."""
    seen = [flag for flag in flags if flag is not None]
    if not seen:
        return None
    return all(seen)


def is_collected_test_class(node: ast.ClassDef, scope: CollectionScope) -> bool:
    """pytest collects cases from `Test*` classes and from subclasses of unittest case classes.

    The same criteria as `is_collected_test_module`, one level down: methods starting with `test` on
    support classes (fakes, client wrappers) are ordinary APIs; treating them as cases by name would
    inflate the class 1 count and misreport the gate.

    The two branches cannot be merged: unittest case classes are not bound by name or constructor, and
    collection is done by unittest itself; whereas when a `Test*` class has an explicit `__init__` or
    `__new__`, pytest refuses to collect it and emits only one collection-time warning.
    The name rule is also not inherited: `class Sub(TestHelpers)` is not collected just because its base
    class is named `Test*`.
    Abstract classes are not collected in either branch: they cannot be instantiated, so collecting them
    would be pointless.

    Both constructors and abstractness are taken by inheritance: pytest looks up `getattr(obj, ...)`, so a
    `__new__` inherited from a support base class also makes `hasnew` true.
    """
    if node.name in scope.opted_out_classes or node.name in scope.abstract_classes:
        return False
    if node.name in scope.unittest_cases:
        return True
    return fnmatch(node.name, COLLECTED_TEST_CLASS_GLOB) and node.name not in scope.ctor_classes


def is_fixture(dec: ast.expr) -> bool:
    target = dec.func if isinstance(dec, ast.Call) else dec
    name = dotted(target)
    return bool(name) and name.split(".")[-1] == "fixture"


def is_test_function(
    node: ast.stmt, overrides: Mapping[str, bool] = MappingProxyType({})
) -> TypeGuard[ast.FunctionDef | ast.AsyncFunctionDef]:
    """pytest collects case functions by the `test` prefix; a same-named function decorated with `@pytest.fixture` is registered as a fixture and not collected.

    `overrides` holds the values given by `test_x.__test__ = ...` in the enclosing scope. Only the
    opt-out direction is honored: writing `True` merely cancels the opt-out and does not bring names
    without the `test` prefix into collection; that opt-in (`isnosetest`) is a direction that adds to the
    report, and the unittest branch goes through `TestLoader`, which recognizes only the prefix, so its
    semantics differ from here.
    """
    if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) or not node.name.startswith("test"):
        return False
    if overrides.get(node.name) is False:
        return False
    return not any(is_fixture(d) for d in node.decorator_list)


def _assign_targets(stmt: ast.stmt) -> list[ast.expr]:
    if isinstance(stmt, ast.Assign):
        return stmt.targets
    if isinstance(stmt, ast.AnnAssign):
        return [stmt.target]
    return []


def collection_flag(body: list[ast.stmt]) -> bool | None:
    """Explicit value of `__test__` in a scope body; `None` if not written or not a boolean literal."""
    flag: bool | None = None
    for stmt in body:
        if not any(isinstance(t, ast.Name) and t.id == "__test__" for t in _assign_targets(stmt)):
            continue
        value = getattr(stmt, "value", None)
        if isinstance(value, ast.Constant) and isinstance(value.value, bool):
            flag = value.value
    return flag


def opts_out_of_collection(body: list[ast.stmt]) -> bool:
    """`__test__ = False`: pytest's explicit opt-out-of-collection marker, read the same way for modules and classes.

    This is the standard escape hatch when a support module / support class is hit by the gate by
    mistake and must be honored; otherwise the misreported person has no way out.
    """
    return collection_flag(body) is False


def collection_overrides(body: list[ast.stmt]) -> dict[str, bool]:
    """Value of `X.__test__ = <bool>` for name X in a scope body, taking the last one in source order.

    This is the only way to opt out for functions and methods: a function body has no namespace like a
    class body in which to put `__test__`. pytest reads the final value of the attribute at collection
    time, so turning it off and then on (`test_x.__test__ = False` followed by `= True`) is collected
    as usual.
    """
    out: dict[str, bool] = {}
    for stmt in body:
        value = getattr(stmt, "value", None)
        if not isinstance(value, ast.Constant) or not isinstance(value.value, bool):
            continue
        for target in _assign_targets(stmt):
            if isinstance(target, ast.Attribute) and target.attr == "__test__" and isinstance(target.value, ast.Name):
                out[target.value.id] = value.value
    return out


def _declares_ctor(node: ast.ClassDef) -> bool:
    return any(
        isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name in ("__init__", "__new__")
        for stmt in node.body
    )


ABSTRACT_DECORATORS = ("abstractmethod", "abstractproperty")


def resolve_abstract_classes(by_name: dict[str, list[ast.ClassDef]]) -> frozenset[str]:
    """Static approximation of `inspect.isabstract`: stands on ABCMeta and the class body itself leaves unimplemented abstract members.

    The metaclass is inherited along the chain, so ABC qualification is resolved with the inheritance
    closure: a newly written `@abstractmethod` in `class Sub(TestContract)` also makes
    `__abstractmethods__` non-empty. Only declarations in the class body itself count; the case where
    abstract members are declared by a base class and not implemented by this class cannot be resolved
    statically and is treated as collectable, in the same direction as the other collection criteria.

    A class that has only `@abstractmethod` but does not stand on ABCMeta does not count:
    `__abstractmethods__` is filled by ABCMeta, an ordinary class can still be instantiated, and pytest
    collects it as usual.
    """
    on_abc = _inherited(by_name, {name for name, nodes in by_name.items() if any(_declares_abc_root(n) for n in nodes)})
    return frozenset(name for name in on_abc if name in by_name and any(_declares_abstract(n) for n in by_name[name]))


def _declares_abc_root(node: ast.ClassDef) -> bool:
    return any((dotted(base) or "").split(".")[-1] == "ABC" for base in node.bases) or any(
        kw.arg == "metaclass" and (dotted(kw.value) or "").split(".")[-1] == "ABCMeta" for kw in node.keywords
    )


def _declares_abstract(node: ast.ClassDef) -> bool:
    return any(
        isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any((dotted(dec) or "").split(".")[-1] in ABSTRACT_DECORATORS for dec in stmt.decorator_list)
        for stmt in node.body
    )


TIER_MARKS = ("unit", "integration", "e2e")

# Top-level package of production code -> source directory relative to the repo root. Workspace subpackages use a src layout, so the source is not directly under the repo root.
PRODUCTION_PACKAGES: Mapping[str, str] = {
    "lib": ".",
    "server": ".",
    "arcreel_market_core": "packages/arcreel-market-core/src",
    "arcreel_catalog_core": "packages/arcreel-catalog-core/src",
}
PRODUCTION_PREFIXES = tuple(f"{name}." for name in PRODUCTION_PACKAGES)

# Backend test directories scanned by default: besides the main repo's `tests/`, each workspace subpackage has its own test directory.
DEFAULT_TESTS_DIRS = ("tests", "packages/arcreel-market-core/tests", "packages/arcreel-catalog-core/tests")


def tier_from_path(path: Path, tests_dir: Path) -> str | None:
    """The tier marker is the first directory name under `tests/unit|integration|e2e/`.

    This marker is injected by `tests/conftest.py` at collection time based on the path and is never
    written as a decorator, so it can only be recovered from the path; scanning decorators never finds it.
    """
    try:
        rel = path.relative_to(tests_dir)
    except ValueError:
        return None
    head = rel.parts[0] if rel.parts else ""
    return head if head in TIER_MARKS else None


def _is_empty_container(node: ast.expr) -> bool:
    if isinstance(node, ast.List) and not node.elts:
        return True
    if isinstance(node, ast.Dict) and not node.keys:
        return True
    if isinstance(node, ast.Call):
        name = call_name(node)
        return name in {"list", "dict", "set"} and not node.args
    return False


def alias_map_from(node: ast.AST) -> dict[str, str]:
    """Collect the import alias -> dotted module mapping in an AST subtree."""
    out: dict[str, str] = {}
    for sub in ast.walk(node):
        if isinstance(sub, ast.Import):
            for alias in sub.names:
                if alias.asname:
                    out[alias.asname] = alias.name
                else:
                    out[alias.name.split(".")[0]] = alias.name.split(".")[0]
        elif isinstance(sub, ast.ImportFrom) and sub.module and sub.level == 0:
            # The module of a relative import is not a top-level dotted path, so the absolute module name cannot be recovered.
            for alias in sub.names:
                out[alias.asname or alias.name] = f"{sub.module}.{alias.name}"
    return out


class AliasIndex:
    """Restore the imports of a test file as an alias -> dotted module mapping (module-level view)."""

    def __init__(self, tree: ast.Module) -> None:
        self.alias_to_module: dict[str, str] = alias_map_from(tree)
        self.imported_modules: set[str] = set()
        self.import_counter: Counter[str] = Counter()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.imported_modules.add(alias.name)
                    if alias.name.startswith(PRODUCTION_PREFIXES):
                        self.import_counter[alias.name] += 1
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                self.imported_modules.add(node.module)
                if node.module.split(".")[0] in PRODUCTION_PACKAGES:
                    for alias in node.names:
                        # `from lib.x import y`: y may be a submodule or a symbol, so register both.
                        self.import_counter[f"{node.module}.{alias.name}"] += 1

    def resolve(self, name: str, overrides: dict[str, str] | None = None) -> str:
        head, _, rest = name.partition(".")
        base = (overrides or {}).get(head) or self.alias_to_module.get(head)
        if base is None:
            return name
        return f"{base}.{rest}" if rest else base

    def module_under_test(self, path: Path, is_module: Callable[[str], bool]) -> str | None:
        """Heuristic for the module under test: strip the `test_` prefix from the test file name and prefix-match
        it against the last segment of the `lib.` / `server.` modules imported in the file, taking the longest
        match; with no match, take the `lib.` / `server.` module imported most often. Candidates are first
        filtered by whether a same-named module file exists on disk, to drop symbol imports.
        """
        stem = path.stem
        if stem.startswith("test_"):
            stem = stem[5:]
        pool = {m for m in self.imported_modules if m.startswith(PRODUCTION_PREFIXES)}
        pool |= {m for m in self.import_counter if m.startswith(PRODUCTION_PREFIXES)}
        # Must iterate in sorted order: with tied lengths, an unstable iteration order would make the "module under test" jitter between runs.
        candidates = sorted(m for m in pool if is_module(m))
        best: str | None = None
        best_len = 0
        for mod in candidates:
            last = mod.split(".")[-1]
            if not last:
                continue
            if (stem == last or stem.startswith(last + "_") or last.startswith(stem)) and len(last) > best_len:
                best, best_len = mod, len(last)
        if best:
            return best
        for module, _count in self.import_counter.most_common():
            if is_module(module):
                return module
        return None


class TestFunctionAnalyzer:
    """Identify test-double bindings within a single test function body and classify assertions."""

    def __init__(
        self, func: ast.FunctionDef | ast.AsyncFunctionDef, pytest_asserts: PytestAssertNames | None = None
    ) -> None:
        self.func = func
        self.pytest_asserts = pytest_asserts or PytestAssertNames(set(), {})
        self.doubles: set[str] = set()
        self.recorders: set[str] = set()
        self._collect_doubles()

    def _collect_doubles(self) -> None:
        injected = 0
        for dec in self.func.decorator_list:
            if isinstance(dec, ast.Call) and is_patch_call(dec) and not any(kw.arg == "new" for kw in dec.keywords):
                injected += 1
        args = [a.arg for a in self.func.args.args if a.arg not in {"self", "cls"}]
        # patch 装饰器自下而上注入到 self 之后的位置参数
        self.doubles.update(args[:injected])

        for node in ast.walk(self.func):
            if isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if (
                        isinstance(item.context_expr, ast.Call)
                        and is_patch_call(item.context_expr)
                        and isinstance(item.optional_vars, ast.Name)
                    ):
                        self.doubles.add(item.optional_vars.id)
            elif isinstance(node, ast.Assign):
                self._collect_from_assign(node)

        self._collect_recorders()

    def _collect_from_assign(self, node: ast.Assign) -> None:
        targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if not targets:
            return
        value = node.value
        if isinstance(value, ast.Call):
            if is_mock_factory_call(value) or is_patch_call(value):
                self.doubles.update(targets)
                return
            fname = call_name(value)
            if fname and fname.endswith(".start") and fname.split(".")[0] in self.doubles:
                self.doubles.update(targets)
                return
        if isinstance(value, ast.Attribute):
            base = dotted(value)
            if base and base.split(".")[0] in self.doubles:
                self.doubles.update(targets)

    def _collect_recorders(self) -> None:
        """Call-record containers injected by monkeypatch / patch: `x = []` in the function body that is
        appended to / added to / subscript-assigned inside a nested lambda / def, and the function really did
        inject a test double.
        """
        containers = {
            t.id
            for node in ast.walk(self.func)
            if isinstance(node, ast.Assign)
            for t in node.targets
            if isinstance(t, ast.Name) and _is_empty_container(node.value)
        }
        if not containers:
            return
        has_injection = any(
            isinstance(node, ast.Call) and (is_patch_call(node) or (call_name(node) or "").endswith(".setattr"))
            for node in ast.walk(self.func)
        )
        if not has_injection:
            return
        for node in ast.walk(self.func):
            if node is self.func or not isinstance(node, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for inner in ast.walk(node):
                if isinstance(inner, ast.Call):
                    recv = dotted(inner.func)
                    if recv and "." in recv:
                        root, attr = recv.split(".")[0], recv.split(".")[-1]
                        if root in containers and attr in {"append", "add", "extend", "update", "setdefault"}:
                            self.recorders.add(root)
                elif isinstance(inner, ast.Subscript) and isinstance(inner.ctx, ast.Store):
                    if isinstance(inner.value, ast.Name) and inner.value.id in containers:
                        self.recorders.add(inner.value.id)
                elif (
                    isinstance(inner, ast.AugAssign)
                    and isinstance(inner.target, ast.Name)
                    and inner.target.id in containers
                ):
                    self.recorders.add(inner.target.id)

    def classify(self) -> tuple[int, int, list[str], list[str]]:
        """Return (test-double assertion count, substantive assertion count, test-double assertion evidence, test-double subjects asserted on)."""
        double_hits = 0
        real_hits = 0
        evidence: list[str] = []
        subjects: set[str] = set()
        double_names = self.doubles | self.recorders

        for node in ast.walk(self.func):
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                fname = dotted(node.value.func)
                if fname:
                    last = fname.split(".")[-1]
                    if last in DOUBLE_ASSERT_METHODS:
                        double_hits += 1
                        subjects.add(fname.rsplit(".", 1)[0])
                        if len(evidence) < 3:
                            evidence.append(f"L{node.lineno} {fname}(...)")
                        continue
                    if last.startswith(ASSERT_HELPER_PREFIXES) or self._is_functional_assert(fname, node.value):
                        real_hits += 1
                        continue
            elif isinstance(node, ast.Assert):
                kind = self._classify_assert(node, double_names, subjects)
                if kind == "double":
                    double_hits += 1
                    if len(evidence) < 3:
                        evidence.append(f"L{node.lineno} assert")
                elif kind == "real":
                    real_hits += 1
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    ctx = item.context_expr
                    if isinstance(ctx, ast.Call):
                        cname = dotted(ctx.func) or ""
                        if self.pytest_asserts.canonical(cname) in CALLABLE_ASSERT_CALLS:
                            real_hits += 1
        return double_hits, real_hits, evidence, sorted(subjects)

    def _classify_assert(self, node: ast.Assert, double_names: set[str], subjects: set[str]) -> str:
        owners = self._record_attr_owners(node.test, double_names)
        called = {(dotted(n.func) or "").split(".")[-1] for n in ast.walk(node.test) if isinstance(n, ast.Call)}
        if owners or called & DOUBLE_ASSERT_METHODS:
            subjects.update(owners)
            return "double"
        roots = {n.id for n in ast.walk(node.test) if isinstance(n, ast.Name)} - BUILTIN_NAMES
        if not roots:
            return "trivial"
        if roots <= double_names:
            subjects.update(roots)
            return "double"
        return "real"

    def _is_functional_assert(self, fname: str, call: ast.Call) -> bool:
        """pytest's non-`with` form of assertions: `pytest.raises(Exc, fn, ...)` and `pytest.fail(...)`.

        Recognizing `raises` / `warns` only as context managers would miss the functional form;
        `pytest.fail` used as a sentinel (`except X: pytest.fail(...)`) is often the only assertion of a case.
        Once the gate is must-pass, these two legitimate forms would be turned red by NO-ASSERTION.

        The decision must be by receiver rather than only the last segment of the method name:
        `worker.fail("network")` is not an assertion, and recognizing by name alone would give the gate a
        hole that can be bypassed by renaming a method. `raises` / `warns` additionally require a callable
        argument; a bare call with a single argument is invalid usage and is not counted.
        """
        canonical = self.pytest_asserts.canonical(fname)
        if canonical is None:
            return False
        if canonical in FAIL_ASSERT_CALLS:
            return True
        return canonical in CALLABLE_ASSERT_CALLS and len(call.args) >= 2

    def _record_attr_owners(self, test: ast.expr, double_names: set[str]) -> set[str]:
        """Owners of test-double record attributes, taking only those whose owner is indeed a test double.

        `called` / `call_count` are also legitimate attribute names on domain objects; classifying by
        attribute name alone would judge a real assertion like `assert result.called` as a test-double
        assertion; after `--check` is promoted to a must-pass gate, such misjudgments would turn legitimate
        cases red directly. When the owner cannot be resolved (e.g. `Foo(called=True).called`), treat it as
        not a test double and fall back to the name rule.
        """
        owners: set[str] = set()
        for sub in ast.walk(test):
            if not isinstance(sub, ast.Attribute):
                continue
            if sub.attr not in DOUBLE_ATTRS and sub.attr not in DOUBLE_ASSERT_METHODS:
                continue
            owner = dotted(sub.value)
            if owner and owner.split(".")[0] in double_names:
                owners.add(owner)
        return owners


def classify_motive(target: str) -> str:
    override = MOTIVE_OVERRIDES.get(target)
    if override:
        return override
    symbol = target.split(".")[-1]
    if TIMING_RE.search(symbol):
        return MOTIVE_TIMING
    if IO_RE.search(symbol):
        return MOTIVE_IO
    if any(hint in target for hint in IO_MODULE_HINTS):
        return MOTIVE_IO
    return MOTIVE_LOGIC


def is_private_target(target: str) -> bool:
    if not target.startswith(PRODUCTION_PREFIXES):
        return False
    return any(seg.startswith("_") and not seg.startswith("__") for seg in target.split(".")[1:])


def target_module_prefix(target: str, known_modules: set[str]) -> str:
    """Take the longest prefix of a dotted target that is known to be a module; otherwise fall back to "drop the last segment"."""
    parts = target.split(".")
    for cut in range(len(parts) - 1, 0, -1):
        prefix = ".".join(parts[:cut])
        if prefix in known_modules:
            return prefix
    return ".".join(parts[:-1])


class ProductionIndex:
    """Using the `lib/` `server/` source, determine which module a patch target falls in and whether the
    symbol is defined by the module itself or is a reference imported from elsewhere. Telling the two
    apart is the key: `patch("module-under-test.own-symbol")` hollows out the implementation under test,
    while `patch("module-under-test.collaborator")` just swaps the implementation at an existing import
    boundary.
    """

    ORIGIN_DEFINED = "defined"
    ORIGIN_IMPORTED = "imported"
    ORIGIN_UNKNOWN = "unknown"

    def __init__(self, root: Path) -> None:
        self.root = root
        self._cache: dict[str, tuple[dict[str, str], dict[str, set[str]]] | None] = {}

    def is_module(self, dotted_name: str) -> bool:
        return self._module_file(dotted_name) is not None

    def _module_file(self, module: str) -> Path | None:
        rel = module.replace(".", "/")
        base = self.root / PRODUCTION_PACKAGES.get(module.split(".")[0], ".")
        for candidate in (base / f"{rel}.py", base / rel / "__init__.py"):
            if candidate.is_file():
                return candidate
        return None

    def _load(self, module: str) -> tuple[dict[str, str], dict[str, set[str]]] | None:
        """Return (top-level name -> defined/imported, class name -> member set)."""
        if module in self._cache:
            return self._cache[module]
        path = self._module_file(module)
        result: tuple[dict[str, str], dict[str, set[str]]] | None = None
        if path is not None:
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):  # pragma: no cover
                tree = None
            if tree is not None:
                names: dict[str, str] = {}
                classes: dict[str, set[str]] = {}
                for node in tree.body:
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        names[node.name] = self.ORIGIN_DEFINED
                    elif isinstance(node, ast.ClassDef):
                        names[node.name] = self.ORIGIN_DEFINED
                        members: set[str] = set()
                        for item in node.body:
                            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                members.add(item.name)
                            elif isinstance(item, ast.Assign):
                                members.update(t.id for t in item.targets if isinstance(t, ast.Name))
                            elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                                members.add(item.target.id)
                        classes[node.name] = members
                    elif isinstance(node, ast.Assign):
                        names.update({t.id: self.ORIGIN_DEFINED for t in node.targets if isinstance(t, ast.Name)})
                    elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                        names[node.target.id] = self.ORIGIN_DEFINED
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            names[alias.asname or alias.name.split(".")[0]] = self.ORIGIN_IMPORTED
                    elif isinstance(node, ast.ImportFrom):
                        for alias in node.names:
                            names[alias.asname or alias.name] = self.ORIGIN_IMPORTED
                result = (names, classes)
        self._cache[module] = result
        return result

    def split(self, target: str) -> tuple[str | None, str]:
        """Split a dotted target into (module, symbol path within the module). Take the longest module prefix that exists on disk."""
        parts = target.split(".")
        for cut in range(len(parts) - 1, 0, -1):
            module = ".".join(parts[:cut])
            if self._module_file(module) is not None:
                return module, ".".join(parts[cut:])
        return None, target

    def origin(self, target: str) -> str:
        module, symbol = self.split(target)
        if module is None or not symbol:
            return self.ORIGIN_UNKNOWN
        loaded = self._load(module)
        if loaded is None:
            return self.ORIGIN_UNKNOWN
        names, classes = loaded
        head, _, rest = symbol.partition(".")
        kind = names.get(head)
        if kind is None:
            return self.ORIGIN_UNKNOWN
        if kind == self.ORIGIN_IMPORTED:
            return self.ORIGIN_IMPORTED
        if not rest:
            return self.ORIGIN_DEFINED
        members = classes.get(head)
        if members is None:
            return self.ORIGIN_UNKNOWN
        return self.ORIGIN_DEFINED if rest.split(".")[0] in members else self.ORIGIN_UNKNOWN


class FileScanner:
    def __init__(self, path: Path, root: Path, tests_dir: Path, prod: ProductionIndex) -> None:
        self.path = path
        self.prod = prod
        self.rel = str(path.relative_to(root))
        self.tree = ast.parse(path.read_text(encoding="utf-8"))
        self.aliases = AliasIndex(self.tree)
        self.collection = resolve_collection_scope(self.tree)
        self.pytest_asserts = resolve_pytest_asserts(self.tree)
        self.mut = self.aliases.module_under_test(path, prod.is_module)
        tier = tier_from_path(path, tests_dir)
        self.module_marks = ([tier] if tier else []) + self._module_marks()
        self.stat = FileStat(path=self.rel)
        self.double_only: list[DoubleOnlyTest] = []
        self.no_assertion: list[NoAssertionTest] = []
        self.patches: list[PatchSite] = []
        self.monkeypatch_aliases = monkeypatch_context_aliases(self.tree)

    def _module_marks(self) -> list[str]:
        out: list[str] = []
        for node in self.tree.body:
            if not isinstance(node, ast.Assign):
                continue
            if not any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets):
                continue
            values = list(node.value.elts) if isinstance(node.value, (ast.List, ast.Tuple)) else [node.value]
            for v in values:
                name = dotted(v.func) if isinstance(v, ast.Call) else dotted(v)
                if not name:
                    continue
                parts = name.split(".")
                if "mark" in parts:
                    idx = parts.index("mark")
                    if idx + 1 < len(parts):
                        out.append(parts[idx + 1])
        return out

    def scan(self) -> None:
        if is_collected_test_module(self.path, self.tree):
            self._scan_scope(self.tree.body, [], None)
        self._scan_patch_sites()

    def _scan_scope(self, body: list[ast.stmt], class_marks: list[str], class_name: str | None) -> None:
        overrides = collection_overrides(body)
        for node in body:
            if isinstance(node, ast.ClassDef):
                if is_collected_test_class(node, self.collection):
                    self._scan_scope(node.body, class_marks + marks_of(node.decorator_list), node.name)
            elif is_test_function(node, overrides):
                self._analyze_test(node, class_marks, class_name)

    def _analyze_test(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        class_marks: list[str],
        class_name: str | None,
    ) -> None:
        self.stat.test_funcs += 1
        marks = sorted(set(self.module_marks + class_marks + marks_of(node.decorator_list)))
        double_hits, real_hits, evidence, subjects = TestFunctionAnalyzer(node, self.pytest_asserts).classify()
        qual = f"{class_name}::{node.name}" if class_name else node.name
        if double_hits == 0 and real_hits == 0:
            self.stat.no_assertion += 1
            self.no_assertion.append(NoAssertionTest(path=self.rel, line=node.lineno, func=qual, marks=marks))
        elif real_hits == 0:
            self.stat.double_only += 1
            self.double_only.append(
                DoubleOnlyTest(
                    path=self.rel,
                    line=node.lineno,
                    func=qual,
                    marks=marks,
                    double_assertions=double_hits,
                    evidence=evidence,
                    subjects=subjects,
                )
            )

    def _enclosing_map(self) -> dict[int, tuple[str, list[str], dict[str, str]]]:
        """Line number -> (qualified name of the enclosing function, effective marks, import-alias overrides within that function).
        A local import inside a function such as `from x import y as mod` must override a module-level alias
        of the same name; otherwise a `mod` rebound repeatedly in the same file would be resolved to the
        module of the last import.
        """
        out: dict[int, tuple[str, list[str], dict[str, str]]] = {}

        def walk(body: list[ast.stmt], class_marks: list[str], class_name: str | None) -> None:
            for node in body:
                if isinstance(node, ast.ClassDef):
                    walk(node.body, class_marks + marks_of(node.decorator_list), node.name)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    marks = sorted(set(self.module_marks + class_marks + marks_of(node.decorator_list)))
                    qual = f"{class_name}::{node.name}" if class_name else node.name
                    local = alias_map_from(node)
                    end = node.end_lineno or node.lineno
                    # Start at the decorator line: `@patch(...)` is written above the def and would fall outside the function range and be attributed to <module>.
                    start = min([node.lineno] + [d.lineno for d in node.decorator_list])
                    for line in range(start, end + 1):
                        out.setdefault(line, (qual, marks, local))
                    walk(node.body, class_marks, class_name)

        walk(self.tree.body, [], None)
        return out

    def _scan_patch_sites(self) -> None:
        enclosing = self._enclosing_map()
        known = self.aliases.imported_modules
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Call):
                continue
            target, kind = self._patch_target(node)
            if target is None or kind is None:
                continue
            func, marks, local_aliases = enclosing.get(node.lineno, ("<module>", self.module_marks, {}))
            resolved = self.aliases.resolve(target, local_aliases)
            head = target.partition(".")[0]
            literal = bool(node.args) and const_str(node.args[0]) is not None
            import_rooted = literal or head in local_aliases or head in self.aliases.alias_to_module
            private = is_private_target(resolved)
            module, _symbol = self.prod.split(resolved)
            if module is None:
                module = target_module_prefix(resolved, known) or None
            hits_mut = bool(self.mut) and (module == self.mut or resolved.startswith(f"{self.mut}."))
            site = PatchSite(
                path=self.rel,
                line=node.lineno,
                func=func,
                marks=marks,
                target=resolved,
                kind=kind,
                private=private,
                module=module,
                symbol_origin=self.prod.origin(resolved),
                module_under_test=self.mut,
                hits_module_under_test=hits_mut,
                motive=classify_motive(resolved),
                import_rooted=import_rooted,
            )
            self.patches.append(site)
            if private:
                self.stat.private_patches += 1
            elif "integration" in marks and hits_mut and site.symbol_origin == ProductionIndex.ORIGIN_DEFINED:
                self.stat.integration_self_patches += 1

    def _patch_target(self, node: ast.Call) -> tuple[str | None, str | None]:
        name = call_name(node)
        if name is None:
            return None, None
        if is_patch_object_call(node):
            if len(node.args) >= 2:
                base = dotted(node.args[0])
                attr = const_str(node.args[1])
                if base and attr:
                    return f"{base}.{attr}", "patch.object"
            return None, None
        if is_patch_call(node):
            literal = const_str(node.args[0]) if node.args else None
            return (literal, "patch") if literal else (None, None)
        receiver, _, method = name.rpartition(".")
        in_alias_block = any(start <= node.lineno <= end for start, end in self.monkeypatch_aliases.get(receiver, ()))
        if method in MONKEYPATCH_SETTERS and ("monkeypatch" in receiver or in_alias_block):
            if not node.args:
                return None, None
            literal = const_str(node.args[0])
            if literal:
                return literal, "monkeypatch.setattr"
            base = dotted(node.args[0])
            attr = const_str(node.args[1]) if len(node.args) >= 2 else None
            if base and attr:
                return f"{base}.{attr}", "monkeypatch.setattr"
        return None, None


DUPLICATE_FIXTURE_THRESHOLD = 3


@dataclass
class StructureFinding:
    rule: str
    path: str
    line: int
    detail: str
    guidance: str


def module_level_fixtures(tree: ast.Module) -> list[tuple[str, int]]:
    """Fixture definitions at module top level (name, lineno).

    `@pytest.fixture(name="x")` is judged by name=; fixtures inside classes are not counted.
    """
    out: list[tuple[str, int]] = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for dec in node.decorator_list:
            if not is_fixture(dec):
                continue
            fixture_name = node.name
            if isinstance(dec, ast.Call):
                for kw in dec.keywords:
                    if kw.arg == "name":
                        literal = const_str(kw.value)
                        if literal:
                            fixture_name = literal
            out.append((fixture_name, node.lineno))
            break
    return out


def conftest_import_lines(tree: ast.Module) -> list[tuple[int, str]]:
    """Statements that import into conftest (lineno, module name)."""
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.extend((node.lineno, alias.name) for alias in node.names if alias.name.split(".")[-1] == "conftest")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module.split(".")[-1] == "conftest":
                out.append((node.lineno, module))
                continue
            out.extend(
                (node.lineno, f"{module}.conftest" if module else "conftest")
                for alias in node.names
                if alias.name == "conftest"
            )
    return out


def scan_shared_facilities(root: Path, parsed: list[tuple[Path, ast.Module]]) -> list[StructureFinding]:
    """Scan for structural violations among the three roles of shared infrastructure.

    The effective scope of a conftest is judged by directory ancestry: the fixtures of
    `tests/unit/lib/conftest.py` apply to `tests/unit/lib/**`, and a test file with the same name as a
    fixture of its ancestor conftest constitutes an override.

    `parsed` is supplied by the main loop and is all successfully parsed files under `tests/` with their
    ASTs; the rules of this class need to look at the whole directory tree, and traversing again would be a
    second full parse.
    """
    conftest_fixtures: dict[Path, dict[str, int]] = {}
    test_fixtures: dict[Path, list[tuple[str, int]]] = {}
    findings: list[StructureFinding] = []

    for path, tree in sorted(parsed, key=lambda item: item[0]):
        rel = path.relative_to(root).as_posix()
        fixtures = module_level_fixtures(tree)
        for lineno, module in conftest_import_lines(tree):
            findings.append(
                StructureFinding(
                    "CONFTEST-IMPORT",
                    rel,
                    lineno,
                    f"imports {module}",
                    "conftest holds only fixtures and collection-time hooks, and conftests do not import each other; "
                    "move the imported helper to tests/fakes.py, tests/factories.py or a topic shared module",
                )
            )
        if path.name == "conftest.py":
            conftest_fixtures[path.parent] = dict(fixtures)
            continue
        test_fixtures[path] = fixtures

    def ancestor_conftests(path: Path) -> list[Path]:
        return [d for d in conftest_fixtures if d == path.parent or d in path.parents]

    for path, fixtures in sorted(test_fixtures.items()):
        rel = path.relative_to(root).as_posix()
        for name, line in fixtures:
            for conftest_dir in sorted(ancestor_conftests(path), key=lambda d: len(d.parts), reverse=True):
                if name in conftest_fixtures[conftest_dir]:
                    owner = (conftest_dir / "conftest.py").relative_to(root).as_posix()
                    findings.append(
                        StructureFinding(
                            "FIXTURE-OVERRIDE",
                            rel,
                            line,
                            f"fixture `{name}` has the same name as one in {owner}",
                            "Reuse the conftest fixture; if the meaning really differs, use a different name",
                        )
                    )
                    break

    for conftest_dir, fixtures in sorted(conftest_fixtures.items()):
        rel = (conftest_dir / "conftest.py").relative_to(root).as_posix()
        ancestors = [d for d in conftest_fixtures if d in conftest_dir.parents]
        for name, line in sorted(fixtures.items()):
            for other in sorted(ancestors, key=lambda d: len(d.parts), reverse=True):
                if name in conftest_fixtures[other]:
                    owner = (other / "conftest.py").relative_to(root).as_posix()
                    findings.append(
                        StructureFinding(
                            "CONFTEST-SHADOW",
                            rel,
                            line,
                            f"fixture `{name}` has the same name as one in ancestor {owner}",
                            "A local conftest must not reuse the name of an ancestor conftest's fixture",
                        )
                    )
                    break

    by_name: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for path, fixtures in sorted(test_fixtures.items()):
        rel = path.relative_to(root).as_posix()
        for name, line in fixtures:
            by_name[name].append((rel, line))
    for name, sites in sorted(by_name.items()):
        files = {rel for rel, _ in sites}
        if len(files) < DUPLICATE_FIXTURE_THRESHOLD:
            continue
        for rel, line in sites:
            findings.append(
                StructureFinding(
                    "FIXTURE-DUP",
                    rel,
                    line,
                    f"fixture `{name}` is defined again in {len(files)} test files",
                    "If it is the same thing, move it up to conftest; different things that happen to share a name get distinct names",
                )
            )

    return sorted(findings, key=lambda f: (f.rule, f.path, f.line))


PATCH_SPREAD_THRESHOLD = 3
PATCH_SPREAD_KINDS = {"patch", "patch.object", "monkeypatch.setattr"}
# Targets replaced file by file at filesystem boundaries: the failure or probe shape injected differs in every case, and folding them into a shared test double would only be a pass-through layer.
# The value states the exemption reason; before adding an entry, first confirm that a shared helper or seam really cannot be extracted.
PATCH_SPREAD_ALLOWED: Mapping[str, str] = {
    "pathlib.Path.mkdir": "mkdir failure injection (disk full, permissions) and concurrency barriers; each case has a different trigger path and failure shape",
    "pathlib.Path.open": "read counting, lock-file open gates, chunked read probes; each case observes different behaviour",
    "pathlib.Path.read_bytes": "read counting, thread-offload blocking gates, permission failures and interleaved pauses; each case observes different behaviour",
    "pathlib.Path.unlink": "delete failure injection (device busy, file in use, permissions) and lock-held probes; each case has different failure conditions",
}


def scan_patch_spread(patches: Sequence[PatchSite]) -> list[StructureFinding]:
    """The same `patch` / `patch.object` / `monkeypatch.setattr` target appears in 3 or more test files: a shared test double or seam is missing.

    Each file reports only the first occurrence of that target. `patch.object` / `monkeypatch.setattr`
    targets rooted at a local object are meaningful only within the file and are not aggregated across
    files; filesystem-boundary targets in `PATCH_SPREAD_ALLOWED` are exempt.
    """
    first_site: dict[str, dict[str, int]] = defaultdict(dict)
    for site in patches:
        if site.kind not in PATCH_SPREAD_KINDS or not site.import_rooted or site.target in PATCH_SPREAD_ALLOWED:
            continue
        lines = first_site[site.target]
        lines[site.path] = min(lines.get(site.path, site.line), site.line)
    findings: list[StructureFinding] = []
    for target, lines in sorted(first_site.items()):
        if len(lines) < PATCH_SPREAD_THRESHOLD:
            continue
        findings.extend(
            StructureFinding(
                "PATCH-SPREAD",
                rel,
                line,
                f"patch target `{target}` appears in {len(lines)} test files",
                "Fold it into a shared helper / fixture in tests/fakes.py or a topic shared module, and have each file use that",
            )
            for rel, line in sorted(lines.items())
        )
    return findings


SHARED_SYMBOL_MODULES = ("tests/fakes.py", "tests/factories.py", "tests/auth_deps.py")
SHARED_SYMBOL_SUPPORT_SUFFIX = "_support.py"
SHARED_SYMBOL_MIN_USERS = 2


def shared_symbol_users(tree: ast.Module, module: str) -> set[str]:
    """Symbol names this file uses from *module*: `from m import x`, and `m.x` after `import m` / `from pkg import m`."""
    package, _, leaf = module.rpartition(".")
    used: set[str] = set()
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module == module:
                used.update(alias.name for alias in node.names)
            elif node.module == package:
                aliases.update(alias.asname or alias.name for alias in node.names if alias.name == leaf)
        elif isinstance(node, ast.Import):
            aliases.update(alias.asname or alias.name for alias in node.names if alias.name == module)
    if aliases:
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and dotted(node.value) in aliases:
                used.add(node.attr)
    return used


def top_level_names(node: ast.stmt) -> list[str]:
    """Names defined by top-level statements: functions, classes, type aliases, and constants assigned to bare names."""
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return [node.name]
    if isinstance(node, ast.TypeAlias):
        return [node.name.id]
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
    return [name for t in targets for name in bound_names(t)]


def bound_names(target: ast.expr) -> list[str]:
    """Names bound by an assignment target: recursively unpack `A, (B, *C)`; `X[k] = ...` and `x.attr = ...` modify an existing object and do not bind a new name."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Starred):
        return bound_names(target.value)
    if isinstance(target, ast.Tuple | ast.List):
        return [name for elt in target.elts for name in bound_names(elt)]
    return []


def scan_shared_symbol_usage(root: Path, parsed: Sequence[tuple[Path, ast.Module]]) -> list[StructureFinding]:
    """Public top-level symbols of `tests/fakes.py`, `tests/factories.py`, `tests/auth_deps.py` and `tests/**/*_support.py` (not starting with `test_`) must be used by 2 or more other test files.

    Move back into the file those used by only one file, rename with an underscore those only used
    internally by the module, and delete those no one uses.
    """
    trees = {path.relative_to(root).as_posix(): tree for path, tree in parsed}
    findings: list[StructureFinding] = []
    support = [
        rel
        for rel in trees
        if rel.startswith("tests/")
        and rel.endswith(SHARED_SYMBOL_SUPPORT_SUFFIX)
        and not Path(rel).name.startswith("test_")
    ]
    for rel in (*SHARED_SYMBOL_MODULES, *sorted(support)):
        tree = trees.get(rel)
        if tree is None:
            continue
        module = rel.removesuffix(".py").replace("/", ".")
        users: dict[str, int] = Counter()
        for other, other_tree in trees.items():
            if other != rel:
                users.update(shared_symbol_users(other_tree, module))
        for node in tree.body:
            for name in top_level_names(node):
                count = users[name]
                if name.startswith("_") or count >= SHARED_SYMBOL_MIN_USERS:
                    continue
                findings.append(
                    StructureFinding(
                        "SHARED-SYMBOL-USAGE",
                        rel,
                        node.lineno,
                        f"public symbol `{name}` is used by only {count} test files",
                        "Move it back into the file if only one file uses it; give it an underscore name if only its module uses it; delete it if nothing uses it",
                    )
                )
    return findings


SPLIT_SUFFIX_RE = re.compile(r"_(more|full|coverage|extra|additional)$")
FILE_LINE_LIMIT = 3000
FRONTEND_TESTS_DIR = "__tests__"
FRONTEND_TEST_MARKER = "test"


def file_stem(path: Path) -> str:
    """Base name after removing the test extension: `Foo.drama.test.tsx` -> `Foo.drama`, `test_x_more.py` -> `test_x_more`.

    The frontend strips only `.test.<ext>`: stripping dot by dot would also eat a semantic topic suffix
    like `ShotDetail.drama`, letting `ShotDetail.drama_more.test.tsx` escape the split-suffix ban.
    """
    name = path.name
    marker = f".{FRONTEND_TEST_MARKER}."
    if marker in name:
        return name.split(marker, 1)[0]
    return Path(name).stem


def scan_file_shape(root: Path, paths: list[Path]) -> list[StructureFinding]:
    """Ban on split naming suffixes and the 3000-line per-file circuit breaker. Backend and frontend test files share the same judgment.

    The suffix is anchored at the end of the base name, so file names that merely contain the substring,
    such as `test_usage_extraction.py`, do not hit.
    """
    findings: list[StructureFinding] = []
    for path in sorted(paths):
        rel = path.relative_to(root).as_posix()
        stem = file_stem(path)
        match = SPLIT_SUFFIX_RE.search(stem)
        if match:
            findings.append(
                StructureFinding(
                    "NAME-SPLIT",
                    rel,
                    1,
                    f"file name has a split suffix `_{match.group(1)}`",
                    "Rename with a meaningful topic suffix for the behaviour area, or merge it back into the main file",
                )
            )
        lines = len(path.read_text(encoding="utf-8").splitlines())
        if lines > FILE_LINE_LIMIT:
            findings.append(
                StructureFinding(
                    "SIZE-LIMIT",
                    rel,
                    lines,
                    f"{lines} lines, over the {FILE_LINE_LIMIT}-line limit per file",
                    "Split into several files by object under test or behaviour area",
                )
            )
    return findings


def frontend_test_files(frontend_src: Path) -> list[Path]:
    marker = f".{FRONTEND_TEST_MARKER}."
    return sorted(p for p in frontend_src.rglob("*") if p.is_file() and marker in p.name)


def scan_frontend_layout(root: Path, paths: list[Path]) -> list[StructureFinding]:
    """Frontend test files sit alongside their source files and do not use a `__tests__/` directory."""
    return [
        StructureFinding(
            "FE-TESTS-DIR",
            path.relative_to(root).as_posix(),
            1,
            f"test file is in a `{FRONTEND_TESTS_DIR}/` directory",
            "Move it out to sit next to its source file",
        )
        for path in sorted(paths)
        if FRONTEND_TESTS_DIR in path.parts
    ]


PARAMETRIZE_NAME = "parametrize"


def strip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    """Drop the first docstring: explanatory text is not behavior, and two cases differing only in docstring are still duplicates."""
    head = body[0] if body else None
    if isinstance(head, ast.Expr) and isinstance(head.value, ast.Constant) and isinstance(head.value.value, str):
        return body[1:]
    return body


def unparse_block(body: list[ast.stmt]) -> str:
    """Normalized text of a statement sequence: `ast.unparse` flattens differences in line breaks, parentheses and quote style."""
    return ast.unparse(ast.Module(body=list(body), type_ignores=[]))


def is_parametrize(dec: ast.expr, aliases: Container[str] = frozenset()) -> bool:
    target = dec.func if isinstance(dec, ast.Call) else dec
    name = dotted(target)
    if not name:
        return False
    return name.split(".")[-1] == PARAMETRIZE_NAME or name in aliases


def parametrize_aliases(tree: ast.Module) -> frozenset[str]:
    """Module-level `_TABLE = pytest.mark.parametrize(...)`: `@_TABLE` is equivalent to writing parametrize directly."""
    out: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and is_parametrize(node.value):
            out.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return frozenset(out)


def param_names(node: ast.FunctionDef | ast.AsyncFunctionDef, *, is_method: bool) -> list[str]:
    """Parameter names: pytest injects fixtures by name, so differing name sets mean different contexts.

    For methods in a class, drop the bound receiver (by position rather than by name, since `self` / `cls`
    are ordinary fixture names at module level).
    Parameters with defaults are not treated by pytest as fixture requests and their values take part in
    execution directly, so they are recorded together with their defaults.
    """
    args = node.args
    positional = [*args.posonlyargs, *args.args]
    defaults = {
        a.arg: ast.unparse(d)
        for a, d in zip(positional[len(positional) - len(args.defaults) :], args.defaults, strict=True)
    }
    defaults.update(
        {a.arg: ast.unparse(d) for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is not None}
    )
    if is_method and positional:
        positional = positional[1:]
    names = [a.arg for a in (*positional, *args.kwonlyargs)]
    if args.vararg:
        names.append(f"*{args.vararg.arg}")
    if args.kwarg:
        names.append(f"**{args.kwarg.arg}")
    return [f"{n}={defaults[n]}" if n in defaults else n for n in names]


def parametrize_argnames(dec: ast.Call) -> list[str] | None:
    """Parameter names of `@parametrize("a,b", ...)` or `(["a", "b"], ...)`. Returns None for non-literals."""
    if not dec.args:
        return None
    literal = const_str(dec.args[0])
    if literal is not None:
        return [part.strip() for part in literal.split(",")]
    node = dec.args[0]
    if not isinstance(node, ast.List | ast.Tuple):
        return None
    names: list[str] = []
    for element in node.elts:
        name = const_str(element)
        if name is None:
            return None
        names.append(name)
    return names or None


def is_literal(node: ast.expr) -> bool:
    """Whether the node is statically evaluable. A negative number is a `UnaryOp` and containers are `List` / `Dict`; neither is a `Constant`."""
    try:
        ast.literal_eval(node)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return False
    return True


def parametrize_rows(dec: ast.Call, arity: int) -> list[list[ast.expr]] | None:
    """Row-by-row literals of the parameter table. `indirect`, `pytest.param(...)` and expression values all return None.

    `indirect` can also be passed positionally (the third positional argument of `parametrize`); then the
    values of the parameter table enter the case only after fixture conversion, which is not equivalent to
    literal substitution. Returning None gives up the judgment: the gate has zero tolerance, so when
    static evaluation is impossible it is better to under-report than to misreport.
    """
    if len(dec.args) > 2 or any(kw.arg == "indirect" for kw in dec.keywords):
        return None
    values = dec.args[1] if len(dec.args) >= 2 else None
    if not isinstance(values, ast.List | ast.Tuple):
        return None
    rows: list[list[ast.expr]] = []
    for element in values.elts:
        if arity == 1:
            if not is_literal(element):
                return None
            rows.append([element])
            continue
        if not isinstance(element, ast.List | ast.Tuple) or len(element.elts) != arity:
            return None
        if not all(is_literal(v) for v in element.elts):
            return None
        rows.append(list(element.elts))
    return rows or None


class ParamSubstituter(ast.NodeTransformer):
    """Replace the parametrized parameter names at read positions with the literals of that row."""

    def __init__(self, values: dict[str, ast.expr]) -> None:
        self.values = values

    def visit_Name(self, node: ast.Name) -> ast.AST:
        replacement = self.values.get(node.id) if isinstance(node.ctx, ast.Load) else None
        if replacement is None:
            return node
        return ast.copy_location(deepcopy(replacement), node)


class ParametrizedBodies(NamedTuple):
    """Form of a parametrized case after row-by-row substitution: substituted text -> values of that row."""

    argnames: list[str]
    by_body: dict[str, tuple[str, ...]]


def rebinds(node: ast.AST, names: set[str]) -> bool:
    """Whether the node rebinds any name in `names`: assignment and for / with targets, lambda and nested
    function parameters, nested def / class names, except and import aliases, match captures,
    global / nonlocal declarations.
    Once a name is shadowed, substitution would pick up the wrong value.
    """
    if isinstance(node, ast.Name):
        return node.id in names and not isinstance(node.ctx, ast.Load)
    if isinstance(node, ast.arg):
        return node.arg in names
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.ExceptHandler):
        return node.name in names
    if isinstance(node, ast.MatchAs | ast.MatchStar):
        return node.name in names
    if isinstance(node, ast.MatchMapping):
        return node.rest in names
    if isinstance(node, ast.alias):
        return (node.asname or node.name.split(".")[0]) in names
    if isinstance(node, ast.Global | ast.Nonlocal):
        return not names.isdisjoint(node.names)
    return False


def expanded_bodies(node: ast.FunctionDef | ast.AsyncFunctionDef) -> ParametrizedBodies | None:
    """Substitute a single `@parametrize` row by row into the function body. Returns None when it cannot be expanded statically."""
    decorators = [d for d in node.decorator_list if is_parametrize(d)]
    if len(decorators) != 1 or not isinstance(decorators[0], ast.Call):
        return None
    argnames = parametrize_argnames(decorators[0])
    if not argnames:
        return None
    rows = parametrize_rows(decorators[0], len(argnames))
    if rows is None:
        return None
    body = strip_docstring(node.body)
    targets = set(argnames)
    if any(rebinds(sub, targets) for stmt in body for sub in ast.walk(stmt)):
        return None
    by_body: dict[str, tuple[str, ...]] = {}
    for row in rows:
        values = dict(zip(argnames, row, strict=True))
        substituted = [ParamSubstituter(values).visit(stmt) for stmt in deepcopy(body)]
        by_body.setdefault(unparse_block(substituted), tuple(ast.unparse(v) for v in row))
    return ParametrizedBodies(argnames, by_body)


def class_context(node: ast.ClassDef) -> str:
    """Class-level context: decorators, base classes and class keywords (`metaclass=` etc.), and every
    non-test member of the class body (`setup_method`, class-level fixtures, `pytestmark`).

    The criterion compares only function bodies; two classes with different setup but identical function
    bodies would be misreported. The gate has zero tolerance and no exemptions, so the context must also
    be equal before declaring a duplicate.
    """
    overrides = collection_overrides(node.body)
    members = [n for n in strip_docstring(node.body) if not is_test_function(n, overrides)]
    return "\n".join(
        [
            ";".join(ast.unparse(d) for d in node.decorator_list),
            ";".join(ast.unparse(b) for b in node.bases),
            ";".join(ast.unparse(k) for k in node.keywords),
            unparse_block(members),
        ]
    )


class DuplicateCandidate(NamedTuple):
    qual: str
    line: int
    context: str
    decorators: tuple[str, ...]
    params: tuple[str, ...]
    is_async: bool
    is_parametrized: bool
    node: ast.FunctionDef | ast.AsyncFunctionDef

    @property
    def scope(self) -> tuple[str, tuple[str, ...], bool]:
        """Comparable context: class-level setup, non-parametrize decorators, and whether it is a coroutine."""
        return (self.context, self.decorators, self.is_async)


def collect_test_cases(tree: ast.Module, scope: CollectionScope) -> list[DuplicateCandidate]:
    aliases = parametrize_aliases(tree)
    out: list[DuplicateCandidate] = []

    def walk(body: list[ast.stmt], context: list[str], class_path: str | None) -> None:
        overrides = collection_overrides(body)
        for node in body:
            if isinstance(node, ast.ClassDef):
                if is_collected_test_class(node, scope):
                    nested = f"{class_path}::{node.name}" if class_path else node.name
                    walk(node.body, [*context, class_context(node)], nested)
            elif is_test_function(node, overrides):
                bound = class_path is not None and not any(
                    ast.unparse(d) == "staticmethod" for d in node.decorator_list
                )
                out.append(
                    DuplicateCandidate(
                        qual=f"{class_path}::{node.name}" if class_path else node.name,
                        line=node.lineno,
                        context="\n".join(context),
                        decorators=tuple(ast.unparse(d) for d in node.decorator_list if not is_parametrize(d, aliases)),
                        params=tuple(sorted(param_names(node, is_method=bound))),
                        is_async=isinstance(node, ast.AsyncFunctionDef),
                        is_parametrized=any(is_parametrize(d, aliases) for d in node.decorator_list),
                        node=node,
                    )
                )

    walk(tree.body, [], None)
    return out


def render_row(argnames: list[str], values: tuple[str, ...]) -> str:
    return ", ".join(f"{name}={value}" for name, value in zip(argnames, values, strict=True))


def scan_module_duplicates(rel: str, tree: ast.Module, scope: CollectionScope) -> list[StructureFinding]:
    """Test cases with equivalent function bodies within the same file. Not judged across files: same-named local helper functions would cause a whole batch of false positives.

    Backend only: this script has zero third-party dependencies and uses only `ast`, so it cannot parse
    TS/TSX; by the division of labor, the same judgment on the frontend belongs to eslint.
    """
    cases = collect_test_cases(tree, scope)
    parametrized = [c for c in cases if c.is_parametrized]
    plain = [c for c in cases if not c.is_parametrized]
    bodies = {c.qual: unparse_block(strip_docstring(c.node.body)) for c in plain}

    findings: list[StructureFinding] = []
    reported: set[str] = set()

    first_seen: dict[tuple[object, ...], DuplicateCandidate] = {}
    for case in plain:
        key = (*case.scope, case.params, bodies[case.qual])
        earlier = first_seen.setdefault(key, case)
        if earlier is case:
            continue
        reported.add(case.qual)
        findings.append(
            StructureFinding(
                "DUP-BODY",
                rel,
                case.line,
                f"`{case.qual}` has the same function body (ignoring the docstring) as `{earlier.qual}` in the same file",
                "Handle it with the three-step pointless-test rule: delete it if another case already covers the behaviour; "
                "if the contract its name claims is worth protecting, add assertions and inputs specific to that contract",
            )
        )

    for owner in parametrized:
        expanded = expanded_bodies(owner.node)
        if expanded is None:
            continue
        # Parameters are encoded in `params` together with their defaults; compare by base name when removing parametrized parameters.
        owner_params = tuple(sorted(p for p in owner.params if p.partition("=")[0] not in expanded.argnames))
        for case in plain:
            if case.qual in reported or case.scope != owner.scope or case.params != owner_params:
                continue
            values = expanded.by_body.get(bodies[case.qual])
            if values is None:
                continue
            reported.add(case.qual)
            findings.append(
                StructureFinding(
                    "DUP-BODY",
                    rel,
                    case.line,
                    f"`{case.qual}` has the same function body as one row of the parameter table of `{owner.qual}` in the same file "
                    f"({render_row(expanded.argnames, values)})",
                    "Delete this case: its input is fully covered by that parameter table",
                )
            )
    return findings


def run(root: Path, tests_dir: Path | Sequence[Path], top: int, frontend_src: Path | None = None) -> dict[str, object]:
    tests_dirs = [tests_dir] if isinstance(tests_dir, Path) else list(tests_dir)
    files = sorted((p, base) for base in tests_dirs for p in base.rglob("*.py") if p.name != "__init__.py")
    stats: list[FileStat] = []
    double_only: list[DoubleOnlyTest] = []
    no_assertion_cases: list[NoAssertionTest] = []
    patches: list[PatchSite] = []
    duplicates: list[StructureFinding] = []
    failures: list[dict[str, object]] = []
    parsed: list[tuple[Path, ast.Module]] = []
    prod = ProductionIndex(root)

    for path, base in files:
        try:
            scanner = FileScanner(path, root, base, prod)
            scanner.scan()
        except SyntaxError as exc:
            failures.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "line": exc.lineno or 0,
                    "detail": exc.msg,
                }
            )
            continue
        stats.append(scanner.stat)
        parsed.append((path, scanner.tree))
        if is_collected_test_module(path, scanner.tree):
            duplicates.extend(
                scan_module_duplicates(path.relative_to(root).as_posix(), scanner.tree, scanner.collection)
            )
        double_only.extend(scanner.double_only)
        no_assertion_cases.extend(scanner.no_assertion)
        patches.extend(scanner.patches)

    private = [p for p in patches if p.private]
    private_own = [p for p in private if p.symbol_origin == ProductionIndex.ORIGIN_DEFINED]
    integ_self = [
        p
        for p in patches
        if not p.private
        and "integration" in p.marks
        and p.hits_module_under_test
        and p.symbol_origin == ProductionIndex.ORIGIN_DEFINED
    ]
    integ_collaborator = [
        p
        for p in patches
        if not p.private
        and "integration" in p.marks
        and p.hits_module_under_test
        and p.symbol_origin == ProductionIndex.ORIGIN_IMPORTED
    ]
    flagged = private + integ_self

    by_symbol = Counter(p.target for p in private)
    by_symbol_integ = Counter(p.target for p in integ_self)
    motive_counter = Counter(p.motive for p in flagged)
    motive_private = Counter(p.motive for p in private)
    motive_integ = Counter(p.motive for p in integ_self)
    module_counter = Counter(p.module or "<unresolved>" for p in private)
    kind_counter = Counter(p.kind for p in flagged)
    origin_counter = Counter(p.symbol_origin for p in private)

    samples_by_motive: dict[str, list[dict[str, object]]] = defaultdict(list)
    for p in flagged:
        if len(samples_by_motive[p.motive]) < 10:
            samples_by_motive[p.motive].append(asdict(p))

    double_by_file = Counter(d.path for d in double_only)
    structure = (
        scan_shared_facilities(root, parsed) + scan_patch_spread(patches) + scan_shared_symbol_usage(root, parsed)
    )
    structure_counter = Counter(f.rule for f in structure)

    frontend_files = frontend_test_files(frontend_src) if frontend_src and frontend_src.is_dir() else []
    backend_files = [path for path, _ in files]
    shape = scan_file_shape(root, backend_files + frontend_files) + scan_frontend_layout(root, frontend_files)
    shape_counter = Counter(f.rule for f in shape)

    return {
        "totals": {
            "test_files": len(stats),
            "test_functions": sum(s.test_funcs for s in stats),
            "double_only_tests": len(double_only),
            "no_assertion_tests": sum(s.no_assertion for s in stats),
            "files_with_double_only": len(double_by_file),
            "patch_sites_total": len(patches),
            "private_patch_sites": len(private),
            "private_patch_sites_defined_in_module": len(private_own),
            "integration_self_public_patch_sites": len(integ_self),
            "integration_collaborator_patch_sites": len(integ_collaborator),
            "files_with_private_patch": len({p.path for p in private}),
            "distinct_private_symbols": len(by_symbol),
            "conftest_import_sites": structure_counter["CONFTEST-IMPORT"],
            "conftest_fixture_override_sites": structure_counter["FIXTURE-OVERRIDE"],
            "conftest_shadow_sites": structure_counter["CONFTEST-SHADOW"],
            "duplicate_fixture_sites": structure_counter["FIXTURE-DUP"],
            "patch_spread_sites": structure_counter["PATCH-SPREAD"],
            "underused_shared_symbols": structure_counter["SHARED-SYMBOL-USAGE"],
            "frontend_test_files": len(frontend_files),
            "split_suffix_files": shape_counter["NAME-SPLIT"],
            "oversized_files": shape_counter["SIZE-LIMIT"],
            "frontend_tests_dir_files": shape_counter["FE-TESTS-DIR"],
            "duplicate_body_sites": len(duplicates),
        },
        "double_only_by_file": [
            {"path": s.path, "double_only": s.double_only, "test_funcs": s.test_funcs}
            for s in sorted(stats, key=lambda s: (-s.double_only, s.path))
            if s.double_only
        ][:top],
        "double_only_cases": [asdict(d) for d in double_only],
        "no_assertion_cases": [asdict(c) for c in no_assertion_cases],
        "double_only_subjects_top": Counter(s for d in double_only for s in d.subjects).most_common(top),
        "private_targets_top": by_symbol.most_common(top),
        "integration_self_targets_top": by_symbol_integ.most_common(top),
        "motive_counts": dict(motive_counter),
        "motive_counts_private_only": dict(motive_private),
        "motive_counts_integration_self": dict(motive_integ),
        "motive_samples": dict(samples_by_motive),
        "private_modules_top": module_counter.most_common(15),
        "patch_kind_counts": dict(kind_counter),
        "private_symbol_origin_counts": dict(origin_counter),
        "private_patch_sites": [asdict(p) for p in private],
        "integration_self_patch_sites": [asdict(p) for p in integ_self],
        "integration_collaborator_patch_sites": [asdict(p) for p in integ_collaborator],
        "shared_facility_findings": [asdict(f) for f in structure],
        "file_shape_findings": [asdict(f) for f in shape],
        "duplicate_body_findings": [asdict(f) for f in duplicates],
        "parse_failures": failures,
    }


@dataclass
class Violation:
    rule: str
    path: str
    line: int
    guidance: str


def gate_violations(result: dict[str, object]) -> list[Violation]:
    """Flatten the audit results into the list of gate violations. Zero tolerance: any hit turns the gate red."""
    out: list[Violation] = []

    def rows(key: str) -> list[dict[str, object]]:
        value = result[key]
        assert isinstance(value, list)
        return value

    out.extend(
        Violation(
            "DOUBLE-ONLY",
            str(case["path"]),
            int(str(case["line"])),
            f"`{case['func']}` only asserts on test-double call records; assert the real output instead, or delete it",
        )
        for case in rows("double_only_cases")
    )
    out.extend(
        Violation(
            "NO-ASSERTION",
            str(case["path"]),
            int(str(case["line"])),
            f"`{case['func']}` has no assertions; add assertions for the behaviour it should protect, or delete it",
        )
        for case in rows("no_assertion_cases")
    )
    out.extend(
        Violation(
            "PRIVATE-PATCH",
            str(site["path"]),
            int(str(site["line"])),
            f"patches the production private symbol `{site['target']}`; use a seam with explicit parameter injection instead",
        )
        for site in rows("private_patch_sites")
    )
    out.extend(
        Violation(
            "INTEG-SELF-PATCH",
            str(site["path"]),
            int(str(site["line"])),
            f"integration case patches the public entry `{site['target']}` of the module under test; use the real collaboration instead",
        )
        for site in rows("integration_self_patch_sites")
    )
    out.extend(
        Violation(
            str(finding["rule"]),
            str(finding["path"]),
            int(str(finding["line"])),
            f"{finding['detail']}; {finding['guidance']}",
        )
        for finding in rows("shared_facility_findings") + rows("file_shape_findings") + rows("duplicate_body_findings")
    )
    failures = result["parse_failures"]
    assert isinstance(failures, list)
    for failure in failures:
        assert isinstance(failure, dict)
        out.append(
            Violation(
                "PARSE-FAIL",
                str(failure["path"]),
                int(str(failure["line"])),
                f"{failure['detail']}; the test file cannot be parsed, so the audit cannot cover it; fix the syntax first",
            )
        )

    return sorted(out, key=lambda v: (v.rule, v.path, v.line))


def _print_ranking(title: str, rows: object) -> None:
    print(title)
    assert isinstance(rows, list)
    for row in rows:
        name, count = row
        print(f"{count:4d}  {name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit cases in tests/ that 'test the mock itself' or 'patch private symbols / the public entry under test'",
    )
    parser.add_argument("--root", default=".", help="Repository root (default: current directory)")
    parser.add_argument(
        "--tests",
        action="append",
        help=f"Test directory relative to root, can be repeated (default {' '.join(DEFAULT_TESTS_DIRS)}; missing subpackage directories are skipped)",
    )
    parser.add_argument("--top", type=int, default=30, help="Length of the top-N ranking (default 30)")
    parser.add_argument("--json", dest="json_out", help="Write the full details to this JSON file")
    parser.add_argument(
        "--frontend",
        default="frontend/src",
        help="Frontend source directory relative to root (default frontend/src); the frontend part is skipped if it does not exist",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Gate mode: list all violations as `rule file:line fix-guidance`; exit code 1 if there are any",
    )
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    if args.tests:
        tests_dirs = [root / name for name in args.tests]
    else:
        primary, *packages = DEFAULT_TESTS_DIRS
        tests_dirs = [root / primary, *(root / name for name in packages if (root / name).is_dir())]
    for tests_dir in tests_dirs:
        if not tests_dir.is_dir():
            print(f"Test directory does not exist: {tests_dir}", file=sys.stderr)
            return 2

    result = run(root, tests_dirs, args.top, root / args.frontend)
    totals = result["totals"]
    assert isinstance(totals, dict)

    if args.check:
        violations = gate_violations(result)
        for v in violations:
            print(f"{v.rule} {v.path}:{v.line} {v.guidance}")
        if violations:
            print(f"\nGate failed: {len(violations)} violations", file=sys.stderr)
            return 1
        print("Gate passed: 0 violations")
        return 0

    print("== Totals ==")
    for key, value in totals.items():
        print(f"{key:38s} {value}")

    print("\n== Kind 1: cases that only assert on test doubles (top by file) ==")
    by_file = result["double_only_by_file"]
    assert isinstance(by_file, list)
    for row in by_file:
        print(f"{row['double_only']:4d}/{row['test_funcs']:<4d} {row['path']}")

    _print_ranking("\n== Kind 1: top asserted test-double subjects ==", result["double_only_subjects_top"])
    _print_ranking("\n== Kind 2: top patched private symbols ==", result["private_targets_top"])
    _print_ranking(
        "\n== Kind 2: top public entries of the module under test patched by integration cases ==", result["integration_self_targets_top"]
    )

    print("\n== Kind 2: by motive ==")
    motives = result["motive_counts"]
    assert isinstance(motives, dict)
    for motive, count in sorted(motives.items(), key=lambda kv: -kv[1]):
        print(f"{count:4d}  {motive}")

    _print_ranking("\n== Kind 2: production modules with the most patched private symbols ==", result["private_modules_top"])

    print("\n== Kind 3: shared facility structure ==")
    structure = result["shared_facility_findings"]
    assert isinstance(structure, list)
    for row in structure:
        print(f"{row['rule']:17s} {row['path']}:{row['line']}  {row['detail']}  → {row['guidance']}")
    if not structure:
        print("No hits")

    print("\n== Kind 4: file shape (backend + frontend) ==")
    shape = result["file_shape_findings"]
    assert isinstance(shape, list)
    for row in shape:
        print(f"{row['rule']:13s} {row['path']}:{row['line']}  {row['detail']}  → {row['guidance']}")
    if not shape:
        print("No hits")

    print("\n== Kind 5: duplicate cases ==")
    duplicates = result["duplicate_body_findings"]
    assert isinstance(duplicates, list)
    for row in duplicates:
        print(f"{row['rule']:13s} {row['path']}:{row['line']}  {row['detail']}  → {row['guidance']}")
    if not duplicates:
        print("No hits")

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nDetails written to {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
