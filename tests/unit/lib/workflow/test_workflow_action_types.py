"""Cross-language contract of the `next_action.type` closed set.

The enum is the single source of truth; the frontend union type and the profile's controlled action table are both derived from it, and this guards that the derived results do not drift.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from lib.generation.generation_result import GenerationAction
from lib.project.project_migration_failure import RETRY_MIGRATION_ACTION
from lib.workflow.workflow_state import WorkflowActionType
from server.text_generation import PromptOverwriteRequiredError
from server.tool_runtime import GenerateEpisodeScriptRequest, _prompt_overwrite_problem

REPO = Path(__file__).resolve().parents[4]
FRONTEND_TYPES = REPO / "frontend" / "src" / "types" / "workflow.ts"

_ARRAY_RE = re.compile(r"export const WORKFLOW_ACTION_TYPES = \[(.*?)\] as const;", re.DOTALL)


def _frontend_action_types() -> list[str]:
    match = _ARRAY_RE.search(FRONTEND_TYPES.read_text(encoding="utf-8"))
    assert match is not None, "frontend/src/types/workflow.ts 未导出 WORKFLOW_ACTION_TYPES"
    return re.findall(r'"([^"]+)"', match.group(1))


def test_generation_actions_are_all_dispatchable_next_actions() -> None:
    """When the whole-batch admission decision rejects, problems[0].action becomes next_action.type as is, so the closed set must accommodate it."""

    missing = {action.value for action in GenerationAction} - {action.value for action in WorkflowActionType}

    assert not missing, f"WorkflowActionType 缺少 GenerationAction 取值：{sorted(missing)}"


def test_migration_retry_action_is_in_the_closed_set() -> None:
    """A project whose upgrade failed reports only this one action; decoupling it from the closed set would make the status query unusable as a whole."""

    assert WorkflowActionType.RETRY_PROJECT_MIGRATION.value == RETRY_MIGRATION_ACTION


def test_frontend_union_matches_the_backend_enum() -> None:
    """The frontend dispatches actions by this closed set; missing one means the UI describes a step the backend explicitly gave as an unknown action."""

    assert _frontend_action_types() == [action.value for action in WorkflowActionType]


PROFILE_ACTION_READERS = (
    "agent_runtime_profile/.claude/skills/video-workflow/references/workflow-plan.md",
    "agent_runtime_profile/.claude/skills/generate-script/SKILL.md",
)


@pytest.mark.parametrize("relative_path", PROFILE_ACTION_READERS)
def test_author_prompts_action_is_mirrored_in_the_profile(relative_path: str) -> None:
    """Filling in prompts is a next action: the action table must be able to route it, and the generate-script skill must state its call contract."""
    md = (REPO / relative_path).read_text(encoding="utf-8")

    assert f"`{WorkflowActionType.AUTHOR_PROMPTS.value}`" in md, (
        f"{WorkflowActionType.AUTHOR_PROMPTS.value} 未在 {relative_path} 中找到（漂移）"
    )


def _author_prompts_section(md: str) -> str:
    """Take the subsection whose heading names the ``author_prompts`` action, up to the next heading of the same or higher level."""
    action = f"`{WorkflowActionType.AUTHOR_PROMPTS.value}`"
    match = re.search(rf"^### [^\n]*{re.escape(action)}[^\n]*\n(.*?)(?=^#{{1,3}} |\Z)", md, re.DOTALL | re.MULTILINE)
    assert match is not None, f"generate-script skill 没有以 {action} 为标题的小节"
    return match.group(1)


def test_generate_script_skill_pins_the_author_prompts_contract() -> None:
    """The parameters and problem codes named in the fill-in-prompts subsection all come from the request model and tool problems: renaming or deleting a field without updating the skill turns red.

    Fill gaps by default, ``entry_ids`` only scopes, ``rewrite`` explicitly rewrites, confirm via ``overwrite_revision`` before overwriting:
    these rules land on parameters; the removed ``scope`` is rejected by the request model and must not appear in the skill either.
    """
    md = (REPO / "agent_runtime_profile/.claude/skills/generate-script/SKILL.md").read_text(encoding="utf-8")
    section = _author_prompts_section(md)
    fields = GenerateEpisodeScriptRequest.model_fields
    overwrite_code = _prompt_overwrite_problem(PromptOverwriteRequiredError("", {"revision": "r"})).code

    assert fields["rewrite"].default is False, "省略 rewrite 的请求须走默认补缺"
    for field in ("entry_ids", "rewrite", "overwrite_revision"):
        assert field in fields, field
        assert f"`{field}" in section, field
    assert f"`{overwrite_code}`" in section
    with pytest.raises(ValidationError):
        GenerateEpisodeScriptRequest.model_validate({"episode_id": 1, "scope": "all"})
    assert "scope" not in md
