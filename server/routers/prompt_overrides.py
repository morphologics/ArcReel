"""YouReel: prompt template overrides (owner 2026-11-29; SBI deploy/studio/PROMPT-TEMPLATE-EDITOR.md).

Director's admin edits the studio's prompt templates and pushes them here. An override replaces one template or partial
file of one language, for all members (common) or one project (A/B trials); upstream's templates/ is never changed.
Every save is checked by loading the whole merged set with the studio's own loader (Jinja syntax, slots, variant
families), protected files cannot be overridden, and strings the code matches are reported when an edit drops them.

Route prefix: /api/v1/prompt-overrides (behind the engine token like every /api/v1 route).
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from lib.prompts.prompt_templates import TemplateError
from lib.prompts.prompt_templates.builtin import (
    TEMPLATE_DIRECTORIES,
    build_registry,
    checked_template_language,
    common_overrides_dir,
    project_overrides_dir,
    reload_overrides,
    source_sha,
)

router = APIRouter(prefix="/prompt-overrides")

# strings the code writes into prompts or matches (TEMPLATES_EN.md): an edit that drops one is reported
CODE_MARKERS = ("【待编写】", "图N", "@图片", "@音频", "竖屏构图", "横屏构图", "｛｝")
# Chinese left in a file (owner 2026-11-30: a "contains Chinese" filter in the editor): CJK ideographs on a line once the
# strings the code writes or matches are taken out, since those stay Chinese in the English set on purpose
_CODE_STRINGS = re.compile(r"【待编写】|@图片N?\d*|@音频N?\d*|图N|图\d+|竖屏构图|横屏构图|｛｝")
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def chinese_lines(text: str) -> int:
    """How many lines hold Chinese beyond the code-matched strings."""
    return sum(1 for line in text.split("\n") if _CJK.search(_CODE_STRINGS.sub("", line)))


def token_lines(text: str) -> int:
    """How many lines hold a code-matched Chinese token (owner 2026-11-30: the editor's "Contains Chinese tokens"
    filter, to see tokens until they are phased out and catch any that come in with upstream merges)."""
    return sum(1 for line in text.split("\n") if _CODE_STRINGS.search(line))
MAX_SOURCE = 200_000


def _language(value: str) -> str:
    try:
        return checked_template_language(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _base_file(language: str, path: str) -> Path:
    """The built-in file `path` names (relative, .md, inside the template folder); 422 / 404 otherwise."""
    if not path.endswith(".md") or path.startswith("/") or ".." in Path(path).parts:
        raise HTTPException(status_code=422, detail=f"not a template path: {path!r}")
    root = TEMPLATE_DIRECTORIES[language].resolve()
    file = (root / path).resolve()
    if not file.is_relative_to(root) or not file.is_file():
        raise HTTPException(status_code=404, detail=f"no template file {path!r} in {language}")
    return file


def _project_name(project: str | None) -> str | None:
    if not project:
        return None
    if "/" in project or project in (".", "..") or not project.strip():
        raise HTTPException(status_code=422, detail=f"not a project name: {project!r}")
    from lib.infra.app_data_dir import app_data_dir

    if not (app_data_dir() / "projects" / project / "project.json").is_file():
        raise HTTPException(status_code=404, detail=f"no project {project!r}")
    return project


def _front(text: str) -> dict[str, Any]:
    if text.startswith("---\n") and "\n---\n" in text[4:]:
        try:
            return yaml.safe_load(text[4:].split("\n---\n", 1)[0]) or {}
        except yaml.YAMLError:
            return {}
    return {}


def _override_file(language: str, path: str, project: str | None) -> Path:
    base = project_overrides_dir(language, project) if project else common_overrides_dir(language)
    return base / path


def _read(file: Path) -> str | None:
    return file.read_text(encoding="utf-8") if file.is_file() else None


def _write_atomic(file: Path, text: str) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_suffix(file.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(file)


class OverrideIn(BaseModel):
    language: str
    path: str = Field(max_length=300)
    source: str = Field(max_length=MAX_SOURCE)
    project: str | None = Field(default=None, max_length=191)


def _check(body: OverrideIn) -> tuple[str, Path, str | None, list[str]]:
    """Validate an edit; returns (language, base file, project, warnings). Raises HTTPException 422 with the loader's
    message when the merged set does not load. Blocking."""
    language = _language(body.language)
    base = _base_file(language, body.path)
    project = _project_name(body.project)
    base_text = base.read_text(encoding="utf-8")
    if _front(base_text).get("protected") is True:
        raise HTTPException(status_code=422, detail=f"{body.path} is protected: it cannot be overridden")
    try:
        build_registry(language, project, replace={body.path: body.source})
    except TemplateError as exc:
        raise HTTPException(status_code=422, detail=f"does not load: {exc}") from exc
    warnings = [f"drops {m!r}, which the code writes or matches" for m in CODE_MARKERS if m in base_text and m not in body.source]
    return language, base, project, warnings


@router.get("/files")
async def list_files(language: str = Query("zh"), project: str | None = Query(None)) -> dict:
    """Every template and partial file of a language: whether it is protected, its id, the overrides on it, and how many
    lines of the text in force still hold Chinese (code-matched strings aside)."""
    language = _language(language)

    def run() -> list[dict]:
        proj = _project_name(project)
        root = TEMPLATE_DIRECTORIES[language]
        out = []
        for file in sorted(root.rglob("*.md")):
            rel = file.relative_to(root).as_posix()
            text = file.read_text(encoding="utf-8")
            front = _front(text)
            common = _read(_override_file(language, rel, None))
            mine = _read(_override_file(language, rel, proj)) if proj else None
            out.append({
                "path": rel, "kind": "partial" if rel.startswith("partials/") else "template",
                "id": front.get("id"), "title": front.get("title"), "category": front.get("category"),
                "protected": front.get("protected") is True, "base_sha": source_sha(text),
                "common_sha": source_sha(common) if common is not None else None,
                "project_sha": source_sha(mine) if mine is not None else None,
                "chinese_lines": chinese_lines(in_force := mine if mine is not None else common if common is not None else text),
                "token_lines": token_lines(in_force),
            })
        return out

    return {"language": language, "project": project, "files": await asyncio.to_thread(run)}


@router.get("/search")
async def search(language: str = Query("zh"), q: str = Query(..., min_length=1, max_length=200),
                 project: str | None = Query(None), limit: int = Query(5, ge=1, le=50)) -> dict:
    """Free-form search in the text in force (the project's override, else the common one, else the built-in file):
    every word must appear in a file (any case); per file the matching lines (up to `limit`) with line numbers. The
    whole set is a few hundred KB, read per search; no index needed (owner 2026-11-29: "if slow, we could add fulltext
    index")."""
    language = _language(language)
    words = [w.lower() for w in q.split() if w]

    def run() -> list[dict]:
        proj = _project_name(project)
        root = TEMPLATE_DIRECTORIES[language]
        out = []
        for file in sorted(root.rglob("*.md")):
            rel = file.relative_to(root).as_posix()
            text = _read(_override_file(language, rel, proj)) if proj else None
            if text is None:
                text = _read(_override_file(language, rel, None))
            if text is None:
                text = file.read_text(encoding="utf-8")
            lower = text.lower()
            if not all(w in lower for w in words):
                continue
            lines = [(i + 1, line) for i, line in enumerate(text.split("\n")) if any(w in line.lower() for w in words)]
            out.append({"path": rel, "hits": sum(lower.count(w) for w in words),
                        "lines": [{"line": n, "text": line.strip()[:300]} for n, line in lines[:limit]]})
        return out

    started = time.monotonic()
    results = await asyncio.to_thread(run)
    return {"language": language, "q": q, "files": results,
            "ms": round((time.monotonic() - started) * 1000)}


@router.get("/source")
async def get_source(language: str = Query(...), path: str = Query(...), project: str | None = Query(None)) -> dict:
    """The built-in text of one file, its common and project overrides, and what applies."""
    language = _language(language)

    def run() -> dict:
        base = _base_file(language, path)
        proj = _project_name(project)
        base_text = base.read_text(encoding="utf-8")
        common = _read(_override_file(language, path, None))
        mine = _read(_override_file(language, path, proj)) if proj else None
        effective = mine if mine is not None else common if common is not None else base_text
        return {"language": language, "path": path, "project": proj, "protected": _front(base_text).get("protected") is True,
                "base": base_text, "base_sha": source_sha(base_text), "common": common, "project_override": mine,
                "effective": effective, "layer": "project" if mine is not None else "common" if common is not None else "built-in"}

    return await asyncio.to_thread(run)


@router.post("/check")
async def check(body: OverrideIn) -> dict:
    """Check an edit without saving it."""
    def run() -> dict:
        _, base, _, warnings = _check(body)
        return {"ok": True, "warnings": warnings, "base_sha": source_sha(base.read_text(encoding="utf-8"))}

    return await asyncio.to_thread(run)


@router.put("")
async def save(body: OverrideIn) -> dict:
    """Save an override (checked first), then rebuild the registry of its layer."""

    def run() -> dict:
        language, base, project, warnings = _check(body)
        _write_atomic(_override_file(language, body.path, project), body.source)
        reload_overrides(language, project)
        return {"ok": True, "language": language, "path": body.path, "project": project, "sha": source_sha(body.source),
                "base_sha": source_sha(base.read_text(encoding="utf-8")), "warnings": warnings}

    return await asyncio.to_thread(run)


@router.delete("")
async def remove(language: str = Query(...), path: str = Query(...), project: str | None = Query(None)) -> dict:
    """Remove an override (back to the layer below), then rebuild the registry of its layer."""
    language = _language(language)

    def run() -> dict:
        _base_file(language, path)
        proj = _project_name(project)
        file = _override_file(language, path, proj)
        existed = file.is_file()
        if existed:
            file.unlink()
        reload_overrides(language, proj)
        return {"ok": True, "removed": existed}

    return await asyncio.to_thread(run)
