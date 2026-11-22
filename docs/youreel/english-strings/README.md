# Chinese strings in the app (YouReel)

Full record and the upstream-merge procedure: SBI `deploy/studio/ENGLISH-STRINGS.md` (studio docs). This file
describes only the two tables beside it.

Owner's rule (asked since 2026-11-16, brief restated 2026-11-22): **translate all Chinese strings in the app to English,
except the model prompts**, which change only after A/B testing.

- `cjk-strings.tsv`: the index. One row per unique Chinese string constant still in the tree (Python via `ast`,
  docstrings skipped; TS/TSX literals and JSX text, comments stripped) with its kinds (`code`, `prompt?`, `test`) and
  every reference (`file:line`). Made by `python3 scripts/youreel/cjk_index.py scan`.
- `cjk-translations.tsv`: old Chinese -> English, one row per translated string (1,514 on 2026-11-22), taken from the
  change itself (`cjk_index.py pairs BASE`: each changed file's string constants before and after, lined up).

**After every upstream merge:** run `scan`; for a new Chinese string that a row in `cjk-translations.tsv` covers, apply
it (`cjk_index.py apply`, longest strings first, quoted matches only); translate the rest; keep the exceptions below.

**Kept in Chinese on purpose** (2026-11-22):
- model prompts: `agent_runtime_profile/` (the agent's CLAUDE.*.md, skills, sub-agents), `lib/prompts/`, prompt
  builders and renderers, the system-prompt sections in `server/agent_runtime/options_assembler.py`, agent tool
  descriptions (`server/agent_toolset/*`, `LONG_TASK_NOTE`, `MIGRATION_REFUSAL_NOTE`), pydantic `Field(description=…)`
  in tool and structured-output schemas (e.g. `lib/script/script_models.py`), retry feedback fed back into a prompt
  (`lib/episode/episode_planner.py` `_DraftRejected`, the JSON-schema instruction in `text_backends/base.py`), the
  memory-index hint, `server/draft_repair.py` `_DOCUMENTS`, the image prompts in `scripts/generate_style_thumbnails.py`;
- text that must match stored or external data: project migrations (`lib/project/project_migrations/`), regexes and
  CJK character classes, `"词"` reading-unit comparisons, Jianying transition names (`lib/edit_timeline/transitions.py`),
  the zh->en term table (`lib/catalog/english_display_names.py`), the `action="晋升"` key read by `_action_en`, the
  generated block header matched in CODING_STANDARDS.md, alembic migrations already applied;
- test fixtures and synthetic benchmark data (sample novels, scripts, names).
