"""Review checkpoint for asset sheets and storyboard images: the machine contracts hard-coded in the skill and the image review subagent must match the code's source of truth.

The subagent name is constrained by name by the access policy and the skill dispatches by that name; if either changes and the .md does not follow, the main Agent cannot dispatch the image review subagent,
or the subagent loses its read-only constraint.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from server.agent_runtime.agent_access_policy import AgentAccessPolicy
from server.media_tools.image_review import MAX_IMAGES_PER_CALL

REPO = Path(__file__).resolve().parents[2]
PROFILE = REPO / "agent_runtime_profile"
REVIEWER = PROFILE / ".claude/agents/review-images.md"
IMAGE_REVIEW_REFERENCE = PROFILE / ".claude/references/image-review.md"
CHECKPOINT = "审核检查点：审图"


def _section(text: str, heading: str) -> str:
    """Take the body of a ``##`` section, up to the next ``##``."""

    start = text.index(f"## {heading}\n")
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


def _frontmatter(path: Path) -> dict[str, object]:
    _, frontmatter, _ = path.read_text(encoding="utf-8").split("---", 2)
    return yaml.safe_load(frontmatter)


def _reviewer_name() -> str:
    return str(_frontmatter(REVIEWER)["name"])


def test_review_images_definition_grants_exactly_the_tools_the_access_policy_allows() -> None:
    """The frontmatter tools are narrowed by the CLI and the access policy rejects again in the hook; if the two lists differ, one layer always stops working."""

    meta = _frontmatter(REVIEWER)
    tools = {tool.strip() for tool in str(meta["tools"]).split(",")}

    assert meta["name"] in AgentAccessPolicy.READ_ONLY_SUBAGENT_TOOLS
    assert tools == AgentAccessPolicy.READ_ONLY_SUBAGENT_TOOLS[str(meta["name"])]


def test_reviewer_batches_by_the_per_call_image_limit() -> None:
    assert ".claude/references/image-review.md" in REVIEWER.read_text(encoding="utf-8")
    assert f"一次最多 {MAX_IMAGES_PER_CALL} 张" in IMAGE_REVIEW_REFERENCE.read_text(encoding="utf-8")


@pytest.mark.parametrize("skill", ["generate-assets", "generate-storyboard"])
def test_generation_checkpoint_dispatches_the_reviewer_and_leaves_regeneration_to_the_user(skill: str) -> None:
    text = (PROFILE / ".claude/skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    checkpoint = _section(text, CHECKPOINT)
    workflow = _section(text, "工作流程")

    assert f"`{_reviewer_name()}`" in checkpoint
    assert f"「{CHECKPOINT}」" in workflow
    for part in ("AskUserQuestion", "用户确认前"):
        assert part in checkpoint, part


@pytest.mark.parametrize(
    ("variant", "stages"),
    [
        (
            "SKILL.drama.md",
            ["`generate_asset_sheets`：本集资产图", "`generate_storyboards` / `generate_grid`：分镜图生成"],
        ),
        (
            "SKILL.narration.md",
            ["`generate_asset_sheets`：本集资产图", "`generate_storyboards` / `generate_grid`：分镜图生成"],
        ),
        ("SKILL.ad.md", ["`generate_asset_sheets`：生成本集资产图", "`generate_storyboards`：生成分镜图"]),
    ],
)
def test_workflow_image_stages_route_to_the_generation_checkpoint(variant: str, stages: list[str]) -> None:
    """In the orchestrated flow, after asset sheets and storyboard images are generated they also go through the same review checkpoint, instead of only handing the generation summary to the user."""

    text = (PROFILE / ".claude/skills/video-workflow" / variant).read_text(encoding="utf-8")
    for stage in stages:
        section = _section(text, stage)
        assert f"`{_reviewer_name()}`" in section, stage
        assert f"「{CHECKPOINT}」" in section, stage
