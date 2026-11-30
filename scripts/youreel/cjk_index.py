#!/usr/bin/env python3
"""YouReel (owner 2026-11-22): index every Chinese string constant in the app, one row per unique string with all its
references, so each string is translated once and replaced at every location (tests included).

    python3 scripts/youreel/cjk_index.py scan  > docs/youreel/english-strings/cjk-strings.tsv      # the index (current tree)
    python3 scripts/youreel/cjk_index.py pairs BASE                                # old Chinese -> new English, from
                                                                                   # the diff against git commit BASE
    python3 scripts/youreel/cjk_index.py apply PAIRS.tsv                           # replace each old string with its
                                                                                   # translation at every location

Scanned: Python string constants (ast; docstrings skipped) and TypeScript / TSX string literals and JSX text (comments
stripped) under lib/ server/ packages/ scripts/ frontend/src/ tests/. Kinds: prompt (agent_runtime_profile, lib/prompts,
Field descriptions, tool descriptions), test, code. The kind is a hint; the decision column is filled by hand.
"""

from __future__ import annotations

import ast
import collections
import csv
import re
import subprocess
import sys
from pathlib import Path

CJK = re.compile(r"[\u4e00-\u9fff]")
ROOTS = ("lib", "server", "packages", "scripts", "frontend/src", "tests")
SKIP = re.compile(r"/node_modules/|/dist/|/i18n/zh|/locales/zh|originals-zh|/__pycache__/")


def py_strings(path: Path):
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return
    parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str) and CJK.search(node.value)):
            continue
        p = parents.get(node)
        if isinstance(p, ast.Expr) and isinstance(parents.get(p), (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                                                                   ast.Module)):
            continue                                            # a docstring
        kind = "code"
        q = p
        for _ in range(3):
            if isinstance(q, ast.keyword) and q.arg == "description":
                kind = "prompt?"
            q = parents.get(q) if q is not None else None
        yield node.lineno, node.value, kind


TS_STR = re.compile(r"""(["'`])((?:\\.|(?!\1).)*?[\u4e00-\u9fff](?:\\.|(?!\1).)*?)\1""")


def ts_strings(path: Path):
    text = path.read_text(encoding="utf-8", errors="ignore")
    text = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)
    for i, line in enumerate(text.splitlines(), 1):
        line = re.sub(r"(^|[^:\"'`])//.*$", r"\1", line)
        for m in TS_STR.finditer(line):
            yield i, m.group(2), "code"
        bare = re.sub(TS_STR, "", line)
        for m in re.finditer(r">([^<>{}]*[\u4e00-\u9fff][^<>{}]*)<", bare):
            yield i, m.group(1).strip(), "code"


def scan(root: Path = Path(".")):
    index: dict[str, list[tuple[str, int, str]]] = collections.defaultdict(list)
    for top in ROOTS:
        for path in sorted((root / top).rglob("*")):
            s = str(path)
            if SKIP.search(s) or not path.is_file():
                continue
            rows = py_strings(path) if path.suffix == ".py" else ts_strings(path) if path.suffix in (".ts", ".tsx") else ()
            for line, value, kind in rows:
                if "/tests/" in s or "/test" in s or ".test." in s or "__tests__" in s:
                    kind = "test"
                elif re.search(r"lib/prompts/|prompt_builder|agent_toolset/|options_assembler", s) and kind == "code":
                    kind = "prompt?"
                index[value].append((s, line, kind))
    return index


def cmd_scan():
    index = scan()
    w = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    w.writerow(["string", "uses", "kinds", "references"])
    for value in sorted(index):
        refs = index[value]
        w.writerow([value.replace("\t", "\\t").replace("\n", "\\n"), len(refs),
                    ",".join(sorted({k for *_, k in refs})), " ".join(f"{f}:{n}" for f, n, _ in refs)])


def _constants(source: str) -> list[str]:
    """A file's string constants in source order (Python: ast; TS: quoted literals)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return [m.group(2) for m in TS_STR.finditer(source)]
    nodes = [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    nodes.sort(key=lambda n: (n.lineno, n.col_offset))
    return [n.value for n in nodes]


def cmd_pairs(base: str):
    """Old -> new pairs from the change since BASE: per changed file, its string constants before and after, lined up
    (difflib); a Chinese constant replaced by one without Chinese at the same place is a translation. Robust to
    re-wrapped lines, unlike a line diff."""
    import difflib
    names = subprocess.run(["git", "diff", "--name-only", base, "--", *ROOTS[:5]], capture_output=True,
                           text=True).stdout.split()
    pairs: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for name in names:
        if not name.endswith((".py", ".ts", ".tsx")) or not Path(name).is_file():
            continue
        old_src = subprocess.run(["git", "show", f"{base}:{name}"], capture_output=True, text=True).stdout
        old, new = _constants(old_src), _constants(Path(name).read_text(encoding="utf-8"))
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
            if tag == "replace" and i2 - i1 == j2 - j1:
                for o, n in zip(old[i1:i2], new[j1:j2]):
                    if CJK.search(o) and not CJK.search(n):
                        pairs[o][n] += 1
    w = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    w.writerow(["old", "new", "times"])
    for old in sorted(pairs):
        new, n = pairs[old].most_common(1)[0]
        w.writerow([old.replace("\n", "\\n"), new.replace("\n", "\\n"), n])


def cmd_apply(pairs_file: str):
    pairs = [(r["old"], r["new"]) for r in csv.DictReader(open(pairs_file, encoding="utf-8"), delimiter="\t")]
    pairs.sort(key=lambda p: -len(p[0]))                          # longest first: no part of a longer string first
    changed = collections.Counter()
    for top in ROOTS:
        for path in Path(top).rglob("*"):
            if SKIP.search(str(path)) or path.suffix not in (".py", ".ts", ".tsx") or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            new = text
            for old, en in pairs:
                for q in ('"', "'", "`"):
                    new = new.replace(f"{q}{old}{q}", f"{q}{en}{q}")
            if new != text:
                path.write_text(new, encoding="utf-8")
                changed[str(path)] += 1
    for f, n in sorted(changed.items()):
        print(f"{f}\t{n}")


if __name__ == "__main__":
    {"scan": lambda: cmd_scan(), "pairs": lambda: cmd_pairs(sys.argv[2]), "apply": lambda: cmd_apply(sys.argv[2])}[sys.argv[1]]()
