#!/usr/bin/env python3
"""仓库约定中可机械判定的部分：散文规则一旦能被脚本判定，就迁到这里并从文档删除。

- STANDARDS-*：`docs/standards/*.md` 的 frontmatter `paths` 是规范适用路径的唯一真相源；
  `CODING_STANDARDS.md` 的索引表与 `.coderabbit.yaml` 的 `filePatterns` 都由它生成。
- DEPENDABOT-GROUP：每个直接依赖都要落进 `.github/dependabot.yml` 中一个具名分组，
  只命中兜底分组（`patterns: ["*"]`）说明新增依赖时漏了归组。
- TOOL-VERSION：actionlint / zizmor 在 pre-commit 与 CI workflow 中的版本一致。
- SUPPRESSION-REASON：行内豁免注释（`noqa`、`pyright: ignore`、`type: ignore`、`deptry: ignore`、
  `zizmor: ignore`、`eslint-disable`、knip 的 `@public`）在同一行写明理由。
- BUNDLED-FFMPEG：产品代码不出现值恰为 `"ffmpeg"`/`"ffprobe"` 的字符串常量。ffmpeg 随包分发、不查 PATH
  （ADR 0095），只经 `lib/infra/ffmpeg.py` 查找。
- PRIVATE-IMPORT：`from <本仓模块> import _name` 不允许，被别的模块用到的符号取公开名。`from m import 公开名 as _别名`、
  gettext 的 `_`、dunder 与私有子模块不算。
- HARD-DELETE：lib、server 与子包中每处删除文件的调用（`unlink`、`rmdir`、`rmtree`、`os.remove`，含作为回调传出的
  删除方法）在所在语句行尾或上一行写 `# hard-delete: <类别> -- 理由`。项目数据只能经项目回收站删除（ADR 0107），
  没有“项目数据”类别：这类删除改走回收站，不能靠标注放行。
- TEST-PATCHED-NAME：tests 下不在导入时按名字绑定根 conftest 替换的模块属性（目录查询的出厂快照读取与生命周期的
  「今天」）。收集期绑定的是替换前的函数，用例会绕过 fixture 读到出厂快照或真实日期；在用例里经模块属性取用。

`--check` 以 `规则号 file:line 修复指引` 列出全部命中，非零即退出码 1；
`--fix` 重新生成索引表与 CodeRabbit 映射后再检查其余规则。
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import re
import sys
import tokenize
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
STANDARDS_DIR = Path("docs/standards")
STANDARDS_INDEX = Path("CODING_STANDARDS.md")
CODERABBIT_CONFIG = Path(".coderabbit.yaml")
DEPENDABOT_CONFIG = Path(".github/dependabot.yml")
PRE_COMMIT_CONFIG = Path(".pre-commit-config.yaml")
CI_WORKFLOW = Path(".github/workflows/test.yml")

INDEX_START, INDEX_END = "<!-- standards-index:start -->", "<!-- standards-index:end -->"
CODERABBIT_START, CODERABBIT_END = "# standards:start", "# standards:end"


@dataclass(frozen=True)
class Violation:
    rule: str
    path: Path
    line: int
    guidance: str

    def render(self) -> str:
        return f"{self.rule} {self.path.as_posix()}:{self.line} {self.guidance}"


@dataclass(frozen=True)
class Standard:
    path: Path
    paths: tuple[str, ...]

    @property
    def rel(self) -> str:
        return self.path.as_posix()


def _frontmatter(text: str) -> object:
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 4)
    if end == -1:
        return None
    return yaml.safe_load(text[4:end])


def load_standards(root: Path, out: list[Violation]) -> list[Standard]:
    standards: list[Standard] = []
    for abs_path in sorted((root / STANDARDS_DIR).glob("*.md")):
        path = abs_path.relative_to(root)
        meta = _frontmatter(abs_path.read_text(encoding="utf-8"))
        paths = meta.get("paths") if isinstance(meta, dict) else None
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
            out.append(
                Violation(
                    "STANDARDS-FRONTMATTER",
                    path,
                    1,
                    "Add YAML frontmatter at the top of the file; `paths` lists the source globs this standard applies to (at least one)",
                )
            )
            continue
        standards.append(Standard(path, tuple(paths)))
    return standards


def render_index(standards: list[Standard]) -> str:
    rows = ["| 规范 | 适用路径 |", "|---|---|"]
    for s in standards:
        globs = ", ".join(f"`{p}`" for p in s.paths)
        rows.append(f"| [`{s.rel}`]({s.rel}) | {globs} |")
    return "\n".join(rows)


def render_coderabbit(standards: list[Standard], indent: str) -> str:
    lines: list[str] = []
    for s in standards:
        lines.append(f'{indent}- files: "{s.rel}"')
        lines.append(f'{indent}  applyTo: "{",".join(s.paths)}"')
    return "\n".join(lines)


def _replace_block(text: str, start: str, end: str, body: str) -> str | None:
    """Replace the content between the start/end marker lines with body; return None if either marker is missing."""
    lines = text.split("\n")
    try:
        i = next(n for n, line in enumerate(lines) if line.strip() == start)
        j = next(n for n, line in enumerate(lines) if line.strip() == end and n > i)
    except StopIteration:
        return None
    return "\n".join([*lines[: i + 1], *([body] if body else []), *lines[j:]])


def _marker_indent(text: str, marker: str) -> str:
    for line in text.split("\n"):
        if line.strip() == marker:
            return line[: len(line) - len(line.lstrip())]
    return ""


def check_generated_blocks(root: Path, standards: list[Standard], fix: bool, out: list[Violation]) -> None:
    targets = [
        (STANDARDS_INDEX, INDEX_START, INDEX_END, "STANDARDS-INDEX", lambda _text: render_index(standards)),
        (
            CODERABBIT_CONFIG,
            CODERABBIT_START,
            CODERABBIT_END,
            "STANDARDS-CODERABBIT",
            lambda text: render_coderabbit(standards, _marker_indent(text, CODERABBIT_START)),
        ),
    ]
    for path, start, end, rule, render in targets:
        text = (root / path).read_text(encoding="utf-8")
        expected = _replace_block(text, start, end, render(text))
        if expected is None:
            out.append(Violation(rule, path, 1, f"Missing generated-block markers `{start}` / `{end}`; add these two lines back"))
        elif expected != text:
            if fix:
                (root / path).write_text(expected, encoding="utf-8")
            else:
                line = next(n for n, row in enumerate(text.split("\n"), 1) if row.strip() == start)
                out.append(
                    Violation(
                        rule,
                        path,
                        line,
                        "Out of sync with the frontmatter of docs/standards/*.md; run `uv run python scripts/audit_conventions.py --fix`",
                    )
                )


def _line_of(root: Path, path: Path, needle: str) -> int:
    for n, line in enumerate((root / path).read_text(encoding="utf-8").split("\n"), 1):
        if needle in line:
            return n
    return 1


def _requirement_name(spec: str) -> str:
    return re.split(r"[\s<>=!~;\[@]", spec, maxsplit=1)[0]


def _is_catch_all(group: dict[str, object]) -> bool:
    return group.get("patterns") == ["*"] and "dependency-type" not in group


def _matches(name: str, patterns: object) -> bool:
    return isinstance(patterns, list) and any(fnmatchcase(name.lower(), str(p).lower()) for p in patterns)


def _named_group_for(name: str, development: bool, groups: dict[str, dict[str, object]]) -> str | None:
    for group_name, group in groups.items():
        if _is_catch_all(group):
            continue
        dep_type = group.get("dependency-type")
        if dep_type == "development" and not development:
            continue
        if dep_type == "production" and development:
            continue
        if _matches(name, group.get("exclude-patterns")):
            continue
        if _matches(name, group.get("patterns")):
            return group_name
    return None


def _ecosystem_groups(config: dict[str, object], ecosystem: str, directory: str) -> dict[str, dict[str, object]]:
    updates = config.get("updates")
    assert isinstance(updates, list)
    for update in updates:
        if update.get("package-ecosystem") == ecosystem and update.get("directory") == directory:
            groups = update.get("groups") or {}
            assert isinstance(groups, dict)
            return groups
    return {}


def check_dependabot_groups(root: Path, out: list[Violation]) -> None:
    config = yaml.safe_load((root / DEPENDABOT_CONFIG).read_text(encoding="utf-8"))
    guidance = "Only lands in the catch-all group of `.github/dependabot.yml`; add it to the matching named group"

    pyproject_path = Path("pyproject.toml")
    pyproject = tomllib.loads((root / pyproject_path).read_text(encoding="utf-8"))
    workspace_members = {
        name
        for name, source in pyproject.get("tool", {}).get("uv", {}).get("sources", {}).items()
        if source.get("workspace")
    }
    python_deps = [(_requirement_name(s), False) for s in pyproject["project"].get("dependencies", [])]
    for specs in pyproject.get("dependency-groups", {}).values():
        python_deps += [(_requirement_name(s), True) for s in specs if isinstance(s, str)]
    groups = _ecosystem_groups(config, "uv", "/")
    for name, development in python_deps:
        if name in workspace_members or _named_group_for(name, development, groups):
            continue
        out.append(
            Violation(
                "DEPENDABOT-GROUP", pyproject_path, _line_of(root, pyproject_path, f'"{name}'), f"`{name}` {guidance}"
            )
        )

    for package_dir in ("frontend", "website"):
        manifest_path = Path(package_dir) / "package.json"
        manifest = json.loads((root / manifest_path).read_text(encoding="utf-8"))
        groups = _ecosystem_groups(config, "npm", f"/{package_dir}")
        deps = [(n, False) for n in manifest.get("dependencies", {})]
        deps += [(n, True) for n in manifest.get("devDependencies", {})]
        for name, development in deps:
            if _named_group_for(name, development, groups):
                continue
            out.append(
                Violation(
                    "DEPENDABOT-GROUP",
                    manifest_path,
                    _line_of(root, manifest_path, f'"{name}"'),
                    f"`{name}` {guidance}",
                )
            )


def check_tool_versions(root: Path, out: list[Violation]) -> None:
    pre_commit = yaml.safe_load((root / PRE_COMMIT_CONFIG).read_text(encoding="utf-8"))
    revs = {
        str(repo.get("repo", "")).rstrip("/").rsplit("/", 1)[-1]: str(repo.get("rev", "")).removeprefix("v")
        for repo in pre_commit.get("repos", [])
    }
    workflow = (root / CI_WORKFLOW).read_text(encoding="utf-8")
    tools = [
        ("actionlint", revs.get("actionlint"), r"rhysd/actionlint@\S+\s+#\s*v?([\w.]+)"),
        ("zizmor", revs.get("zizmor-pre-commit"), r"zizmor@v?([\w.]+)"),
    ]
    for tool, pre_commit_version, pattern in tools:
        match = re.search(pattern, workflow)
        if pre_commit_version is None or match is None:
            out.append(
                Violation(
                    "TOOL-VERSION",
                    CI_WORKFLOW,
                    1,
                    f"No version declaration found for {tool}; update this script's matching rule or restore the declaration in pre-commit / workflow",
                )
            )
            continue
        if match.group(1) != pre_commit_version:
            line = workflow[: match.start()].count("\n") + 1
            out.append(
                Violation(
                    "TOOL-VERSION",
                    CI_WORKFLOW,
                    line,
                    f"{tool} version {match.group(1)} differs from {pre_commit_version} in .pre-commit-config.yaml; upgrade both together",
                )
            )


SUPPRESSION_SKIP_DIRS = frozenset(
    {
        ".git",
        ".afk",
        ".venv",
        ".worktrees",
        ".claude",
        ".agents",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".docusaurus",
        "dist",
        "build",
        "coverage",
        "projects",
        "vertex_keys",
    }
)
PY_SUFFIXES = frozenset({".py", ".pyi"})
JS_SUFFIXES = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"})
YAML_SUFFIXES = frozenset({".yml", ".yaml"})

_PY_DIRECTIVE = re.compile(r"#\s*(?:noqa\b(?::\s*[\w, ]+)?|(?P<tool>pyright|type|deptry):\s*ignore(?:\[[^\]]*\])?)")
_ESLINT_DIRECTIVE = re.compile(r"(?://|/\*)\s*eslint-disable(?:-next-line|-line)?\b")
_KNIP_PUBLIC = re.compile(r"(?:/\*\*|^\s*\*)(?:(?!\*/)[^@])*@public\b")
_ZIZMOR_DIRECTIVE = re.compile(r"#\s*zizmor:\s*ignore(?:\[[^\]]*\])?")


def _suppression_files(root: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SUPPRESSION_SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.suffix in PY_SUFFIXES | JS_SUFFIXES | YAML_SUFFIXES:
                yield path


def _python_suppressions(rel: Path, source: str, out: list[Violation]) -> None:
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, SyntaxError):
        return
    for token in tokens:
        if token.type != tokenize.COMMENT:
            continue
        directives = list(_PY_DIRECTIVE.finditer(token.string))
        if not directives:
            continue
        last = directives[-1]
        rest = token.string[last.end() :]
        if last["tool"] is None:
            if re.match(r"\s*--\s*\S", rest):
                continue
            guidance = "Follow `# noqa: <rule>` with ` -- reason`, explaining why this is a tool false positive"
        else:
            if re.match(r"\s*#\s*\S", rest):
                continue
            guidance = f"Follow `# {last['tool']}: ignore[<rule>]` with `  # reason`, explaining why this is a tool false positive"
        out.append(Violation("SUPPRESSION-REASON", rel, token.start[0], guidance))


def _inside_literal_or_comment(line: str, start: int, end: int, *, yaml: bool) -> bool:
    """Whether the directive text is only a literal or comment body on the same line, rather than a real directive.

        A literal requires that the quote before the start is unclosed and the same quote closes after the directive; if the start is already inside a line comment or an unclosed block comment, it is comment body.
        The judgment leans toward reporting: when it cannot be confirmed to be a literal (quotes inside regex literals, multi-line template strings, YAML block scalars), it is checked as a real directive.
    """
    quotes = "\"'" if yaml else "\"'`"
    quote: str | None = None
    i = 0
    while i < start:
        c = line[i]
        if quote is not None:
            if c == "\\" and not (yaml and quote == "'"):
                i += 1
            elif c == quote:
                quote = None
        elif c in quotes:
            quote = c
        elif yaml:
            if c == "#" and (i == 0 or line[i - 1].isspace()):
                return True
        elif line.startswith("//", i):
            return True
        elif line.startswith("/*", i):
            close = line.find("*/", i + 2)
            if close < 0:
                return True
            i = close + 1
        i += 1
    return quote is not None and quote in line[end:]


def _text_suppressions(rel: Path, source: str, out: list[Violation]) -> None:
    yaml = rel.suffix in YAML_SUFFIXES
    if yaml:
        checks = [(_ZIZMOR_DIRECTIVE, r"\S", "Follow `# zizmor: ignore[<rule>]` with a reason, explaining why this is a tool false positive")]
    else:
        checks = [
            (
                _ESLINT_DIRECTIVE,
                r"\s--\s*\S",
                "Follow the rule names of an `eslint-disable*` directive with ` -- reason`, explaining why this is a tool false positive",
            ),
            (_KNIP_PUBLIC, r"\S", "Follow `@public` with a reason, explaining why this export must be kept"),
        ]
    for n, line in enumerate(source.split("\n"), 1):
        for pattern, reason, guidance in checks:
            for match in pattern.finditer(line):
                if _inside_literal_or_comment(line, match.start(), match.end(), yaml=yaml):
                    continue
                rest = line[match.end() :].split("*/", 1)[0]
                if not re.search(reason, rest):
                    out.append(Violation("SUPPRESSION-REASON", rel, n, guidance))
                    break


def check_suppression_reasons(root: Path, out: list[Violation]) -> None:
    for path in _suppression_files(root):
        rel = path.relative_to(root)
        try:
            source = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if path.suffix in PY_SUFFIXES:
            _python_suppressions(rel, source, out)
        else:
            _text_suppressions(rel, source, out)


FFMPEG_SCAN_GLOBS = ("lib/**/*.py", "server/**/*.py", "packages/*/src/**/*.py", "agent_runtime_profile/**/*.py")
FFMPEG_FINDERS = frozenset({Path("lib/infra/ffmpeg.py")})
_FFMPEG_NAMES = frozenset({"ffmpeg", "ffprobe"})


def check_bundled_ffmpeg(root: Path, out: list[Violation]) -> None:
    files = sorted({p for pattern in FFMPEG_SCAN_GLOBS for p in root.glob(pattern)})
    for path in files:
        rel = path.relative_to(root)
        if rel in FFMPEG_FINDERS:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and node.value in _FFMPEG_NAMES:
                guidance = (
                    f"Do not look up the executable by name {node.value!r}: ffmpeg ships with the package and PATH is not searched (ADR 0095). "
                    "Call ffmpeg via ffmpeg_executable() from lib.infra.ffmpeg; ffprobe is not bundled, use lib.infra.media_probe for media probing"
                )
                out.append(Violation("BUNDLED-FFMPEG", rel, node.lineno, guidance))


PRIVATE_IMPORT_SCAN_GLOBS = ("lib/**/*.py", "server/**/*.py", "scripts/**/*.py", "packages/*/src/**/*.py")


def _is_private_name(name: str) -> bool:
    return name.startswith("_") and name != "_" and not (name.startswith("__") and name.endswith("__"))


def check_private_imports(root: Path, out: list[Violation]) -> None:
    source_roots = [root, *sorted(root.glob("packages/*/src"))]

    def is_local_module(dotted: str) -> bool:
        parts = dotted.replace(".", "/")
        return any((r / f"{parts}.py").is_file() or (r / parts / "__init__.py").is_file() for r in source_roots)

    for path in sorted({p for pattern in PRIVATE_IMPORT_SCAN_GLOBS for p in root.glob(pattern)}):
        rel = path.relative_to(root)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        source_root = next(r for r in source_roots[::-1] if path.is_relative_to(r))
        package = list(path.relative_to(source_root).parent.parts)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            base = package[: len(package) - (node.level - 1)] if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            if not module or not is_local_module(module):
                continue
            for alias in node.names:
                # A private submodule (e.g. `from server.routers import _validators`) is a module, not a symbol, so it does not count
                if _is_private_name(alias.name) and not is_local_module(f"{module}.{alias.name}"):
                    guidance = (
                        f"`{alias.name}` is a private name of `{module}`: rename it to the public name `{alias.name.lstrip('_')}` where it is defined, "
                        "and update the call sites plus the references and patch targets in tests"
                    )
                    out.append(Violation("PRIVATE-IMPORT", rel, node.lineno, guidance))


HARD_DELETE_SCAN_GLOBS = ("lib/**/*.py", "server/**/*.py", "packages/*/src/**/*.py")
# The project trash and deleted-project modules themselves do the real deletion (permanent delete, empty, expiry cleanup)
HARD_DELETE_EXEMPT: frozenset[Path] = frozenset(
    {Path("lib/project/project_trash.py"), Path("lib/project/deleted_projects.py")}
)
HARD_DELETE_CATEGORIES = {
    "temp": "temporary or staging files created by this flow itself",
    "rollback": "undoing unfinished writes on failure",
    "derived": "derived files that can be regenerated from the ledger or other source data",
    "infra": "infrastructure files such as locks, caches, databases, logs and migration backups",
    "out-of-scope": "files outside project data (global asset library, user memory, app config, provider data, etc.)",
}
_HARD_DELETE_TAG = re.compile(r"#\s*hard-delete:\s*(?P<category>[\w-]*)(?P<rest>.*)")
_ANY_DELETE_ATTRS = frozenset({"unlink", "rmdir", "rmtree"})
# list.remove, set.remove and similar methods are too common, so remove only recognizes os.remove / aiofiles.os.remove
_OS_DELETE_ATTRS = frozenset({"remove", "removedirs"})


_OS_MODULES = frozenset({"os", "aiofiles.os"})
_DELETE_MODULES = _OS_MODULES | {"shutil"}


@dataclass(frozen=True)
class _DeleteBindings:
    """Import bindings of a module: delete-function names that can be called bare, and module names pointing to `os` / `aiofiles.os`."""

    functions: frozenset[str]
    os_modules: frozenset[str]


def _delete_bindings(tree: ast.AST) -> _DeleteBindings:
    functions = {"rmtree"}
    os_modules = {"os"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in _DELETE_MODULES:
            functions.update(
                alias.asname or alias.name for alias in node.names if alias.name in _ANY_DELETE_ATTRS | _OS_DELETE_ATTRS
            )
        elif isinstance(node, ast.Import):
            os_modules.update(alias.asname for alias in node.names if alias.name in _OS_MODULES and alias.asname)
    return _DeleteBindings(frozenset(functions), frozenset(os_modules))


def _is_delete_ref(node: ast.AST, bindings: _DeleteBindings) -> bool:
    if not isinstance(node, ast.Name | ast.Attribute) or not isinstance(node.ctx, ast.Load):
        return False
    if isinstance(node, ast.Name):
        return node.id in bindings.functions
    if node.attr in _ANY_DELETE_ATTRS:
        return True
    base = node.value
    is_os = (isinstance(base, ast.Name) and base.id in bindings.os_modules) or (
        isinstance(base, ast.Attribute) and base.attr == "os"
    )
    return node.attr in _OS_DELETE_ATTRS and is_os


def _delete_spans(tree: ast.AST) -> list[tuple[int, int, int]]:
    """Every delete call, or delete method passed out as a callback: (report line, range start line, range end line).

        The range is the enclosing simple statement; after a formatter splits a long statement across lines, a trailing annotation on any of those lines counts.
    """
    calls = {id(n.func): n for n in ast.walk(tree) if isinstance(n, ast.Call)}
    statements: dict[int, ast.stmt] = {}
    for stmt in ast.walk(tree):
        if isinstance(stmt, ast.stmt) and not hasattr(stmt, "body") and not hasattr(stmt, "cases"):
            statements.update((id(child), stmt) for child in ast.walk(stmt))
    spans: list[tuple[int, int, int]] = []
    bindings = _delete_bindings(tree)
    for node in ast.walk(tree):
        if _is_delete_ref(node, bindings):
            outer = statements.get(id(node)) or calls.get(id(node)) or node
            spans.append((node.lineno, outer.lineno, outer.end_lineno or outer.lineno))
    return sorted(spans)


def _hard_delete_tags(source: str) -> tuple[dict[int, re.Match[str]], set[int]]:
    """The annotation's own line, plus annotations alone on a line (which apply to the statement starting on the next line)."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, SyntaxError):
        return {}, set()
    tags: dict[int, re.Match[str]] = {}
    standalone: set[int] = set()
    for token in tokens:
        if token.type == tokenize.COMMENT and (match := _HARD_DELETE_TAG.search(token.string)):
            tags[token.start[0]] = match
            if token.line.lstrip().startswith("#"):
                standalone.add(token.start[0])
    return tags, standalone


def check_hard_deletes(root: Path, out: list[Violation]) -> None:
    categories = ", ".join(f"`{c}`" for c in HARD_DELETE_CATEGORIES)
    for path in sorted({p for pattern in HARD_DELETE_SCAN_GLOBS for p in root.glob(pattern)}):
        rel = path.relative_to(root)
        if rel in HARD_DELETE_EXEMPT:
            continue
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source)
        except (SyntaxError, UnicodeDecodeError):
            continue
        tags, standalone = _hard_delete_tags(source)
        covered: set[int] = set()
        for line, start, end in _delete_spans(tree):
            lines = [start - 1, *range(start, end + 1)] if start - 1 in standalone else range(start, end + 1)
            covered.update(lines)
            tag = next((tags[n] for n in lines if n in tags), None)
            if tag is None:
                guidance = (
                    f"File deletions must be tagged with a category: write `# hard-delete: <category> -- reason` at the end of the statement line or on the line above, category one of {categories}; "
                    "project data deletions should go to the project trash (docs/adr/0107)"
                )
            elif tag["category"] == "pending-trash":
                guidance = (
                    "`pending-trash` is retired: project data may only be deleted via the project trash (docs/adr/0107); "
                    "change this deletion to a move into the trash (lib/project/project_trash.py), do not allow it with a tag"
                )
            elif tag["category"] not in HARD_DELETE_CATEGORIES:
                guidance = f"`hard-delete` category `{tag['category']}` does not exist; use one of {categories}"
            elif not re.match(r"\s*--\s*\S", tag["rest"]):
                guidance = "Follow `# hard-delete: <category>` with ` -- reason`, explaining why this deletion belongs to that category"
            else:
                continue
            out.append(Violation("HARD-DELETE", rel, line, guidance))
        orphan = "This line has no delete call; move the `hard-delete` tag along with the delete call or remove it"
        out.extend(Violation("HARD-DELETE", rel, line, orphan) for line in sorted(tags.keys() - covered))


TEST_SCAN_GLOBS = ("tests/**/*.py",)
#: 根 conftest 的 autouse fixture 经替换模块属性固定的函数（``tests/catalog_support.py`` 的
#: ``install_catalog``、``set_catalog_today``）。导入时按名字绑定的是替换前的函数，用例因此绕过 fixture。
ROOT_FIXTURE_PATCHED = {
    "lib.catalog.query": frozenset({"factory_snapshot"}),
    "lib.catalog.lifecycle": frozenset({"utc_today"}),
}
ROOT_FIXTURE_PATCHED_EXEMPT = frozenset({Path("tests/unit/lib/catalog/test_factory_snapshot.py")})


def _dotted_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted_name(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _patched_module_bindings(tree: ast.Module) -> dict[str, str]:
    """导入时绑定的名字 → 被替换模块或其父包的全名（``import m``、``import m as q``、``from pkg import m [as q]``）。

    只看导入时执行的语句：函数体内的导入是局部名，不改变模块与类体里同名的绑定。
    """
    targets = {".".join(m.split(".")[:n]) for m in ROOT_FIXTURE_PATCHED for n in range(1, m.count(".") + 2)}
    bound: dict[str, str] = {}
    for node in _evaluated_at_import(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname and alias.name in targets:
                    bound[alias.asname] = alias.name
                elif not alias.asname and alias.name.split(".")[0] in targets:
                    bound[alias.name.split(".")[0]] = alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                full = f"{node.module}.{alias.name}"
                if full in targets:
                    bound[alias.asname or alias.name] = full
    return bound


def _resolve_module(owner: str, bound: dict[str, str]) -> str | None:
    head, _, rest = owner.partition(".")
    if head not in bound:
        return None
    return f"{bound[head]}.{rest}" if rest else bound[head]


def _evaluated_at_import(tree: ast.Module) -> Iterator[ast.AST]:
    """导入模块时就求值的节点：模块与类体的语句、装饰器、参数默认值；不进入函数体与 lambda 体。"""
    stack: list[ast.AST] = list(tree.body)
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            defaults = [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
            stack.extend([*getattr(node, "decorator_list", []), *defaults])
        else:
            stack.extend(ast.iter_child_nodes(node))


def check_root_fixture_patched_names(root: Path, out: list[Violation]) -> None:
    for path in sorted({p for pattern in TEST_SCAN_GLOBS for p in root.glob(pattern)}):
        rel = path.relative_to(root)
        if rel in ROOT_FIXTURE_PATCHED_EXEMPT:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        bound = _patched_module_bindings(tree)
        found: list[Violation] = []
        for node in _evaluated_at_import(tree):
            hits: list[tuple[str, str]] = []
            if isinstance(node, ast.ImportFrom) and not node.level and node.module in ROOT_FIXTURE_PATCHED:
                names = ROOT_FIXTURE_PATCHED[node.module]
                hits = [(node.module, a.name) for a in node.names if a.name in names or a.name == "*"]
            elif isinstance(node, ast.Attribute):
                owner = _dotted_name(node.value)
                module = _resolve_module(owner, bound) if owner else None
                if module in ROOT_FIXTURE_PATCHED and node.attr in ROOT_FIXTURE_PATCHED[module]:
                    hits = [(module, node.attr)]
            for module, name in hits:
                package, leaf = module.rsplit(".", 1)
                shown = "patched functions" if name == "*" else f"`{name}`"
                guidance = (
                    f"binds {shown} of `{module}` at import time: the root conftest replaces this module attribute only when a test starts, "
                    "so an import-time binding holds the real function from before the replacement and the test reads the factory snapshot or the real date. "
                    f"Access it via the module attribute inside the test or fixture (`from {package} import {leaf}`, then write `{leaf}.<name>` in the function body); "
                    "to swap data or the date, use the loader functions in tests/catalog_support.py"
                )
                found.append(Violation("TEST-PATCHED-NAME", rel, node.lineno, guidance))
        out.extend(sorted(found, key=lambda v: v.line))


def audit(root: Path = ROOT, *, fix: bool = False) -> list[Violation]:
    out: list[Violation] = []
    standards = load_standards(root, out)
    check_generated_blocks(root, standards, fix, out)
    check_dependabot_groups(root, out)
    check_tool_versions(root, out)
    check_suppression_reasons(root, out)
    check_bundled_ffmpeg(root, out)
    check_private_imports(root, out)
    check_hard_deletes(root, out)
    check_root_fixture_patched_names(root, out)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="List all violations; exit code 1 if there are any")
    mode.add_argument("--fix", action="store_true", help="Regenerate the standards index and CodeRabbit mapping, then check the remaining rules")
    args = parser.parse_args(argv)
    violations = audit(ROOT, fix=args.fix)
    for violation in violations:
        print(violation.render())
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
