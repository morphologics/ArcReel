"""YouReel (owner 2026-11-29): render the studio's real prompts from real projects, once with the Chinese templates and
once with the English ones, so each prompt term can be read in its whole context with sample script data.

Not a check of behaviour: a render run that only works on Staging. It copies four test projects from Staging's data
folder (/app/projects/projects, the Docker volume) into the test's own temporary data folder and renders there, so the real
projects are never touched; nothing is sent to a model (the script steps run as dry runs, the shot and asset prompts
through the preview routes). Anywhere the projects are missing (CI, a clean checkout) the test is skipped.

Output: tests/.prompt-renders/<project>__<step>__<zh|en>.txt and an index.tsv (kept out of git by .git/info/exclude).

Extra projects (owner 2026-11-29: a production cloned to Staging for analysis, or unpacked from its export zip into
tests/.prompt-render-sources/<name>/ when Staging's import refuses it): list them in
tests/.prompt-render-projects.txt (kept out of git), one per line: ``<project name> [episode] [shot id …]``. For each,
the script plan step of its mode, prompt authoring and the shot prompts for the shots named (else the episode's first
shot), and <project>__shot_analysis.tsv: every shot's length, the words of its spoken lines, the estimated speaking time,
the spare seconds, and whether breathing / sighs appear in its ambiance audio or action.
Run on Staging:  sudo studio-sudo-ops pytest tests/unit/lib/prompts/prompt_templates/test_render_prompts_zh_en.py
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

import pytest

from lib.prompts.prompt_templates.builtin import use_template_language

REAL_DATA = Path("/app/projects/projects")   # Staging data root /app/projects; its projects in projects/
OUT = Path(__file__).resolve().parents[4] / ".prompt-renders"
LANGUAGES = ("zh", "en")

# The test projects on Staging (deploy/studio docs): drama storyboard, narration, drama reference video, ad storyboard.
DRAMA = "broken-mirror-e5ee1154"            # BM Scratch
NARRATION = "mucho-demo-02c5cdb0"           # Mucho Demo
REFERENCE = "probe-reference-mode-pip-37a9c4e9"
AD = "probe-ad-template-render-a4c0f576"
PROJECTS = (DRAMA, NARRATION, REFERENCE, AD)

EXTRA_LIST = Path(__file__).resolve().parents[4] / ".prompt-render-projects.txt"
# projects unpacked from an export zip (when Staging's import refuses one): tests/.prompt-render-sources/<name>/
EXTRA_SOURCES = Path(__file__).resolve().parents[4] / ".prompt-render-sources"


def _project_source(name: str) -> Path | None:
    for root in (REAL_DATA, EXTRA_SOURCES):
        if (root / name / "project.json").exists():
            return root / name
    return None
BREATH = r"sigh|breath|exhal|inhal|gasp|pant|叹气|叹息|呼吸|喘|吸气|呼气"


def _extra_projects() -> list[tuple[str, int | None, tuple[str, ...]]]:
    if not EXTRA_LIST.exists():
        return []
    out = []
    for line in EXTRA_LIST.read_text(encoding="utf-8").splitlines():
        parts = line.split("#", 1)[0].split()
        if not parts:
            continue
        episode = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        shots = tuple(parts[2:] if episode is not None else parts[1:])
        out.append((parts[0], episode, shots))
    return out


pytestmark = pytest.mark.skipif(
    not all((REAL_DATA / p / "project.json").exists() for p in PROJECTS),
    reason="render run for Staging only: the test projects are not in /app/projects/projects",
)


def _first_episode(project_dir: Path) -> int:
    import json

    episodes = json.loads((project_dir / "project.json").read_text(encoding="utf-8")).get("episodes") or []
    return int(episodes[0]["episode"]) if episodes else 1


def _first_shot(project_dir: Path, episode: int) -> tuple[str, str] | None:
    """(script file name, first entry id) of an episode's final script, when it has one."""
    import json

    project = json.loads((project_dir / "project.json").read_text(encoding="utf-8"))
    entry = next((e for e in project.get("episodes") or [] if e.get("episode") == episode), None)
    path = project_dir / (entry or {}).get("script_file", f"scripts/episode_{episode}.json")
    if not path.exists():
        return None
    script = json.loads(path.read_text(encoding="utf-8"))
    items = script.get("scenes") or script.get("segments") or script.get("shots") or script.get("units") or []
    if not items:
        return None
    first = items[0]
    item_id = first.get("scene_id") or first.get("segment_id") or first.get("shot_id") or first.get("unit_id")
    return path.name, item_id


def test_render_prompts_zh_en():
    from fastapi.testclient import TestClient

    import sqlite3

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from lib.config.resolver import ConfigResolver
    from lib.project.project_manager import get_project_manager, reset_project_manager_for_tests
    from server.text_generation import (
        PromptOverwriteRequiredError,
        TextGenerationRequest,
        generate_drama_script_plan,
        generate_episode_script,
        generate_narration_script_plan,
        generate_reference_script_plan,
    )

    extras = [(n, ep, shots) for n, ep, shots in _extra_projects() if _project_source(n)]
    data_root = Path(os.environ["ARCREEL_DATA_DIR"]) / "projects"
    for name in (*PROJECTS, *(n for n, _, _ in extras)):
        shutil.copytree(_project_source(name), data_root / name, dirs_exist_ok=True)
    reset_project_manager_for_tests()
    projects = get_project_manager()
    # the providers, models and their capabilities (allowed shot lengths …) live in Staging's database, not in the
    # test's empty one: a backup copy of it (WAL included, the original untouched) backs the script steps' resolver
    db_copy = data_root.parent / "staging-config.db"
    with sqlite3.connect(f"file:{REAL_DATA.parent / 'arcreel.db'}?mode=ro", uri=True) as source, sqlite3.connect(db_copy) as target:
        source.backup(target)
    resolver = ConfigResolver(async_sessionmaker(create_async_engine(f"sqlite+aiosqlite:///{db_copy}"), expire_on_commit=False))
    OUT.mkdir(exist_ok=True)
    index: list[str] = ["project\tstep\tlanguage\tstatus\tchars\tfile"]

    def save(project: str, step: str, language: str, text: str | None, error: str | None = None) -> None:
        name = f"{project}__{step}__{language}.txt"
        if text is not None:
            (OUT / name).write_text(text, encoding="utf-8")
        status = "ok" if text is not None else f"error: {error}"
        index.append("\t".join([project, step, language, status.replace("\t", " ").replace("\n", " ")[:300],
                                str(len(text or "")), name if text is not None else ""]))

    async def dry_run(step, project: str, **kw) -> str:
        result = await step(TextGenerationRequest(dry_run=True, **kw), project_name=project, projects=projects,
                            config_resolver=resolver)
        return result.message

    script_steps = [
        (DRAMA, "drama_script_plan", generate_drama_script_plan, {}),
        (NARRATION, "narration_script_plan", generate_narration_script_plan, {}),
        (REFERENCE, "reference_script_plan", generate_reference_script_plan, {}),
        (AD, "ad_script", generate_episode_script, {}),
    ]
    for project, step, fn, extra in script_steps:
        episode = _first_episode(data_root / project)
        for language in LANGUAGES:
            try:
                with use_template_language(language):
                    text = asyncio.run(dry_run(fn, project, episode=episode, **extra))
                save(project, step, language, text)
            except Exception as exc:  # a step that cannot run on this project is recorded, not fatal
                save(project, step, language, None, f"{type(exc).__name__}: {exc}")

    # prompt authoring for the first shot of an existing final script (rewrite: these shots already have prompts)
    for project in (DRAMA, NARRATION):
        episode = _first_episode(data_root / project)
        shot = _first_shot(data_root / project, episode)
        for language in LANGUAGES:
            if shot is None:
                save(project, "prompt_authoring", language, None, "no final script")
                continue
            try:
                with use_template_language(language):
                    kw = {"episode": episode, "entry_ids": (shot[1],), "rewrite": True}
                    try:
                        text = asyncio.run(dry_run(generate_episode_script, project, **kw))
                    except PromptOverwriteRequiredError as exc:
                        # the shot already has prompts: pass back the studio's own confirmation token (a dry run
                        # still writes nothing)
                        text = asyncio.run(dry_run(generate_episode_script, project, **kw,
                                                   overwrite_revision=exc.overwrite.get("revision")))
                save(project, "prompt_authoring", language, text)
            except Exception as exc:
                save(project, "prompt_authoring", language, None, f"{type(exc).__name__}: {exc}")

    # the shot prompts and an asset sheet, through the studio's own preview routes with the language header
    from server.app import app

    with TestClient(app) as client:
        for project in (DRAMA, NARRATION):
            episode = _first_episode(data_root / project)
            shot = _first_shot(data_root / project, episode)
            if shot is None:
                continue
            for language in LANGUAGES:
                r = client.get(f"/api/v1/projects/{project}/script-items/{shot[1]}/prompt-preview",
                               params={"script_file": shot[0]}, headers={"X-Prompt-Template-Lang": language})
                if r.status_code != 200:
                    save(project, "shot_prompts", language, None, f"HTTP {r.status_code}: {r.text[:200]}")
                    continue
                body = r.json()
                parts = [f"### storyboard image ({shot[1]})\n\n{body['storyboard_image']['text'] or body['storyboard_image']['unavailable']}",
                         f"### video ({shot[1]})\n\n{body['video']['text'] or body['video']['unavailable']}"]
                save(project, "shot_prompts", language, "\n\n".join(parts))
        import json

        drama = json.loads((data_root / DRAMA / "project.json").read_text(encoding="utf-8"))
        character = next(iter(drama.get("characters") or {}), None)
        if character:
            description = (drama["characters"][character] or {}).get("description") or ""
            for language in LANGUAGES:
                r = client.post(f"/api/v1/projects/{DRAMA}/characters/{character}/prompt-preview",
                                headers={"X-Prompt-Template-Lang": language}, json={"description": description})
                body = r.json() if r.status_code == 200 else None
                save(DRAMA, "asset_sheet_character", language,
                     (body.get("text") or body.get("prompt") or json.dumps(body, ensure_ascii=False)) if body else None,
                     None if body else f"HTTP {r.status_code}: {r.text[:200]}")

    # extra projects: their mode's script plan step, prompt authoring and shot prompts, and a per-shot analysis
    import json
    import re

    breath = re.compile(BREATH, re.I)
    plan_step = {("drama", "storyboard"): generate_drama_script_plan, ("narration", "storyboard"): generate_narration_script_plan}
    with TestClient(app) as client:
        for name, episode, shots in extras:
            project = json.loads((data_root / name / "project.json").read_text(encoding="utf-8"))
            mode = (project.get("content_mode"), project.get("generation_mode"))
            episode = episode or _first_episode(data_root / name)
            step = generate_reference_script_plan if mode[1] == "reference_video" else plan_step.get(mode)
            for language in LANGUAGES:
                if step is None:
                    break
                try:
                    with use_template_language(language):
                        save(name, "script_plan", language, asyncio.run(dry_run(step, name, episode=episode)))
                except Exception as exc:
                    save(name, "script_plan", language, None, f"{type(exc).__name__}: {exc}")
            first = _first_shot(data_root / name, episode)
            script_file = first[0] if first else f"episode_{episode}.json"
            for shot in shots or ((first[1],) if first else ()):
                for language in LANGUAGES:
                    try:
                        with use_template_language(language):
                            kw = {"episode": episode, "entry_ids": (shot,), "rewrite": True}
                            try:
                                text = asyncio.run(dry_run(generate_episode_script, name, **kw))
                            except PromptOverwriteRequiredError as exc:
                                text = asyncio.run(dry_run(generate_episode_script, name, **kw,
                                                           overwrite_revision=exc.overwrite.get("revision")))
                        save(name, f"prompt_authoring_{shot}", language, text)
                    except Exception as exc:
                        save(name, f"prompt_authoring_{shot}", language, None, f"{type(exc).__name__}: {exc}")
                    r = client.get(f"/api/v1/projects/{name}/script-items/{shot}/prompt-preview",
                                   params={"script_file": script_file}, headers={"X-Prompt-Template-Lang": language})
                    if r.status_code == 200:
                        body = r.json()
                        save(name, f"shot_prompts_{shot}", language,
                             f"### storyboard image ({shot})\n\n{body['storyboard_image']['text'] or body['storyboard_image']['unavailable']}"
                             f"\n\n### video ({shot})\n\n{body['video']['text'] or body['video']['unavailable']}")
                    else:
                        save(name, f"shot_prompts_{shot}", language, None, f"HTTP {r.status_code}: {r.text[:200]}")
            # every shot: length against its spoken lines, and breathing in the prompts
            rows = ["episode\tshot\tseconds\twords\tspeech_seconds_est\tspare_seconds\tutterances\tbreath_in_ambiance_audio\tbreath_in_action\tambiance_audio"]
            for entry in project.get("episodes") or []:
                path = data_root / name / entry.get("script_file", "")
                if not path.is_file():
                    continue
                script = json.loads(path.read_text(encoding="utf-8"))
                for item in script.get("scenes") or script.get("segments") or []:
                    lines = item.get("utterances") or []
                    words = sum(len((u.get("text") or "").split()) for u in lines)
                    seconds = item.get("duration_seconds") or 0
                    est = round(words / 2.5, 1)          # English read aloud: about 2.5 words a second
                    vp = item.get("video_prompt") if isinstance(item.get("video_prompt"), dict) else {}
                    audio, action = vp.get("ambiance_audio") or "", vp.get("action") or ""
                    kinds = ",".join(sorted({u.get("kind", "") for u in lines})) or "-"
                    rows.append("\t".join(str(x) for x in (entry.get("episode"), item.get("scene_id") or item.get("segment_id"),
                        seconds, words, est, round(seconds - est, 1), kinds, int(bool(breath.search(audio))),
                        int(bool(breath.search(action))), audio.replace("\t", " ").replace("\n", " ")[:300])))
            (OUT / f"{name}__shot_analysis.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")

    (OUT / "index.tsv").write_text("\n".join(index) + "\n", encoding="utf-8")
    assert any(line.split("\t")[3] == "ok" for line in index[1:]), "nothing rendered: see index.tsv"
