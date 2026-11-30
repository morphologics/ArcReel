"""Behavior tests of the episode planning service (mocked text backend, no real LLM).

Only external behavior is asserted: ledger contents, derived files, the planning start derived from the ledger,
errors and the returned summary; the prompt is pinned only under an explicit verbatim compatibility contract, and the
number of internal calls is asserted only for retry semantics.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import unicodedata
from collections.abc import Callable
from pathlib import Path

import pytest

import lib.script.script_review as script_review
from lib.backends.providers import CallPurpose
from lib.backends.text_backends.base import StructuredOutputExhaustedError, TextGenerationResult
from lib.episode.episode_ledger import SOURCE_FINGERPRINTS_KEY
from lib.episode.episode_planner import (
    EpisodePlanner,
    EpisodePlanningError,
    NarrationPlanDraft,
    NoCutPointError,
    PlanningConflictError,
    PlanningOutputTruncatedError,
    _DraftRejected,
    _find_all_overlapping,
)
from lib.episode.episode_reset import EpisodeResetResult, reset_episode_planning
from lib.episode.episode_sources import discover_sources as _real_discover_sources
from lib.episode.episode_sources import planning_start, source_snapshot_path
from lib.infra.text_metrics import count_reading_units
from tests.fakes import FakeTextGenerator

# Source text: three plot sections, sentences never repeat, so anchors can be located uniquely
SOURCE = (
    "第一章 山村少年。李恒在山村长大，自幼习得吐纳之法。"
    "一日他在后山偶得一枚古玉，玉中藏着剑诀。"
    "第二章 下山。李恒辞别师父，踏上去往青云城的路。"
    "城门口他撞见了被追杀的少女。"
    "第三章 风波。少女身份成谜，李恒被卷入漩涡之中。"
)

ANCHOR_EP1 = "玉中藏着剑诀。"
ANCHOR_EP2 = "被追杀的少女。"
ANCHOR_EP3 = "卷入漩涡之中。"

#: A three-episode draft that consumes the whole source in one go, shared by tests of several "source exhausted" paths.
_THREE_EPISODE_DRAFT = [
    {"title": "甲", "hook": "甲", "end_anchor": ANCHOR_EP1},
    {"title": "乙", "hook": "乙", "end_anchor": ANCHOR_EP2},
    {"title": "丙", "hook": "丙", "end_anchor": ANCHOR_EP3},
]

#: The prompt line when neither source of the target volume is set, pinning the current "use your own judgment"
#: wording verbatim.
_TARGET_VOLUME_UNSET_LINE = "- 每集目标体量：未设置，请按短视频节奏自行把握（以剧情弧完整优先）"


def _expected_planning_prompt(
    target_volume_line: str, *, content_mode: str = "narration", source_kind: str = "novel"
) -> str:
    """Fully pin the existing planning prompt apart from the three target-volume sources."""
    screenplay = source_kind == "screenplay"
    if screenplay:
        lines = [
            "你是短视频分集规划师。下面是作者已写好的成品剧本片段，请保留作者原有的分集结构，直接提取而非重新切分。"
        ]
    else:
        lines = [
            "你是短视频分集规划师。请把下面的小说原文片段切分为若干集，每一集都必须是一个完整的剧情弧，",
            "并在集尾留下让观众想看下一集的钩子。",
        ]
    lines += [
        "",
        "# 项目信息",
        f"- 创作类型：{'剧情演绎（drama）' if content_mode == 'drama' else '旁白/解说（narration）'}",
        target_volume_line,
        # 64000-token cap: drama gets 64 episodes per batch, narration 160 per batch
        f"- 本批最多规划 {64 if content_mode == 'drama' else 160} 集",
        "",
        "# 切分规则",
        "- 每一集给出 title（吸引人的短标题）、hook（集尾钩子说明：为何在此处切分、给观众留下了什么悬念）、",
        "  end_anchor（本集结尾处的原文片段，10～30 个字符，必须从下方原文中逐字摘抄、含标点，且在整段原文中唯一出现；",
        "  本集内容 = 上一集结尾之后到该片段末尾为止的全部原文）。",
    ]
    if screenplay:
        lines.append(
            "- 剧本自带分集时照用作者的分集：一集 = 从本集开头到下一集开头之前的全部文字，"
            "作者写在两集开头之间的文字都归属前一集，end_anchor 取这段文字末尾的原文片段；"
            "title / hook 也取自剧本（作者写明的集标题、集尾钩子）。"
            "剧本未分集时按完整剧情弧切分，每一集都是一个完整的故事段落。"
        )
    if content_mode == "drama":
        lines.append(
            "- 每一集另给出 story_beats（本集故事节点列表，按顺序）"
            "与 next_episode_teaser（下集预告语；最后一集若后续未知可为 null）"
            + ("；剧本已写明本集节点 / 下集预告时照搬其原文，未写明再自行提炼。" if screenplay else "。")
        )
    lines += [
        "- 各集按顺序排列，end_anchor 位置必须严格递增（范围连续、不重叠、不留空洞）。",
        "- 这段原文已包含全文结尾：请规划到结尾，最后一集的 end_anchor 取全文结尾处的片段，不要留尾巴。",
        "- 如果本段原文中找不到任何剧情弧完整的切分点，请返回空的 episodes 列表，切勿强行切分。",
        "- 只输出符合 schema 的 JSON，不要输出其他内容。",
        "",
        "# 剧本原文片段" if screenplay else "# 小说原文片段",
        "---",
        SOURCE,
        "---",
    ]
    return "\n".join(lines)


def _end_of(anchor: str, text: str = SOURCE) -> int:
    return text.index(anchor) + len(anchor)


class _FakeTextGenerator:
    """TextGenerator double that replays preset responses in order and records each request."""

    def __init__(self, responses: list[str], *, planning_output_budget: int = 64000):
        self._responses = list(responses)
        self.requests = []
        self.model = "fake-model"
        self.planning_output_budget = planning_output_budget

    async def generate(self, request, project_name=None):
        self.requests.append(request)
        if not self._responses:
            raise AssertionError("FakeTextGenerator 预置响应已耗尽")
        text = self._responses.pop(0)
        return TextGenerationResult(text=text, provider="fake", model="fake-model")


def _write_project(
    tmp_path: Path,
    *,
    content_mode: str = "narration",
    episodes: list | None = None,
    extra: dict | None = None,
    source_text: str = SOURCE,
    whole_source: tuple[str, ...] = ("novel.txt",),
    source_kinds: tuple[str, ...] | None = None,
) -> Path:
    """``source_kinds`` correspond one-to-one with ``whole_source`` and are recorded on the whole-book source list items;
    not recorded by default.
    """
    project_dir = tmp_path / "projects" / "demo-proj"
    (project_dir / "source").mkdir(parents=True)
    project = {
        "schema_version": 3,
        "title": "测试项目",
        "content_mode": content_mode,
        "generation_mode": "storyboard",
        "characters": {},
        "scenes": {},
        "props": {},
        "episodes": episodes or [],
        "whole_source_files": [
            {"source_file": f"source/{name}", **({} if source_kinds is None else {"source_kind": source_kinds[i]})}
            for i, name in enumerate(whole_source)
        ],
    }
    if extra:
        project.update(extra)
    (project_dir / "project.json").write_text(json.dumps(project, ensure_ascii=False), encoding="utf-8")
    (project_dir / "source" / "novel.txt").write_text(source_text, encoding="utf-8")
    return project_dir


def _load_project(project_dir: Path) -> dict:
    return json.loads((project_dir / "project.json").read_text(encoding="utf-8"))


async def _rewrite_project_elsewhere(project_dir: Path, mutate: Callable[[dict], None]) -> str:
    """Simulate another writer rewriting project.json during the model call; returns the full rewritten text.

    The other writer is not on the event loop of the call under test, so the rewrite goes on a worker thread.
    """

    def _rewrite() -> str:
        project = _load_project(project_dir)
        mutate(project)
        text = json.dumps(project, ensure_ascii=False)
        (project_dir / "project.json").write_text(text, encoding="utf-8")
        return text

    return await asyncio.to_thread(_rewrite)


def _plan_response(episodes: list[dict]) -> str:
    return json.dumps({"episodes": episodes}, ensure_ascii=False)


class TestFindAllOverlapping:
    def test_collects_overlapping_starts(self):
        assert _find_all_overlapping("aaaa", "aaa") == [0, 1]

    def test_empty_needle_returns_empty_without_hanging(self):
        # Defensive boundary for an empty needle: return [] directly without sliding position by position (the caller's anchor
        # is constrained by min_length=2)
        assert _find_all_overlapping("abcabc", "") == []
        assert _find_all_overlapping("", "") == []


class TestParseDraft:
    """解析层的拒绝行为：两类失败都要变成可回传给模型的 _DraftRejected，且诊断日志仅含摘要。"""

    def test_rejects_malformed_json_with_unescaped_quote(self, caplog):
        """字符串里带未转义引号 → 非法 JSON，拒绝并记录响应长度。"""
        raw = '{"episodes": [{"title": "他说"你好"", "hook": "h", "end_anchor": "锚点"}]}'

        with (
            caplog.at_level("WARNING", logger="lib.episode.episode_planner"),
            pytest.raises(_DraftRejected) as exc_info,
        ):
            EpisodePlanner._parse_draft(raw, NarrationPlanDraft)

        assert "不是合法 JSON" in exc_info.value.reasons[0]
        assert "你好" not in caplog.text
        assert f"response_chars={len(raw)}" in caplog.text

    def test_rejects_bare_episode_dict_at_top_level(self, caplog):
        """A bare episode object at the top level (missing the episodes wrapper) -> structural error; reject rather than
        mechanically adding the wrapper.
        """
        raw = json.dumps({"合成字段标记": ANCHOR_EP1}, ensure_ascii=False)

        with (
            caplog.at_level("WARNING", logger="lib.episode.episode_planner"),
            pytest.raises(_DraftRejected) as exc_info,
        ):
            EpisodePlanner._parse_draft(raw, NarrationPlanDraft)

        assert "不符合 schema" in exc_info.value.reasons[0]
        assert "episodes" in exc_info.value.reasons[0]
        assert ANCHOR_EP1 not in caplog.text
        assert "合成字段标记" not in caplog.text
        assert "episodes" in caplog.text
        assert f"response_chars={len(raw)}" in caplog.text

    def test_accepts_wrapped_episodes(self):
        raw = _plan_response([{"title": "山村少年", "hook": "h", "end_anchor": ANCHOR_EP1}])
        draft = EpisodePlanner._parse_draft(raw, NarrationPlanDraft)
        assert [ep.end_anchor for ep in draft.episodes] == [ANCHOR_EP1]


class TestPlan:
    async def test_create_declares_episode_planning_purpose(self, tmp_path: Path, monkeypatch) -> None:
        captured: dict[str, object] = {}
        generator = _FakeTextGenerator([])

        async def fake_create(task_type, project_name=None, *, purpose):
            captured.update(task_type=task_type, project_name=project_name, purpose=purpose)
            return generator

        monkeypatch.setattr("lib.episode.episode_planner.TextGenerator.create", fake_create)

        planner = await EpisodePlanner.create(tmp_path / "demo")

        assert planner.project_name == "demo"
        assert captured["purpose"] is CallPurpose.EPISODE_PLANNING

    async def test_plan_writes_ledger_derives_files_and_advances_cursor(self, tmp_path: Path):
        project_dir = _write_project(tmp_path)
        fake = _FakeTextGenerator(
            [
                _plan_response(
                    [
                        {"title": "古玉藏诀", "hook": "玉中剑诀来历成谜", "end_anchor": ANCHOR_EP1},
                        {"title": "城门遇袭", "hook": "少女为何被追杀", "end_anchor": ANCHOR_EP2},
                    ]
                )
            ]
        )
        planner = EpisodePlanner(project_dir, generator=fake)

        result = await planner.plan()

        project = _load_project(project_dir)
        eps = project["episodes"]
        assert [e["episode"] for e in eps] == [1, 2]
        assert eps[0]["title"] == "古玉藏诀"
        assert eps[0]["hook"] == "玉中剑诀来历成谜"
        assert eps[0]["ledger_status"] == "planned"
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": _end_of(ANCHOR_EP1)}
        assert eps[1]["source_range"] == {
            "source_file": "source/novel.txt",
            "start": _end_of(ANCHOR_EP1),
            "end": _end_of(ANCHOR_EP2),
        }
        assert eps[0]["source_origin"] == "whole_source"
        assert "planning_cursor" not in project
        assert result.cursor == {"source_file": "source/novel.txt", "offset": _end_of(ANCHOR_EP2)}
        assert planning_start(project, _real_discover_sources(project_dir, project)) == (
            "source/novel.txt",
            _end_of(ANCHOR_EP2),
        )
        snapshot = source_snapshot_path(project_dir, "source/novel.txt")
        assert snapshot.read_text(encoding="utf-8") == SOURCE

        ep1 = (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8")
        ep2 = (project_dir / "source" / "episode_2.txt").read_text(encoding="utf-8")
        assert ep1 == SOURCE[: _end_of(ANCHOR_EP1)]
        assert ep2 == SOURCE[_end_of(ANCHOR_EP1) : _end_of(ANCHOR_EP2)]

        assert [s.episode for s in result.episodes] == [1, 2]
        assert result.episodes[0].title == "古玉藏诀"
        assert result.episodes[0].hook == "玉中剑诀来历成谜"
        assert result.episodes[0].reading_units > 0
        assert result.source_exhausted is False

    async def test_plan_summary_carries_first_and_last_sentence_of_each_episode(self, tmp_path: Path):
        """Multi-episode batch: each episode summary includes the first and last sentence of its source text, sliced from the
        ledger's source range.
        """
        project_dir = _write_project(tmp_path)
        fake = _FakeTextGenerator([_plan_response(_THREE_EPISODE_DRAFT)])

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert [(s.first_sentence, s.last_sentence) for s in result.episodes] == [
            ("第一章 山村少年。", "一日他在后山偶得一枚古玉，玉中藏着剑诀。"),
            ("第二章 下山。", "城门口他撞见了被追杀的少女。"),
            ("第三章 风波。", "少女身份成谜，李恒被卷入漩涡之中。"),
        ]

    async def test_plan_summary_splits_screenplay_lines_and_truncates_long_sentences(self, tmp_path: Path):
        """Split sentences by line and sentence-ending punctuation; an overlong first sentence keeps its start, an overlong last
        sentence keeps its end, with the cut marked by an ellipsis.
        """
        long_head = "序幕" + "风" * 100 + "。"
        long_tail = "终" + "雨" * 100 + "落幕了。"
        source = f"\n  {long_head}\n角色甲：「你来了？」\n角色乙：好。\n{long_tail}\n\n第二集\n角色甲：再见！\n"
        project_dir = _write_project(tmp_path, source_text=source)
        fake = _FakeTextGenerator(
            [
                _plan_response(
                    [
                        {"title": "甲", "hook": "甲", "end_anchor": "雨雨雨雨雨雨雨雨雨落幕了。"},
                        {"title": "乙", "hook": "乙", "end_anchor": "角色甲：再见！"},
                    ]
                )
            ]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        first, second = result.episodes
        assert first.first_sentence == "序幕" + "风" * 57 + "…"
        assert first.last_sentence == "…" + "雨" * 55 + "落幕了。"
        assert (second.first_sentence, second.last_sentence) == ("第二集", "角色甲：再见！")

    async def test_plan_summary_splits_english_sentence_before_closing_quote(self, tmp_path: Path):
        source = '"Hello." She left. The end.'
        project_dir = _write_project(tmp_path, source_text=source, extra={"source_language": "en"})
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "One", "hook": "End", "end_anchor": "She left. The end."}])]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert result.episodes[0].first_sentence == '"Hello."'
        assert result.episodes[0].last_sentence == "The end."

    async def test_plan_summary_keeps_english_scene_heading_as_one_sentence(self, tmp_path: Path):
        """A period after an all-caps abbreviation (INT. / EXT.) does not end a sentence: the whole scene heading line is the
        first sentence.
        """
        source = "INT. KITCHEN - NIGHT\nJohn enters. He sits down.\nEXT. PARK - DAY\n"
        project_dir = _write_project(tmp_path, source_text=source, extra={"source_language": "en"})
        fake = _FakeTextGenerator([_plan_response([{"title": "One", "hook": "Park", "end_anchor": "EXT. PARK - DAY"}])])

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert result.episodes[0].first_sentence == "INT. KITCHEN - NIGHT"
        assert result.episodes[0].last_sentence == "EXT. PARK - DAY"

    async def test_plan_rejects_legacy_cut_episodes_without_source_range(self, tmp_path: Path):
        """Cut episodes left by the old split flow (without a source range record) block planning: name the episode ID and point
        to a full reset, without calling the model.
        """
        legacy = {
            "episode": 1,
            "title": "旧集",
            "script_file": "scripts/episode_1.json",
            "source_origin": "whole_source",
        }
        project_dir = _write_project(tmp_path, episodes=[dict(legacy)])
        (project_dir / "source" / "episode_1.txt").write_text(SOURCE[: _end_of(ANCHOR_EP1)], encoding="utf-8")
        fake = _FakeTextGenerator([])

        with pytest.raises(EpisodePlanningError, match="no source range record") as excinfo:
            await EpisodePlanner(project_dir, generator=fake).plan()

        assert "can still get script planning as usual" in str(excinfo.value)
        assert "reset_episode_planning" in str(excinfo.value)
        assert fake.requests == []
        assert _load_project(project_dir)["episodes"] == [legacy]

    async def test_plan_rejects_legacy_status_entry_without_source_range(self, tmp_path: Path):
        """Deprecated status values left in existing projects do not affect the verdict: what matters is whether cut episodes
        have a source_range.
        """
        project_dir = _write_project(
            tmp_path,
            episodes=[
                {
                    "episode": 1,
                    "title": "老条目",
                    "script_file": "scripts/episode_1.json",
                    "source_range": None,
                    "source_origin": "whole_source",
                    "ledger_status": "已废弃的状态",
                }
            ],
        )
        (project_dir / "source" / "episode_1.txt").write_text("人工改过的内容。", encoding="utf-8")
        fake = _FakeTextGenerator([])

        with pytest.raises(EpisodePlanningError, match="reset_episode_planning"):
            await EpisodePlanner(project_dir, generator=fake).plan()

        assert fake.requests == []
        # Episode files untouched: for an episode without a position record, its physical file is the final record
        assert (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8") == "人工改过的内容。"

    async def test_own_and_no_source_episodes_do_not_block_planning_and_keep_their_place(self, tmp_path: Path):
        """Episodes with their own source text or without source text do not block planning even without a source range; newly
        cut episodes follow the last cut episode, and other episodes keep their positions.
        """
        own = {"episode": 2, "title": "番外", "script_file": "scripts/episode_2.json", "source_origin": "own"}
        blank = {"episode": 3, "title": "空白", "script_file": "scripts/episode_3.json", "source_origin": "none"}
        cut = {
            "episode": 1,
            "title": "古玉藏诀",
            "script_file": "scripts/episode_1.json",
            "ledger_status": "planned",
            "source_origin": "whole_source",
            "source_range": {"source_file": "source/novel.txt", "start": 0, "end": _end_of(ANCHOR_EP1)},
        }
        project_dir = _write_project(
            tmp_path,
            episodes=[dict(own), dict(cut), dict(blank)],
            extra={"episode_id_high_water": 3},
        )
        (project_dir / "source" / "episode_1.txt").write_text(SOURCE[: _end_of(ANCHOR_EP1)], encoding="utf-8")
        (project_dir / "source" / "episode_2.txt").write_text("番外原文。", encoding="utf-8")
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "城门遇袭", "hook": "少女为何被追杀", "end_anchor": ANCHOR_EP2}])]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        eps = _load_project(project_dir)["episodes"]
        assert [e["episode"] for e in eps] == [2, 1, 4, 3]
        assert eps[0] == own
        assert eps[3] == blank
        assert eps[2]["source_range"] == {
            "source_file": "source/novel.txt",
            "start": _end_of(ANCHOR_EP1),
            "end": _end_of(ANCHOR_EP2),
        }
        assert [s.episode for s in result.episodes] == [4]
        assert (project_dir / "source" / "episode_2.txt").read_text(encoding="utf-8") == "番外原文。"
        assert not (project_dir / "source" / "episode_3.txt").exists()

    async def test_unregistered_files_in_source_do_not_affect_planning(self, tmp_path: Path):
        """Unregistered files in source/ (including episode_N.txt that look like episode files) are not whole-book source: they
        do not enter the planning window.
        """
        project_dir = _write_project(tmp_path, episodes=[])
        (project_dir / "source" / "0_stray.txt").write_text("没有登记的文件。", encoding="utf-8")
        (project_dir / "source" / "episode_9.txt").write_text("人工放进来的集内容。", encoding="utf-8")
        fake = _FakeTextGenerator([_plan_response(_THREE_EPISODE_DRAFT)])

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert "没有登记的文件" not in fake.requests[0].prompt
        assert "人工放进来的集内容" not in fake.requests[0].prompt
        assert [s.episode for s in result.episodes] == [1, 2, 3]
        assert result.source_exhausted is True
        assert (project_dir / "source" / "0_stray.txt").read_text(encoding="utf-8") == "没有登记的文件。"
        assert not source_snapshot_path(project_dir, "source/0_stray.txt").exists()
        assert (project_dir / "source" / "episode_9.txt").read_text(encoding="utf-8") == "人工放进来的集内容。"

    async def test_unregistered_episode_file_taking_a_new_id_is_archived_not_overwritten(self, tmp_path: Path):
        """When a newly allocated episode ID collides with an unregistered same-named episode file in source/, rename and keep
        it first, then write the derived file, so no content is lost.
        """
        project_dir = _write_project(tmp_path, episodes=[])
        (project_dir / "source" / "episode_2.txt").write_text("人工放进来的集内容。", encoding="utf-8")
        fake = _FakeTextGenerator([_plan_response(_THREE_EPISODE_DRAFT)])

        await EpisodePlanner(project_dir, generator=fake).plan()

        archived = project_dir / "source" / "_episode_2.txt.bak"
        assert archived.read_text(encoding="utf-8") == "人工放进来的集内容。"
        assert (project_dir / "source" / "episode_2.txt").read_text(encoding="utf-8") != "人工放进来的集内容。"

    async def test_full_reset_unblocks_planning_for_legacy_ledger(self, tmp_path: Path):
        """Way out for old projects: cut episodes without a source range record are first refused by plan; after a full reset,
        planning from the start works.
        """
        project_dir = _write_project(
            tmp_path,
            episodes=[
                {
                    "episode": 1,
                    "title": "旧集",
                    "script_file": "scripts/episode_1.json",
                    "source_origin": "whole_source",
                }
            ],
        )
        (project_dir / "source" / "episode_1.txt").write_text("人工预拆分的旧集内容。", encoding="utf-8")
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "古玉藏诀", "hook": "玉中剑诀来历成谜", "end_anchor": ANCHOR_EP1}])]
        )
        planner = EpisodePlanner(project_dir, generator=fake)

        with pytest.raises(EpisodePlanningError, match="no source range record"):
            await planner.plan()

        reset = reset_episode_planning(project_dir, confirm_consumed=True)
        assert isinstance(reset, EpisodeResetResult)

        result = await planner.plan()

        assert [s.title for s in result.episodes] == ["古玉藏诀"]
        eps = _load_project(project_dir)["episodes"]
        assert [e["episode"] for e in eps] == [2]
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": _end_of(ANCHOR_EP1)}

    async def test_plan_retries_with_failure_reason_when_anchor_invalid(self, tmp_path: Path):
        """Automatic retry on mechanical validation failure: anchor does not exist -> the retry prompt carries the failure
        reason, and the second round passes.
        """
        project_dir = _write_project(tmp_path)
        bad_anchor = "这句话不在原文里。"
        fake = _FakeTextGenerator(
            [
                _plan_response([{"title": "坏", "hook": "坏", "end_anchor": bad_anchor}]),
                _plan_response([{"title": "古玉藏诀", "hook": "玉中剑诀来历成谜", "end_anchor": ANCHOR_EP1}]),
            ]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 2
        retry_prompt = fake.requests[1].prompt
        assert bad_anchor in retry_prompt
        assert "不存在" in retry_prompt
        assert [s.title for s in result.episodes] == ["古玉藏诀"]
        project = _load_project(project_dir)
        assert len(project["episodes"]) == 1

    async def test_plan_retries_on_ambiguous_and_non_monotonic_anchors(self, tmp_path: Path):
        """Non-unique anchors / non-contiguous ranges also trigger retries, with distinguishable failure reasons."""
        repeated = "李恒抬头看了看天。"
        source = "山中清晨。" + repeated + "他继续赶路。" + repeated + "夜幕降临，他找到了破庙。"
        project_dir = _write_project(tmp_path, source_text=source)
        fake = _FakeTextGenerator(
            [
                _plan_response([{"title": "甲", "hook": "甲", "end_anchor": repeated}]),
                _plan_response(
                    [
                        {"title": "甲", "hook": "甲", "end_anchor": "他继续赶路。"},
                        {"title": "乙", "hook": "乙", "end_anchor": "山中清晨。"},
                    ]
                ),
                _plan_response([{"title": "丙", "hook": "丙", "end_anchor": "他继续赶路。"}]),
            ]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 3
        assert "2 次" in fake.requests[1].prompt
        assert "连续" in fake.requests[2].prompt
        assert [s.title for s in result.episodes] == ["丙"]

    async def test_plan_rejects_overlapping_anchor_occurrences_as_ambiguous(self, tmp_path: Path):
        """Overlapping anchor occurrences are also judged non-unique: a non-overlapping count would wrongly judge a two-char
        repeat inside a three-char repeat as uniquely located.
        """
        source = "天哪哪哪，山里炸开了锅。李恒收剑而立。"
        project_dir = _write_project(tmp_path, source_text=source)
        fake = _FakeTextGenerator(
            [
                _plan_response([{"title": "甲", "hook": "甲", "end_anchor": "哪哪"}]),
                _plan_response([{"title": "乙", "hook": "乙", "end_anchor": "李恒收剑而立。"}]),
            ]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 2
        assert "2 次" in fake.requests[1].prompt
        assert [s.title for s in result.episodes] == ["乙"]

    async def test_plan_resolves_anchor_with_halfwidth_punctuation(self, tmp_path: Path):
        """Anchor and source differ only in full/half-width punctuation (full-width comma -> , and full-width period -> .): the
        folding tolerance restores the exact NFC offset, passing once without retry.
        """
        project_dir = _write_project(tmp_path)
        # The source has full-width comma and period; the model echoed them as half-width , and .
        half_width_anchor = "古玉,玉中藏着剑诀."
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "古玉藏诀", "hook": "玉中剑诀来历成谜", "end_anchor": half_width_anchor}])]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 1
        eps = _load_project(project_dir)["episodes"]
        # The restored offset matches the exact-match basis byte for byte
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": _end_of(ANCHOR_EP1)}
        ep1 = (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8")
        assert ep1 == SOURCE[: _end_of(ANCHOR_EP1)]
        assert ep1.endswith("玉中藏着剑诀。")
        assert [s.title for s in result.episodes] == ["古玉藏诀"]

    async def test_plan_drama_resolves_anchor_with_punctuation_width_mismatch(self, tmp_path: Path):
        """drama drafts also go through the folding tolerance: when punctuation width does not match (full-width period -> .),
        it resolves to the correct exact offset.
        """
        project_dir = _write_project(tmp_path, content_mode="drama")
        half_width_anchor = "被追杀的少女."
        fake = _FakeTextGenerator(
            [
                _plan_response(
                    [
                        {
                            "title": "城门遇袭",
                            "hook": "少女为何被追杀",
                            "end_anchor": half_width_anchor,
                            "story_beats": ["辞别师父", "城门遇袭"],
                            "next_episode_teaser": "风波将起",
                        }
                    ]
                )
            ]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 1
        eps = _load_project(project_dir)["episodes"]
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": _end_of(ANCHOR_EP2)}
        assert eps[0]["outline"]["story_beats"] == ["辞别师父", "城门遇袭"]
        ep1 = (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8")
        assert ep1 == SOURCE[: _end_of(ANCHOR_EP2)]
        assert [s.title for s in result.episodes] == ["城门遇袭"]

    async def test_plan_resolves_anchor_with_whitespace_width_mismatch(self, tmp_path: Path):
        """Anchor whitespace width mismatch (full-width space <-> half-width space): the folding tolerance restores the exact
        offset.
        """
        source = "The hero　rose at dawn. Then darkness fell over the land."
        project_dir = _write_project(tmp_path, source_text=source)
        half_width_anchor = "The hero rose at dawn."
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "Dawn", "hook": "hook", "end_anchor": half_width_anchor}])]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 1
        eps = _load_project(project_dir)["episodes"]
        end = source.index("dawn.") + len("dawn.")
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": end}
        assert (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8") == source[:end]
        assert [s.title for s in result.episodes] == ["Dawn"]

    async def test_plan_resolves_anchor_with_unicode_nfc_mismatch(self, tmp_path: Path):
        """Anchor and source differ in Unicode normal form (anchor in NFD decomposed form <-> source in NFC): the folding
        fallback applies the same normalize_source_text normalization as the window to a copy of the anchor and then
        matches, restoring the exact offset; Tier1 and source coordinates are unchanged.
        """
        source = unicodedata.normalize("NFC", "Tôi yêu tiếng Việt. Hôm nay trời đẹp lắm.")
        project_dir = _write_project(tmp_path, source_text=source)
        nfc_anchor = "Tôi yêu tiếng Việt."
        nfd_anchor = unicodedata.normalize("NFD", nfc_anchor)
        assert nfd_anchor != nfc_anchor
        assert len(nfd_anchor) != len(nfc_anchor)
        fake = _FakeTextGenerator([_plan_response([{"title": "Mở đầu", "hook": "hook", "end_anchor": nfd_anchor}])])

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 1
        eps = _load_project(project_dir)["episodes"]
        end = source.index(nfc_anchor) + len(nfc_anchor)
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": end}
        ep1 = (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8")
        assert ep1 == source[:end]
        assert [s.title for s in result.episodes] == ["Mở đầu"]

    async def test_plan_resolves_anchor_with_crlf_and_combining_length_change(self, tmp_path: Path):
        """Length guard: the anchor contains both \\r\\n and length-changing combining characters (NFD), each making the
        anchor longer than the matching source substring. The normalized copy goes through normalize_source_text (NFC +
        unified newlines), the end span is restored by the normalized anchor length, and the assertion checks that the source
        offset/slice lands byte for byte on the normalized coordinate system, not drifting longer from \\r or combining
        characters; Tier1 is still byte-for-byte unchanged.
        """
        # The source is already in storage coordinate form (NFC + \n); window and slice are both in this coordinate system
        source = "Tôi yêu tiếng Việt.\nHôm nay trời đẹp lắm. Mọi thứ thật tuyệt vời."
        project_dir = _write_project(tmp_path, source_text=source)
        nfc_sub = "Tôi yêu tiếng Việt.\nHôm nay"
        # Model echo: combining characters decomposed (NFD, longer) + newline written as \r\n (+1 more)
        crlf_nfd_anchor = unicodedata.normalize("NFD", nfc_sub).replace("\n", "\r\n")
        assert "\r\n" in crlf_nfd_anchor
        assert len(crlf_nfd_anchor) > len(nfc_sub)

        fake = _FakeTextGenerator(
            [_plan_response([{"title": "Mở đầu", "hook": "hook", "end_anchor": crlf_nfd_anchor}])]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 1
        eps = _load_project(project_dir)["episodes"]
        # Exact end offset in the normalized coordinate system (not the anchor's original length)
        end = source.index(nfc_sub) + len(nfc_sub)
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": end}
        ep1 = (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8")
        # The slice lands byte for byte on source coordinates, not drifting longer from \r/combining characters
        assert ep1 == source[:end]
        assert [s.title for s in result.episodes] == ["Mở đầu"]

    async def test_plan_resolves_anchor_with_curly_double_quote_mismatch(self, tmp_path: Path):
        """The source uses curly double quotes (U+201C/U+201D) and the model echoes straight double quotes: a new mapping in
        the folding table aligns them.
        """
        source = "他说：“古玉里藏着剑诀。”少女沉默不语。"
        curly_anchor = "“古玉里藏着剑诀。”"
        straight_anchor = '"古玉里藏着剑诀。"'
        project_dir = _write_project(tmp_path, source_text=source)
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "古玉藏诀", "hook": "hook", "end_anchor": straight_anchor}])]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 1
        end = source.index(curly_anchor) + len(curly_anchor)
        eps = _load_project(project_dir)["episodes"]
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": end}
        ep1 = (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8")
        assert ep1 == source[:end]
        assert ep1.endswith("”")
        assert [s.title for s in result.episodes] == ["古玉藏诀"]

    async def test_plan_resolves_anchor_with_curly_double_quote_mismatch_reverse(self, tmp_path: Path):
        """Reverse: the source uses straight double quotes and the model echoes curly ones; the same folding table aligns both
        directions.
        """
        source = '他说："古玉里藏着剑诀。"少女沉默不语。'
        straight_anchor = '"古玉里藏着剑诀。"'
        curly_anchor = "“古玉里藏着剑诀。”"
        project_dir = _write_project(tmp_path, source_text=source)
        fake = _FakeTextGenerator([_plan_response([{"title": "古玉藏诀", "hook": "hook", "end_anchor": curly_anchor}])])

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 1
        end = source.index(straight_anchor) + len(straight_anchor)
        eps = _load_project(project_dir)["episodes"]
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": end}
        ep1 = (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8")
        assert ep1 == source[:end]
        assert [s.title for s in result.episodes] == ["古玉藏诀"]

    async def test_plan_resolves_anchor_with_curly_single_quote_mismatch(self, tmp_path: Path):
        """The source uses curly single quotes (U+2018/U+2019) and the model echoes straight single quotes: a new mapping in the
        folding table aligns them.
        """
        source = "少女低声说：‘我不是坏人。’李恒不再追问。"
        curly_anchor = "‘我不是坏人。’"
        straight_anchor = "'我不是坏人。'"
        project_dir = _write_project(tmp_path, source_text=source)
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "少女辩白", "hook": "hook", "end_anchor": straight_anchor}])]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 1
        end = source.index(curly_anchor) + len(curly_anchor)
        eps = _load_project(project_dir)["episodes"]
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": end}
        ep1 = (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8")
        assert ep1 == source[:end]
        assert ep1.endswith("’")
        assert [s.title for s in result.episodes] == ["少女辩白"]

    async def test_plan_resolves_anchor_with_cjk_wave_dash_fullwidth_anchor(self, tmp_path: Path):
        """The source uses the CJK wave dash (U+301C) and the model echoes the full-width tilde (U+FF5E): both fold to the
        half-width ~.
        """
        source = "古玉估价约〜百金，来历不明。少女转身离去。"
        cjk_anchor = "约〜百金，来历不明。"
        fullwidth_anchor = "约～百金，来历不明。"
        project_dir = _write_project(tmp_path, source_text=source)
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "估价成谜", "hook": "hook", "end_anchor": fullwidth_anchor}])]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 1
        end = source.index(cjk_anchor) + len(cjk_anchor)
        eps = _load_project(project_dir)["episodes"]
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": end}
        ep1 = (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8")
        assert ep1 == source[:end]
        assert ep1.endswith("〜百金，来历不明。")
        assert [s.title for s in result.episodes] == ["估价成谜"]

    async def test_plan_resolves_anchor_with_cjk_wave_dash_halfwidth_anchor(self, tmp_path: Path):
        """The source uses the CJK wave dash (U+301C) and the model echoes the half-width ~: a new mapping in the folding table
        aligns them.
        """
        source = "古玉估价约〜百金，来历不明。少女转身离去。"
        cjk_anchor = "约〜百金，来历不明。"
        halfwidth_anchor = "约~百金，来历不明。"
        project_dir = _write_project(tmp_path, source_text=source)
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "估价成谜", "hook": "hook", "end_anchor": halfwidth_anchor}])]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 1
        end = source.index(cjk_anchor) + len(cjk_anchor)
        eps = _load_project(project_dir)["episodes"]
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": end}
        ep1 = (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8")
        assert ep1 == source[:end]
        assert [s.title for s in result.episodes] == ["估价成谜"]

    async def test_plan_resolves_anchor_with_fullwidth_straight_quote_mismatch(self, tmp_path: Path):
        """The source uses full-width straight quotes (U+FF02/U+FF07) and the model echoes half-width straight quotes: a new
        mapping in the folding table aligns them.
        """
        source = "少女喊道：＂别跑，＇等等我＇！＂李恒停下脚步。"
        fullwidth_anchor = "＂别跑，＇等等我＇！＂"
        halfwidth_anchor = "\"别跑，'等等我'！\""
        project_dir = _write_project(tmp_path, source_text=source)
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "城门呼喊", "hook": "hook", "end_anchor": halfwidth_anchor}])]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 1
        end = source.index(fullwidth_anchor) + len(fullwidth_anchor)
        eps = _load_project(project_dir)["episodes"]
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": end}
        ep1 = (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8")
        assert ep1 == source[:end]
        assert ep1.endswith("＂")
        assert [s.title for s in result.episodes] == ["城门呼喊"]

    async def test_plan_rejects_anchor_ambiguous_after_punctuation_folding(self, tmp_path: Path):
        """Still matches in several places after folding: keep the "cannot locate uniquely" refusal and retry, without silently
        picking the first.
        """
        source = "他说好的。她说好的。后来他离开了。"
        project_dir = _write_project(tmp_path, source_text=source)
        fake = _FakeTextGenerator(
            [
                # Half-width ., which matches two places after folding
                _plan_response([{"title": "甲", "hook": "甲", "end_anchor": "说好的."}]),
                _plan_response([{"title": "乙", "hook": "乙", "end_anchor": "后来他离开了。"}]),
            ]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 2
        assert "无法唯一定位" in fake.requests[1].prompt
        assert "2 次" in fake.requests[1].prompt
        assert [s.title for s in result.episodes] == ["乙"]

    async def test_plan_continues_after_last_cut_episode_in_next_source_file(self, tmp_path: Path):
        """The last cut episode has already advanced into the next source file: continued planning starts from its end,
        without re-planning that file's prefix.
        """
        c = _end_of(ANCHOR2_MID, SOURCE2)
        project_dir = _write_project(
            tmp_path,
            episodes=[
                _entry(1, 0, len(SOURCE)),
                _entry(2, 0, c, source_file="source/novel2.txt"),
            ],
            whole_source=("novel.txt", "novel2.txt"),
        )
        (project_dir / "source" / "novel2.txt").write_text(SOURCE2, encoding="utf-8")
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "结伴赶路", "hook": "兽潮来袭", "end_anchor": "途中遭遇兽潮。"}])]
        )

        await EpisodePlanner(project_dir, generator=fake).plan()

        eps = {e["episode"]: e for e in _load_project(project_dir)["episodes"]}
        assert eps[3]["source_range"] == {"source_file": "source/novel2.txt", "start": c, "end": len(SOURCE2)}

    async def test_plan_raises_and_leaves_project_untouched_after_retry_exhaustion(self, tmp_path: Path):
        """Retries exhausted: raise EpisodePlanningError, with zero changes to the ledger and files (atomicity)."""
        project_dir = _write_project(tmp_path)
        before = (project_dir / "project.json").read_text(encoding="utf-8")
        bad = _plan_response([{"title": "坏", "hook": "坏", "end_anchor": "不在原文里"}])
        fake = _FakeTextGenerator([bad, bad, bad])

        with pytest.raises(EpisodePlanningError):
            await EpisodePlanner(project_dir, generator=fake).plan()

        assert (project_dir / "project.json").read_text(encoding="utf-8") == before
        assert not list((project_dir / "source").glob("episode_*.txt"))

    async def test_plan_converts_structured_output_exhausted_to_planning_error(self, tmp_path: Path):
        """The backend's structured-output fallback chain is exhausted: convert to EpisodePlanningError, with wording pointing
        at insufficient provider capability, and no retry at this layer.
        """
        project_dir = _write_project(tmp_path)

        class _ExhaustedGenerator(_FakeTextGenerator):
            def __init__(self):
                super().__init__([])
                self.calls = 0

            async def generate(self, request, project_name=None):
                self.calls += 1
                raise StructuredOutputExhaustedError(
                    provider="custom-relay",
                    model="claude-sonnet-4-6",
                    reason="降级链各档重试耗尽后模型输出仍不合规",
                )

        fake = _ExhaustedGenerator()
        with pytest.raises(EpisodePlanningError, match="could not produce valid structured output") as exc_info:
            await EpisodePlanner(project_dir, generator=fake).plan()

        assert fake.calls == 1
        assert isinstance(exc_info.value.__cause__, StructuredOutputExhaustedError)

    async def test_plan_raises_planning_conflict_when_ledger_advances_during_call(self, tmp_path: Path):
        """While the request is in flight, another call commits to the ledger first and the effective start moves forward: the
        recheck under the lock finds the mismatch, the whole batch is voided, and nothing is written to the ledger or disk.
        """
        project_dir = _write_project(tmp_path)
        after_concurrent_commit: list[str] = []

        class _ConcurrentCommitGenerator(_FakeTextGenerator):
            async def generate(self, request, project_name=None):
                # Simulate another plan() call committing episode 1 after this call's snapshot outside the lock and before the
                # recheck under the lock
                def _commit_concurrently(project: dict) -> None:
                    project["episodes"] = [_entry(1, 0, _end_of(ANCHOR_EP1))]

                after_concurrent_commit.append(await _rewrite_project_elsewhere(project_dir, _commit_concurrently))
                return await super().generate(request, project_name)

        fake = _ConcurrentCommitGenerator(
            [_plan_response([{"title": "古玉藏诀", "hook": "玉中剑诀来历成谜", "end_anchor": ANCHOR_EP1}])]
        )

        with pytest.raises(PlanningConflictError, match="concurrent"):
            await EpisodePlanner(project_dir, generator=fake).plan()

        # The ledger stays verbatim at the state after the concurrent commit: not one byte of this call's episode entries or
        # source fingerprints was written
        assert (project_dir / "project.json").read_text(encoding="utf-8") == after_concurrent_commit[0]
        assert not list((project_dir / "source").glob("episode_*.txt"))

    async def test_plan_raises_planning_conflict_when_episode_ids_are_allocated_during_call(self, tmp_path: Path):
        """While the request is in flight, another writer allocated episode IDs (ledger and progress unchanged, historical
        highest number moved forward): the whole batch is voided, and no unprotected derived files are written.
        """
        project_dir = _write_project(tmp_path)
        after_concurrent_write: list[str] = []

        class _ConcurrentAllocationGenerator(_FakeTextGenerator):
            async def generate(self, request, project_name=None):
                def _allocate_concurrently(project: dict) -> None:
                    project["episode_id_high_water"] = 5

                after_concurrent_write.append(await _rewrite_project_elsewhere(project_dir, _allocate_concurrently))
                return await super().generate(request, project_name)

        fake = _ConcurrentAllocationGenerator(
            [_plan_response([{"title": "古玉藏诀", "hook": "玉中剑诀来历成谜", "end_anchor": ANCHOR_EP1}])]
        )

        with pytest.raises(PlanningConflictError, match="concurrent"):
            await EpisodePlanner(project_dir, generator=fake).plan()

        assert (project_dir / "project.json").read_text(encoding="utf-8") == after_concurrent_write[0]
        assert not list((project_dir / "source").glob("episode_*.txt"))

    @pytest.mark.parametrize(("budget", "attempts", "calls"), [(400, 3, 1), (8192, 3, 2), (8192, 1, 1)])
    async def test_unrecoverable_truncation_reports_the_model(self, tmp_path: Path, budget, attempts, calls):
        """单窗折半或尝试预算耗尽后带出供应商、模型与是否自定义模型（见 docs/adr/0044）。"""
        from lib.backends.text_backends.base import TextOutputTruncatedError

        project_dir = _write_project(tmp_path)
        before = (project_dir / "project.json").read_text(encoding="utf-8")
        error = TextOutputTruncatedError(
            provider="openai", model="my-llm", output_tokens=8192, provider_id="custom-3", custom_model=True
        )
        fake = FakeTextGenerator(error, error)
        fake.planning_output_budget = budget

        with pytest.raises(PlanningOutputTruncatedError) as exc_info:
            await EpisodePlanner(project_dir, generator=fake, max_attempts=attempts).plan()

        assert len(fake.requests) == calls
        assert exc_info.value.output_tokens == 8192
        assert (exc_info.value.provider_id, exc_info.value.model, exc_info.value.custom_model) == (
            "custom-3",
            "my-llm",
            True,
        )
        assert (project_dir / "project.json").read_text(encoding="utf-8") == before

    async def test_truncation_halves_prompt_and_commit_limit_within_one_window(self, tmp_path, caplog):
        from unittest.mock import AsyncMock

        from lib.backends.text_backends.base import TextOutputTruncatedError

        marker = "合成无效锚点"
        invalid = _plan_response([{"title": "甲", "hook": "甲", "end_anchor": marker}])
        fake = FakeTextGenerator(
            invalid, TextOutputTruncatedError(provider="fake", model="fake-model"), _plan_response(_THREE_EPISODE_DRAFT)
        )
        fake.planning_output_budget = 800
        enqueue = AsyncMock()
        result = await EpisodePlanner(_write_project(tmp_path), generator=fake).plan(on_more_to_plan=enqueue)
        prompts = [request.prompt for request in fake.requests]
        assert len(prompts) == 3
        assert "本批最多规划 2 集" in prompts[1]
        assert marker in prompts[1]
        assert "本批最多规划 1 集" in prompts[2]
        assert marker not in prompts[2]
        assert [episode.title for episode in result.episodes] == ["甲"]
        assert result.cursor["offset"] == _end_of(ANCHOR_EP1)
        enqueue.assert_awaited_once()
        assert marker not in caplog.text

    async def test_plan_without_a_complete_arc_reports_the_window_start(self, tmp_path: Path):
        """No split point with a complete plot arc can be found in the window: this batch errors and gives the start of the
        unsplit source text, no retry, ledger untouched.
        """
        project_dir = _write_project(tmp_path, episodes=[_entry(1, 0, _end_of(ANCHOR_EP1))])
        before = (project_dir / "project.json").read_text(encoding="utf-8")
        fake = _FakeTextGenerator([json.dumps({"episodes": []})])

        with pytest.raises(NoCutPointError) as exc_info:
            await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 1
        assert (exc_info.value.source_file, exc_info.value.offset) == ("source/novel.txt", _end_of(ANCHOR_EP1))
        assert (project_dir / "project.json").read_text(encoding="utf-8") == before

    async def test_plan_accepts_uppercase_json_fence(self, tmp_path: Path):
        """Model output with an uppercase ```JSON fence can be parsed too (fence markers are case-insensitive)."""
        project_dir = _write_project(tmp_path)
        fenced = (
            "```JSON\n" + _plan_response([{"title": "古玉藏诀", "hook": "钩子", "end_anchor": ANCHOR_EP1}]) + "\n```"
        )
        fake = _FakeTextGenerator([fenced])

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert [s.title for s in result.episodes] == ["古玉藏诀"]
        assert len(fake.requests) == 1

    async def test_plan_drama_writes_outline_to_ledger(self, tmp_path: Path):
        """drama entries are thickened into an episode outline: story_beats + next_episode_teaser go into the ledger's outline."""
        project_dir = _write_project(tmp_path, content_mode="drama")
        fake = _FakeTextGenerator(
            [
                _plan_response(
                    [
                        {
                            "title": "古玉藏诀",
                            "hook": "玉中剑诀来历成谜",
                            "end_anchor": ANCHOR_EP1,
                            "story_beats": ["山村习武", "后山得玉"],
                            "next_episode_teaser": "下集李恒下山",
                        }
                    ]
                )
            ]
        )

        await EpisodePlanner(project_dir, generator=fake).plan()

        eps = _load_project(project_dir)["episodes"]
        assert eps[0]["outline"] == {
            "story_beats": ["山村习武", "后山得玉"],
            "next_episode_teaser": "下集李恒下山",
        }

    async def test_plan_drama_rejects_response_missing_story_beats(self, tmp_path: Path):
        """Drama output missing story_beats is sent back for retry by schema validation."""
        project_dir = _write_project(tmp_path, content_mode="drama")
        fake = _FakeTextGenerator(
            [
                _plan_response([{"title": "甲", "hook": "甲", "end_anchor": ANCHOR_EP1}]),
                _plan_response(
                    [
                        {
                            "title": "甲",
                            "hook": "甲",
                            "end_anchor": ANCHOR_EP1,
                            "story_beats": ["节点"],
                            "next_episode_teaser": None,
                        }
                    ]
                ),
            ]
        )

        await EpisodePlanner(project_dir, generator=fake).plan()

        assert len(fake.requests) == 2
        assert "schema" in fake.requests[1].prompt

    async def test_plan_screenplay_respects_author_divisions(self, tmp_path: Path):
        """screenplay: the mock returns a plan respecting the author's episode divisions -> the ledger gets the author's
        boundaries / titles / hooks / outlines.
        """
        project_dir = _write_project(tmp_path, content_mode="drama", source_kinds=("screenplay",))
        fake = _FakeTextGenerator(
            [
                _plan_response(
                    [
                        {
                            "title": "山村少年",
                            "hook": "古玉剑诀来历成谜",
                            "end_anchor": ANCHOR_EP1,
                            "story_beats": ["山村习武", "后山得玉"],
                            "next_episode_teaser": "下集李恒下山",
                        },
                        {
                            "title": "下山",
                            "hook": "少女为何被追杀",
                            "end_anchor": ANCHOR_EP2,
                            "story_beats": ["辞别师父", "城门遇袭"],
                            "next_episode_teaser": "下集风波将起",
                        },
                    ]
                )
            ]
        )

        await EpisodePlanner(project_dir, generator=fake).plan()

        eps = _load_project(project_dir)["episodes"]
        assert [e["title"] for e in eps] == ["山村少年", "下山"]
        assert eps[0]["hook"] == "古玉剑诀来历成谜"
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": _end_of(ANCHOR_EP1)}
        assert eps[1]["source_range"] == {
            "source_file": "source/novel.txt",
            "start": _end_of(ANCHOR_EP1),
            "end": _end_of(ANCHOR_EP2),
        }
        assert eps[0]["outline"] == {"story_beats": ["山村习武", "后山得玉"], "next_episode_teaser": "下集李恒下山"}

    async def test_plan_prompt_branches_on_source_kind(self, tmp_path: Path):
        """The screenplay planning prompt defines an author-divided episode by "the start of the next episode", only once, with
        no negative sentence about marker recognition; novel is unchanged.
        """

        def _one_episode_generator() -> _FakeTextGenerator:
            return _FakeTextGenerator(
                [
                    _plan_response(
                        [
                            {
                                "title": "甲",
                                "hook": "甲",
                                "end_anchor": ANCHOR_EP1,
                                "story_beats": ["节点"],
                                "next_episode_teaser": None,
                            }
                        ]
                    )
                ]
            )

        screenplay_dir = _write_project(tmp_path / "scr", content_mode="drama", source_kinds=("screenplay",))
        scr_fake = _one_episode_generator()
        await EpisodePlanner(screenplay_dir, generator=scr_fake).plan()
        scr_prompt = scr_fake.requests[0].prompt

        novel_dir = _write_project(tmp_path / "nov", content_mode="drama")
        nov_fake = _one_episode_generator()
        await EpisodePlanner(novel_dir, generator=nov_fake).plan()
        nov_prompt = nov_fake.requests[0].prompt

        assert "保留作者原有的分集结构" in scr_prompt
        assert scr_prompt.count("下一集开头") == 1
        assert "固定标记" not in scr_prompt
        assert "正则" not in scr_prompt
        assert "剧情弧" in scr_prompt
        assert "剧本原文片段" in scr_prompt
        assert "保留作者原有的分集结构" not in nov_prompt
        assert "下一集开头" not in nov_prompt
        assert "小说原文片段" in nov_prompt

    async def test_plan_window_limits_prompt_window(self, tmp_path: Path):
        """Content outside the window does not go into the prompt."""
        window_chars = _end_of(ANCHOR_EP1) + 4
        project_dir = _write_project(tmp_path)
        fake = _FakeTextGenerator([_plan_response([{"title": "古玉藏诀", "hook": "钩子", "end_anchor": ANCHOR_EP1}])])

        result = await EpisodePlanner(project_dir, generator=fake, window_chars=window_chars).plan()

        assert ANCHOR_EP2 not in fake.requests[0].prompt
        assert result.source_exhausted is False
        assert result.cursor == {"source_file": "source/novel.txt", "offset": _end_of(ANCHOR_EP1)}

    async def test_plan_window_is_fifty_thousand_chars_regardless_of_project_settings(self, tmp_path: Path):
        """The window is 50,000 characters; planning_window_chars in project.json plays no part in planning."""
        source = "甲" * 49_990 + "窗口内最后一句。" + "乙" * 20_000 + "窗口外的一句。"
        project_dir = _write_project(
            tmp_path, source_text=source, extra={"planning_window_chars": 100, "planning_max_episodes": 1}
        )
        fake = _FakeTextGenerator([_plan_response([{"title": "甲", "hook": "甲", "end_anchor": "窗口内最后一句。"}])])

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        prompt = fake.requests[0].prompt
        assert "窗口内最后一句" in prompt
        assert "窗口外的一句" not in prompt
        assert result.cursor == {"source_file": "source/novel.txt", "offset": 49_998}

    async def test_plan_window_elasticity_extends_to_full_text_when_remainder_small(self, tmp_path: Path):
        """When the remaining text is less than 1.2x the window, the window extends straight to the end of the text, so the
        remainder is not forced into an episode of its own.
        """
        # Less than the full length, but the remainder is still within 1.2x the window
        window_chars = len(SOURCE) - 8
        project_dir = _write_project(tmp_path)
        last_anchor = "卷入漩涡之中。"
        fake = _FakeTextGenerator(
            [
                _plan_response(
                    [
                        {"title": "甲", "hook": "甲", "end_anchor": ANCHOR_EP1},
                        {"title": "乙", "hook": "乙", "end_anchor": ANCHOR_EP2},
                        {"title": "丙", "hook": "丙", "end_anchor": last_anchor},
                    ]
                )
            ]
        )

        result = await EpisodePlanner(project_dir, generator=fake, window_chars=window_chars).plan()

        # The window already extends to the end of the text, not cut by window_chars
        assert last_anchor in fake.requests[0].prompt
        assert result.source_exhausted is True
        assert result.cursor == {"source_file": "source/novel.txt", "offset": len(SOURCE)}

    async def test_plan_batch_size_follows_the_model_output_limit(self, tmp_path: Path):
        """The number of episodes per batch derives from the model's output limit: when the limit only fits one episode, the
        extra episodes are truncated and left for the next batch.
        """
        project_dir = _write_project(tmp_path)
        fake = _FakeTextGenerator(
            [
                _plan_response(
                    [
                        {"title": "甲", "hook": "甲", "end_anchor": ANCHOR_EP1},
                        {"title": "乙", "hook": "乙", "end_anchor": ANCHOR_EP2},
                    ]
                )
            ],
            planning_output_budget=400,
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert [s.title for s in result.episodes] == ["甲"]
        project = _load_project(project_dir)
        assert len(project["episodes"]) == 1
        assert result.cursor == {"source_file": "source/novel.txt", "offset": _end_of(ANCHOR_EP1)}

    async def test_plan_final_window_with_whitespace_tail_marks_source_exhausted(self, tmp_path: Path):
        """Planning to the end of the text (only whitespace left): the last episode reaches the end, the cursor goes to the end,
        and source exhaustion is reported.
        """
        source = SOURCE + "\n\n"
        project_dir = _write_project(tmp_path, source_text=source)
        last_anchor = "卷入漩涡之中。"
        fake = _FakeTextGenerator(
            [
                _plan_response(
                    [
                        {"title": "甲", "hook": "甲", "end_anchor": ANCHOR_EP2},
                        {"title": "乙", "hook": "乙", "end_anchor": last_anchor},
                    ]
                )
            ]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert result.source_exhausted is True
        project = _load_project(project_dir)
        assert result.cursor == {"source_file": "source/novel.txt", "offset": len(source)}
        assert project["episodes"][-1]["source_range"]["end"] == len(source)
        ep2_file = (project_dir / "source" / "episode_2.txt").read_text(encoding="utf-8")
        assert ep2_file.endswith("漩涡之中。\n\n")

    async def test_plan_on_exhausted_source_returns_without_llm_call(self, tmp_path: Path):
        """The last cut episode is already at the end of the text: return source_exhausted directly, without calling the model
        or touching the ledger.
        """
        project_dir = _write_project(tmp_path, episodes=[_entry(1, 0, len(SOURCE))])
        fake = _FakeTextGenerator([])

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert result.source_exhausted is True
        assert result.episodes == []
        assert fake.requests == []
        assert _load_project(project_dir)["episodes"] == [_entry(1, 0, len(SOURCE))]

    async def test_plan_advances_to_next_source_when_current_exhausted(self, tmp_path: Path):
        """Multiple source files: when the current source file is fully planned, continue planning automatically from the start
        of the next one.
        """
        source2 = "第二部 新的征程。李恒踏入上界，结识了新的同伴。"
        anchor2 = "结识了新的同伴。"
        project_dir = _write_project(
            tmp_path,
            episodes=[_entry(1, 0, len(SOURCE))],
            whole_source=("novel.txt", "novel2.txt"),
        )
        (project_dir / "source" / "novel2.txt").write_text(source2, encoding="utf-8")
        (project_dir / "source" / "episode_1.txt").write_text(SOURCE, encoding="utf-8")
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "新的征程", "hook": "上界有什么", "end_anchor": anchor2}])]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert "第二部" in fake.requests[0].prompt
        project = _load_project(project_dir)
        eps = {e["episode"]: e for e in project["episodes"]}
        assert eps[2]["source_range"] == {"source_file": "source/novel2.txt", "start": 0, "end": len(source2)}
        assert result.cursor == {"source_file": "source/novel2.txt", "offset": len(source2)}
        assert (project_dir / "source" / "episode_2.txt").read_text(encoding="utf-8") == source2
        # The second file also reached its end, and there are no more source files
        assert result.source_exhausted is True

    async def test_each_whole_source_file_is_planned_by_its_own_source_kind(self, tmp_path: Path):
        """In drama, novel files and screenplay files are each planned by their own kind; a window takes text from one file
        only.
        """
        source2 = "第一场 夜 山门\n李恒：师父，我走了。\n"
        project_dir = _write_project(
            tmp_path,
            content_mode="drama",
            whole_source=("novel.txt", "novel2.txt"),
            source_kinds=("novel", "screenplay"),
        )
        (project_dir / "source" / "novel2.txt").write_text(source2, encoding="utf-8")
        fake = _FakeTextGenerator(
            [
                _plan_response([{"title": "甲", "hook": "甲", "end_anchor": "卷入漩涡之中。", "story_beats": ["甲"]}]),
                _plan_response([{"title": "乙", "hook": "乙", "end_anchor": "我走了。", "story_beats": ["乙"]}]),
            ]
        )
        planner = EpisodePlanner(project_dir, generator=fake)

        first = await planner.plan()
        second = await planner.plan()

        novel_prompt, screenplay_prompt = (request.prompt for request in fake.requests)
        assert "# 小说原文片段" in novel_prompt
        assert "李恒：师父" not in novel_prompt
        assert "# 剧本原文片段" in screenplay_prompt
        assert "卷入漩涡之中。" not in screenplay_prompt
        assert first.cursor == {"source_file": "source/novel.txt", "offset": len(SOURCE)}
        assert second.source_exhausted is True
        eps = _load_project(project_dir)["episodes"]
        assert [e["source_range"]["source_file"] for e in eps] == ["source/novel.txt", "source/novel2.txt"]

    async def test_plan_not_exhausted_when_more_source_files_remain(self, tmp_path: Path):
        """Planning reaches the end of the current source file but more source files follow: source exhaustion is not
        reported.
        """
        project_dir = _write_project(tmp_path, whole_source=("novel.txt", "novel2.txt"))
        (project_dir / "source" / "novel2.txt").write_text("第二部 新的征程。", encoding="utf-8")
        fake = _FakeTextGenerator(
            [
                _plan_response(
                    [
                        {"title": "甲", "hook": "甲", "end_anchor": ANCHOR_EP2},
                        {"title": "乙", "hook": "乙", "end_anchor": "卷入漩涡之中。"},
                    ]
                )
            ]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert result.source_exhausted is False
        assert result.cursor == {"source_file": "source/novel.txt", "offset": len(SOURCE)}

    async def test_plan_rejects_when_entry_loses_source_range_during_model_call(self, tmp_path: Path):
        """Recheck under the lock: during the model call the ledger gained an entry without a position record; the commit is
        still stopped and the ledger not written.
        """
        project_dir = _write_project(tmp_path)
        fake = _FakeTextGenerator([_plan_response([{"title": "甲", "hook": "甲", "end_anchor": ANCHOR_EP1}])])
        planner = EpisodePlanner(project_dir, generator=fake)

        original_generate = fake.generate

        async def _generate_then_pollute(*args, **kwargs):
            result = await original_generate(*args, **kwargs)

            def _pollute(project: dict) -> None:
                project["episodes"] = [
                    {
                        "episode": 7,
                        "title": "旧流程切出集",
                        "script_file": "scripts/episode_7.json",
                        "source_origin": "whole_source",
                    }
                ]

            await _rewrite_project_elsewhere(project_dir, _pollute)
            return result

        fake.generate = _generate_then_pollute

        with pytest.raises(EpisodePlanningError, match="no source range record"):
            await planner.plan()

        episodes = _load_project(project_dir)["episodes"]
        assert [e["episode"] for e in episodes] == [7]
        assert not (project_dir / "source" / "episode_1.txt").exists()

    async def test_plan_forwards_instructions_into_prompt(self, tmp_path: Path):
        """When the first batch of planning carries instructions, the text goes into a neutral "additional instructions"
        section, without built-in strength wording.
        """
        project_dir = _write_project(tmp_path)
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "古玉藏诀", "hook": "剑诀来历成谜", "end_anchor": ANCHOR_EP1}])]
        )

        await EpisodePlanner(project_dir, generator=fake).plan(instructions="严格按章节切分，一章一集")

        prompt = fake.requests[0].prompt
        assert "# 附加指令" in prompt
        assert "严格按章节切分，一章一集" in prompt
        # How strictly to follow is expressed by the additional instruction text itself; the injection template adds no
        # strength qualifiers
        assert "必须全部落实" not in prompt

    async def test_plan_without_instructions_omits_section(self, tmp_path: Path):
        """Without instructions, the prompt has no instruction section, verbatim identical to today's pure plot-arc behavior."""
        project_dir = _write_project(tmp_path)
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "古玉藏诀", "hook": "剑诀来历成谜", "end_anchor": ANCHOR_EP1}])]
        )

        await EpisodePlanner(project_dir, generator=fake).plan()

        prompt = fake.requests[0].prompt
        assert "# 附加指令" not in prompt
        assert "必须全部落实" not in prompt

    async def test_plan_blank_instructions_treated_as_absent(self, tmp_path: Path):
        """Whitespace-only instructions count as not passed after strip: the prompt is verbatim identical to not passing them
        (no instruction section).
        """
        blank = _FakeTextGenerator(
            [_plan_response([{"title": "古玉藏诀", "hook": "剑诀来历成谜", "end_anchor": ANCHOR_EP1}])]
        )
        none = _FakeTextGenerator(
            [_plan_response([{"title": "古玉藏诀", "hook": "剑诀来历成谜", "end_anchor": ANCHOR_EP1}])]
        )

        await EpisodePlanner(_write_project(tmp_path / "b"), generator=blank).plan(instructions="   \n  ")
        await EpisodePlanner(_write_project(tmp_path / "n"), generator=none).plan()

        assert blank.requests[0].prompt == none.requests[0].prompt

    async def test_plan_with_instructions_injects_global_progress_section(self, tmp_path: Path):
        """The "global progress" section is injected only when there are instructions: planned episode count / remainder / this
        window's volume, computed in reading units.
        """
        ep1_end = _end_of(ANCHOR_EP1)
        window_chars = ep1_end + 4
        project_dir = _write_project(
            tmp_path,
            episodes=[_entry(1, 0, ep1_end)],
        )
        fake = _FakeTextGenerator([_plan_response([{"title": "乙", "hook": "乙", "end_anchor": ANCHOR_EP2}])])

        await EpisodePlanner(project_dir, generator=fake, window_chars=window_chars).plan(
            instructions="严格按章节切分，一章一集"
        )

        prompt = fake.requests[0].prompt
        remaining_units = count_reading_units(SOURCE[ep1_end:], None)
        window_units = count_reading_units(SOURCE[ep1_end : ep1_end + window_chars], None)
        assert "# 全局进度" in prompt
        assert "已规划 1 集" in prompt
        assert f"未规划余量约 {remaining_units} 字" in prompt
        assert f"本窗口为其中前 {window_units} 字" in prompt

    async def test_plan_prompt_target_volume_line_reads_explicit_units(self, tmp_path: Path):
        """When both are set the explicit volume wins: the prompt is verbatim identical to setting only episode_target_units,
        and no conversion is involved.
        """
        both = _FakeTextGenerator(
            [_plan_response([{"title": "古玉藏诀", "hook": "剑诀来历成谜", "end_anchor": ANCHOR_EP1}])]
        )
        units_only = _FakeTextGenerator(
            [_plan_response([{"title": "古玉藏诀", "hook": "剑诀来历成谜", "end_anchor": ANCHOR_EP1}])]
        )
        both_dir = _write_project(tmp_path / "b", extra={"episode_target_units": 800, "episode_target_duration": 90})
        units_dir = _write_project(tmp_path / "u", extra={"episode_target_units": 800})

        await EpisodePlanner(both_dir, generator=both).plan()
        await EpisodePlanner(units_dir, generator=units_only).plan()

        expected = _expected_planning_prompt("- 每集目标体量：约 800 字（允许为剧情完整性上下浮动）")
        assert both.requests[0].prompt == expected
        assert units_only.requests[0].prompt == expected

    async def test_plan_prompt_target_volume_line_derived_from_target_duration(self, tmp_path: Path):
        """When only the per-episode target duration is set, the prompt gives the converted volume and states the target
        duration and speaking rate, so the model knows it is an estimate.
        """
        project_dir = _write_project(tmp_path, content_mode="drama", extra={"episode_target_duration": 90})
        fake = _FakeTextGenerator(
            [
                _plan_response(
                    [
                        {
                            "title": "古玉藏诀",
                            "hook": "剑诀来历成谜",
                            "end_anchor": ANCHOR_EP1,
                            "story_beats": ["李恒获得古玉"],
                            "next_episode_teaser": "剑诀来历成谜",
                        }
                    ]
                )
            ]
        )

        await EpisodePlanner(project_dir, generator=fake).plan()

        assert fake.requests[0].prompt == _expected_planning_prompt(
            "- 每集目标体量：约 450 字（按单集目标时长 90 秒、口播语速约 5 字/秒粗略折算，允许为剧情完整性上下浮动）",
            content_mode="drama",
        )

    async def test_plan_prompt_target_volume_line_absent_when_neither_setting_is_present(self, tmp_path: Path):
        """When neither is set the current wording stays, and the no-settings path is still left to the model's judgment of the
        content.
        """
        project_dir = _write_project(tmp_path)
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "古玉藏诀", "hook": "剑诀来历成谜", "end_anchor": ANCHOR_EP1}])]
        )

        await EpisodePlanner(project_dir, generator=fake).plan()

        assert fake.requests[0].prompt == _expected_planning_prompt(_TARGET_VOLUME_UNSET_LINE)

    @pytest.mark.parametrize(
        ("content_mode", "source_kind"), [("narration", "novel"), ("drama", "novel"), ("drama", "screenplay")]
    )
    async def test_plan_prompt_locks_each_content_mode_and_source_kind(
        self, tmp_path: Path, content_mode: str, source_kind: str
    ):
        """Each combination of content mode and source kind pins the opening sentence, split rules and source section title
        verbatim; only drama has source kinds.
        """
        project_dir = _write_project(tmp_path, content_mode=content_mode, source_kinds=(source_kind,))
        draft = {"title": "古玉藏诀", "hook": "剑诀来历成谜", "end_anchor": ANCHOR_EP1}
        if content_mode == "drama":
            draft |= {"story_beats": ["李恒获得古玉"], "next_episode_teaser": None}
        fake = _FakeTextGenerator([_plan_response([draft])])

        await EpisodePlanner(project_dir, generator=fake).plan()

        assert fake.requests[0].prompt == _expected_planning_prompt(
            _TARGET_VOLUME_UNSET_LINE, content_mode=content_mode, source_kind=source_kind
        )

    async def test_plan_normal_batch_omits_ledger_stats(self, tmp_path: Path):
        """Regular (non-exhausted) batches carry no global check material, only the cumulative planned episode count."""
        window_chars = _end_of(ANCHOR_EP1) + 4
        project_dir = _write_project(tmp_path)
        fake = _FakeTextGenerator([_plan_response([{"title": "古玉藏诀", "hook": "钩子", "end_anchor": ANCHOR_EP1}])])

        result = await EpisodePlanner(project_dir, generator=fake, window_chars=window_chars).plan()

        assert result.source_exhausted is False
        assert result.ledger_stats is None
        assert result.total_planned == 1

    async def test_plan_exhausted_batch_includes_ledger_stats(self, tmp_path: Path):
        """The last batch is exhausted: attach global check material: cumulative episode count, smallest-volume episodes
        (ascending), median.
        """
        last_anchor = "卷入漩涡之中。"
        fake = _FakeTextGenerator(
            [
                _plan_response(
                    [
                        {"title": "甲", "hook": "甲", "end_anchor": ANCHOR_EP1},
                        {"title": "乙", "hook": "乙", "end_anchor": ANCHOR_EP2},
                        {"title": "丙", "hook": "丙", "end_anchor": last_anchor},
                    ]
                )
            ]
        )

        result = await EpisodePlanner(_write_project(tmp_path), generator=fake).plan()

        assert result.source_exhausted is True
        stats = result.ledger_stats
        assert stats is not None
        assert stats.total_episodes == 3
        assert [num for num, _units in stats.smallest] == [3, 2, 1]
        assert stats.median_units == 37
        assert stats.target_volume is None

    async def test_plan_exhausted_batch_reports_target_units_when_configured(self, tmp_path: Path):
        """When the episode_target_units project setting exists, the check material carries that target volume."""
        project_dir = _write_project(tmp_path, extra={"episode_target_units": 800})
        fake = _FakeTextGenerator([_plan_response(_THREE_EPISODE_DRAFT)])

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert result.ledger_stats is not None
        volume = result.ledger_stats.target_volume
        assert volume is not None
        assert (volume.units, volume.source) == (800, "units")

    async def test_plan_exhausted_batch_reports_target_volume_derived_from_duration(self, tmp_path: Path):
        """When only the per-episode target duration is set, the check material echoes the converted volume and marks its
        source, so the main Agent knows it is not a number the user gave.
        """
        project_dir = _write_project(tmp_path, extra={"episode_target_duration": 90})
        fake = _FakeTextGenerator([_plan_response(_THREE_EPISODE_DRAFT)])

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert result.ledger_stats is not None
        volume = result.ledger_stats.target_volume
        assert volume is not None
        assert (volume.units, volume.source, volume.seconds) == (450, "duration", 90)

    async def test_plan_no_new_content_early_exit_includes_ledger_stats(self, tmp_path: Path):
        """Calling again with no new content (early-exit path): no model call, still attaching global check material for
        review.
        """
        project_dir = _planned_three(tmp_path)
        fake = _FakeTextGenerator([])

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert result.source_exhausted is True
        assert fake.requests == []
        stats = result.ledger_stats
        assert stats is not None
        assert stats.total_episodes == 3
        assert [num for num, _units in stats.smallest] == [3, 2, 1]
        assert stats.median_units == 37

    async def test_plan_marks_stale_when_new_episode_num_has_downstream_products(self, tmp_path: Path):
        """If a newly committed episode number already has script artifacts on disk (e.g. replanning after resetting to an
        earlier episode, overlapping the original consumed range), mark it stale without deleting artifacts.
        """
        project_dir = _write_project(tmp_path)
        (project_dir / "scripts").mkdir()
        (project_dir / "scripts" / "episode_1.json").write_text("{}", encoding="utf-8")
        script_plan_path = project_dir / "drafts" / "episode_1" / "script_plan_segments.json"
        script_plan_path.parent.mkdir(parents=True)
        script_plan_path.write_text('{"segments": [{"segment_id": "E1S01"}]}', encoding="utf-8")
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "古玉藏诀", "hook": "剑诀来历成谜", "end_anchor": ANCHOR_EP1}])]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert result.stale_episodes == [1]
        assert result.episodes[0].ledger_status == "stale"
        eps = {e["episode"]: e for e in _load_project(project_dir)["episodes"]}
        assert eps[1]["ledger_status"] == "stale"
        assert eps[1][script_review.STALE_SCRIPT_PLAN_REVISION_FIELD] == script_review.content_fingerprint(
            script_plan_path
        )
        assert (project_dir / "scripts" / "episode_1.json").exists()

    async def test_plan_keeps_planned_when_no_downstream_products(self, tmp_path: Path):
        """The newly committed episode number has no artifacts on disk: mark planned as usual, stale_episodes is empty."""
        project_dir = _write_project(tmp_path)
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "古玉藏诀", "hook": "剑诀来历成谜", "end_anchor": ANCHOR_EP1}])]
        )

        result = await EpisodePlanner(project_dir, generator=fake).plan()

        assert result.stale_episodes == []
        assert result.episodes[0].ledger_status == "planned"


def _entry(
    num: int,
    start: int,
    end: int,
    *,
    status: str = "planned",
    title: str | None = None,
    source_file: str = "source/novel.txt",
) -> dict:
    return {
        "episode": num,
        "title": title or f"第{num}集",
        "script_file": f"scripts/episode_{num}.json",
        "source_range": {"source_file": source_file, "start": start, "end": end},
        "source_origin": "whole_source",
        "hook": f"钩子{num}",
        "ledger_status": status,
    }


def _planned_three(tmp_path: Path, *, statuses: tuple[str, str, str] = ("planned", "planned", "planned")) -> Path:
    """A project with 3 planned episodes (covering the full text): [0,a) [a,b) [b,end); the derived planning start is at the
    end.
    """
    a, b = _end_of(ANCHOR_EP1), _end_of(ANCHOR_EP2)
    project_dir = _write_project(
        tmp_path,
        episodes=[
            _entry(1, 0, a, status=statuses[0]),
            _entry(2, a, b, status=statuses[1]),
            _entry(3, b, len(SOURCE), status=statuses[2]),
        ],
    )
    for num, (s, e) in enumerate([(0, a), (a, b), (b, len(SOURCE))], start=1):
        (project_dir / "source" / f"episode_{num}.txt").write_text(SOURCE[s:e], encoding="utf-8")
    return project_dir


# Second source file: sequel content, anchors can be located uniquely
SOURCE2 = "第二部 上界风云。李恒踏入上界，灵气扑面而来。他在坊市结识了云岚宗弟子苏沐。两人结伴前往宗门，途中遭遇兽潮。"

ANCHOR2_MID = "云岚宗弟子苏沐。"


class TestSourceFingerprintGate:
    """The plan commit path records source fingerprints, and the entry comparison refuses changed sources."""

    async def test_plan_records_fingerprints_for_legacy_project_without_error(self, tmp_path: Path):
        """Existing project without fingerprint fields: the first plan runs normally and backfills them."""
        project_dir = _write_project(tmp_path)
        fake = _FakeTextGenerator([_plan_response([{"title": "t1", "hook": "h1", "end_anchor": ANCHOR_EP2}])])
        planner = EpisodePlanner(project_dir, generator=fake)

        await planner.plan()

        project = _load_project(project_dir)
        expected = hashlib.sha256(SOURCE.encode("utf-8")).hexdigest()
        assert project[SOURCE_FINGERPRINTS_KEY] == {"source/novel.txt": expected}

    async def test_plan_rejects_when_recorded_fingerprint_mismatches(self, tmp_path: Path):
        stale_fp = hashlib.sha256("旧版本原文内容".encode()).hexdigest()
        project_dir = _write_project(tmp_path, extra={SOURCE_FINGERPRINTS_KEY: {"source/novel.txt": stale_fp}})
        planner = EpisodePlanner(project_dir, generator=_FakeTextGenerator([]))

        with pytest.raises(EpisodePlanningError, match=re.escape("source/novel.txt")):
            await planner.plan()

    async def test_plan_error_names_changed_file_and_points_to_reset(self, tmp_path: Path):
        stale_fp = hashlib.sha256(b"stale").hexdigest()
        project_dir = _write_project(tmp_path, extra={SOURCE_FINGERPRINTS_KEY: {"source/novel.txt": stale_fp}})
        planner = EpisodePlanner(project_dir, generator=_FakeTextGenerator([]))

        with pytest.raises(EpisodePlanningError, match="reset_episode_planning"):
            await planner.plan()

    async def test_full_reset_clears_gate_and_plan_recovers(self, tmp_path: Path):
        """The source is replaced after a long work was planned: plan refused -> full reset -> replanning succeeds (reproducing
        the reported scenario).
        """
        project_dir = _write_project(tmp_path)
        fake = _FakeTextGenerator([_plan_response([{"title": "t1", "hook": "h1", "end_anchor": ANCHOR_EP1}])])
        await EpisodePlanner(project_dir, generator=fake).plan()

        (project_dir / "source" / "novel.txt").write_text("全新的故事内容，这是重置后的新素材。", encoding="utf-8")
        blocked = EpisodePlanner(project_dir, generator=_FakeTextGenerator([]))
        with pytest.raises(EpisodePlanningError, match=re.escape("source/novel.txt")):
            await blocked.plan()

        result = reset_episode_planning(project_dir)
        assert isinstance(result, EpisodeResetResult)
        assert SOURCE_FINGERPRINTS_KEY not in _load_project(project_dir)

        fake2 = _FakeTextGenerator([_plan_response([{"title": "t2", "hook": "h2", "end_anchor": "重置后的新素材。"}])])
        result2 = await EpisodePlanner(project_dir, generator=fake2).plan()
        assert result2.episodes[0].title == "t2"

    async def test_partial_reset_retains_prefix_and_plan_allocates_fresh_ids(self, tmp_path: Path):
        """After planning 2 episodes, partial reset from episode 2: the ledger keeps episode 1 and the planning start goes back
        to its end; new episodes from the next plan do not reuse episode ID 2.
        """
        project_dir = _write_project(tmp_path)
        fake = _FakeTextGenerator(
            [
                _plan_response(
                    [
                        {"title": "t1", "hook": "h1", "end_anchor": ANCHOR_EP1},
                        {"title": "t2", "hook": "h2", "end_anchor": ANCHOR_EP2},
                    ]
                )
            ]
        )
        await EpisodePlanner(project_dir, generator=fake).plan()
        assert [e["episode"] for e in _load_project(project_dir)["episodes"]] == [1, 2]

        result = reset_episode_planning(project_dir, episode_id=2)
        assert isinstance(result, EpisodeResetResult)

        project = _load_project(project_dir)
        assert [e["episode"] for e in project["episodes"]] == [1]
        # The planning start goes back to the end of episode 1's source range; the fingerprint fields are kept (the partial
        # reset verified they match the current source)
        assert planning_start(project, _real_discover_sources(project_dir, project)) == (
            "source/novel.txt",
            _end_of(ANCHOR_EP1),
        )
        assert SOURCE_FINGERPRINTS_KEY in project
        # Derived files of the kept segment are untouched; derived files within the reset range are deleted
        assert (project_dir / "source" / "episode_1.txt").is_file()
        assert not (project_dir / "source" / "episode_2.txt").exists()

        fake2 = _FakeTextGenerator([_plan_response([{"title": "t2b", "hook": "h2b", "end_anchor": ANCHOR_EP2}])])
        result2 = await EpisodePlanner(project_dir, generator=fake2).plan()

        assert [ep.episode for ep in result2.episodes] == [3]
        assert [e["episode"] for e in _load_project(project_dir)["episodes"]] == [1, 3]

    async def test_plan_rejects_when_source_changes_during_model_call_without_record(self, tmp_path: Path):
        """Backfill path for existing projects: the source is changed during the model call; the commit's text recheck refuses
        it and nothing is written.
        """
        project_dir = _write_project(tmp_path)
        source_path = project_dir / "source" / "novel.txt"

        class _MutatingGenerator(_FakeTextGenerator):
            async def generate(self, request, project_name=None):
                await asyncio.to_thread(source_path.write_text, "规划期间被换掉的全新原文内容。", encoding="utf-8")
                return await super().generate(request, project_name)

        fake = _MutatingGenerator([_plan_response([{"title": "t1", "hook": "h1", "end_anchor": ANCHOR_EP2}])])
        planner = EpisodePlanner(project_dir, generator=fake)

        with pytest.raises(EpisodePlanningError, match=re.escape("source/novel.txt")):
            await planner.plan()

        project = _load_project(project_dir)
        assert not project.get("episodes")
        assert SOURCE_FINGERPRINTS_KEY not in project

    async def test_plan_rejects_when_already_anchored_source_changes_during_model_call(self, tmp_path: Path):
        """Existing multi-source project: while this batch plans novel2.txt, novel.txt, which episode 1 is already anchored to,
        is changed during the model call and is refused too; rechecking only this batch's source_rel would miss this kind of
        cross-file in-range drift.
        """
        project_dir = _write_project(
            tmp_path,
            episodes=[_entry(1, 0, len(SOURCE))],
            whole_source=("novel.txt", "novel2.txt"),
        )
        (project_dir / "source" / "novel2.txt").write_text(SOURCE2, encoding="utf-8")
        novel_path = project_dir / "source" / "novel.txt"

        class _MutatingGenerator(_FakeTextGenerator):
            async def generate(self, request, project_name=None):
                await asyncio.to_thread(novel_path.write_text, "已锚定的第1集原文被换掉。", encoding="utf-8")
                return await super().generate(request, project_name)

        fake = _MutatingGenerator([_plan_response([{"title": "t3", "hook": "h3", "end_anchor": ANCHOR2_MID}])])
        planner = EpisodePlanner(project_dir, generator=fake)

        with pytest.raises(EpisodePlanningError, match=re.escape("source/novel.txt")):
            await planner.plan()

        project = _load_project(project_dir)
        assert len(project.get("episodes") or []) == 1
        assert SOURCE_FINGERPRINTS_KEY not in project

    async def test_plan_backfills_fingerprints_on_source_exhausted_early_return(self, tmp_path: Path):
        """Existing project already planned to the end of all sources: the source_exhausted early-return path does not go
        through the commit closure but must still backfill fingerprints, otherwise later same-length edits to the old text
        would be let through for lack of a baseline.
        """
        project_dir = _write_project(tmp_path, episodes=[_entry(1, 0, len(SOURCE))])
        planner = EpisodePlanner(project_dir, generator=_FakeTextGenerator([]))

        result = await planner.plan()

        assert result.source_exhausted is True
        project = _load_project(project_dir)
        expected = hashlib.sha256(SOURCE.encode("utf-8")).hexdigest()
        assert project[SOURCE_FINGERPRINTS_KEY] == {"source/novel.txt": expected}

    async def test_plan_rejects_when_source_changes_between_snapshot_and_exhausted_backfill(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Existing project already planned to the end of all sources: the source is changed after the entry snapshot and
        before the exhaustion backfill closure reads it; the backfill must compare against the entry snapshot and refuse,
        not register the changed content as a trusted baseline.
        """
        project_dir = _write_project(tmp_path, episodes=[_entry(1, 0, len(SOURCE))])
        source_path = project_dir / "source" / "novel.txt"
        call_count = 0

        def _mutating_discover_sources(project_path: Path, project: dict):
            nonlocal call_count
            call_count += 1
            # Change the source after the entry snapshot (1st read) and before the exhaustion backfill closure (2nd read)
            if call_count == 2:
                source_path.write_text("耗尽补记窗口期间被换掉的原文。", encoding="utf-8")
            return _real_discover_sources(project_path, project)

        monkeypatch.setattr("lib.episode.episode_planner.discover_sources", _mutating_discover_sources)
        planner = EpisodePlanner(project_dir, generator=_FakeTextGenerator([]))

        with pytest.raises(EpisodePlanningError, match=re.escape("source/novel.txt")):
            await planner.plan()

        project = _load_project(project_dir)
        assert SOURCE_FINGERPRINTS_KEY not in project

    async def test_plan_rejects_when_later_source_file_changes_during_model_call(self, tmp_path: Path):
        """The previous file is fully planned and this batch comes from the next file in the list: that file is changed during
        the model call, and the commit recheck refuses it.
        """
        project_dir = _write_project(
            tmp_path,
            episodes=[_entry(1, 0, len(SOURCE))],
            whole_source=("novel.txt", "novel2.txt"),
        )
        novel2_path = project_dir / "source" / "novel2.txt"
        novel2_path.write_text(SOURCE2, encoding="utf-8")

        class _MutatingGenerator(_FakeTextGenerator):
            async def generate(self, request, project_name=None):
                await asyncio.to_thread(novel2_path.write_text, "新源文件在模型调用期间被换掉。", encoding="utf-8")
                return await super().generate(request, project_name)

        fake = _MutatingGenerator([_plan_response([{"title": "t3", "hook": "h3", "end_anchor": ANCHOR2_MID}])])
        planner = EpisodePlanner(project_dir, generator=fake)

        with pytest.raises(EpisodePlanningError, match=re.escape("source/novel2.txt")):
            await planner.plan()

        project = _load_project(project_dir)
        assert len(project.get("episodes") or []) == 1
        assert SOURCE_FINGERPRINTS_KEY not in project


class TestEpisodeFileWrites:
    """The commit writes only the episode files of this batch's new episodes; other episodes' files are untouched."""

    async def test_continuing_writes_only_the_new_episode_file(self, tmp_path: Path):
        a = _end_of(ANCHOR_EP1)
        project_dir = _write_project(tmp_path, episodes=[_entry(1, 0, a)])
        sentinel = "创作者改过的集文件"
        (project_dir / "source" / "episode_1.txt").write_text(sentinel, encoding="utf-8")
        fake = _FakeTextGenerator([_plan_response([{"title": "乙", "hook": "乙", "end_anchor": ANCHOR_EP3}])])

        await EpisodePlanner(project_dir, generator=fake).plan()

        assert (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8") == sentinel
        assert (project_dir / "source" / "episode_2.txt").read_text(encoding="utf-8") == SOURCE[a:]

    async def test_a_symlinked_file_on_the_new_episode_id_is_archived_not_followed(self, tmp_path: Path):
        project_dir = _write_project(tmp_path, episodes=[])
        outside = tmp_path / "outside.txt"
        outside.write_text("外部文件", encoding="utf-8")
        (project_dir / "source" / "episode_1.txt").symlink_to(outside)
        fake = _FakeTextGenerator([_plan_response(_THREE_EPISODE_DRAFT)])

        await EpisodePlanner(project_dir, generator=fake).plan()

        assert outside.read_text(encoding="utf-8") == "外部文件"
        assert (project_dir / "source" / "episode_1.txt").read_text(encoding="utf-8") == SOURCE[: _end_of(ANCHOR_EP1)]


class TestPlanGap:
    """Plan this unsplit stretch of source text: the gap left by deleting a cut episode in the middle, ending at the gap's
    end, without replacing any episode.
    """

    @staticmethod
    def _gap_project(tmp_path: Path) -> Path:
        """Episodes 1 and 3 exist, episode 2 in the middle was deleted, [a, b) is the gap; episode 9 has its own source text
        and sits between the two.
        """
        a, b = _end_of(ANCHOR_EP1), _end_of(ANCHOR_EP2)
        own = {"episode": 9, "title": "番外", "script_file": "scripts/episode_9.json", "source_origin": "own"}
        project_dir = _write_project(
            tmp_path,
            episodes=[_entry(1, 0, a), own, _entry(3, b, len(SOURCE))],
            extra={"episode_id_high_water": 9},
        )
        (project_dir / "source" / "episode_1.txt").write_text(SOURCE[:a], encoding="utf-8")
        (project_dir / "source" / "episode_3.txt").write_text(SOURCE[b:], encoding="utf-8")
        (project_dir / "source" / "episode_9.txt").write_text("番外原文。", encoding="utf-8")
        return project_dir

    async def test_gap_is_planned_up_to_its_end_and_inserted_by_source_position(self, tmp_path: Path):
        project_dir = self._gap_project(tmp_path)
        a, b = _end_of(ANCHOR_EP1), _end_of(ANCHOR_EP2)
        # The anchor is taken in the middle of the gap; apart from the remaining whitespace, the text reaches the end of the
        # gap
        fake = _FakeTextGenerator(
            [
                _plan_response(
                    [
                        {"title": "辞别", "hook": "钩", "end_anchor": "踏上去往青云城的路。"},
                        {"title": "遇袭", "hook": "钩", "end_anchor": ANCHOR_EP2},
                    ]
                )
            ]
        )
        more = []

        async def _more() -> None:
            more.append(True)

        result = await EpisodePlanner(project_dir, generator=fake).plan(
            gap=("source/novel.txt", b), on_more_to_plan=_more
        )

        eps = _load_project(project_dir)["episodes"]
        assert [e["episode"] for e in eps] == [1, 10, 11, 9, 3]
        mid = _end_of("踏上去往青云城的路。")
        assert eps[1]["source_range"] == {"source_file": "source/novel.txt", "start": a, "end": mid}
        assert eps[2]["source_range"] == {"source_file": "source/novel.txt", "start": mid, "end": b}
        assert (project_dir / "source" / "episode_11.txt").read_text(encoding="utf-8") == SOURCE[mid:b]
        # Episode 3 is kept as-is
        assert eps[4] == _entry(3, b, len(SOURCE))
        assert result.source_exhausted is True
        assert more == []
        prompt = fake.requests[0].prompt
        assert SOURCE[a:b] in prompt
        assert SOURCE[b:] not in prompt
        assert "之后紧接着已经规划好的下一集" in prompt

    async def test_gap_before_the_first_cut_episode_goes_before_it(self, tmp_path: Path):
        a = _end_of(ANCHOR_EP1)
        project_dir = _write_project(tmp_path, episodes=[_entry(5, a, len(SOURCE))], extra={"episode_id_high_water": 5})
        (project_dir / "source" / "episode_5.txt").write_text(SOURCE[a:], encoding="utf-8")
        fake = _FakeTextGenerator([_plan_response([{"title": "甲", "hook": "甲", "end_anchor": ANCHOR_EP1}])])

        await EpisodePlanner(project_dir, generator=fake).plan(gap=("source/novel.txt", a))

        eps = _load_project(project_dir)["episodes"]
        assert [e["episode"] for e in eps] == [6, 5]
        assert eps[0]["source_range"] == {"source_file": "source/novel.txt", "start": 0, "end": a}

    async def test_gap_that_is_no_longer_unsplit_is_rejected(self, tmp_path: Path):
        project_dir = _planned_three(tmp_path)
        before = (project_dir / "project.json").read_text(encoding="utf-8")
        fake = _FakeTextGenerator([])

        with pytest.raises(EpisodePlanningError):
            await EpisodePlanner(project_dir, generator=fake).plan(gap=("source/novel.txt", _end_of(ANCHOR_EP2) - 2))

        assert fake.requests == []
        assert (project_dir / "project.json").read_text(encoding="utf-8") == before

    async def test_a_large_gap_queues_the_next_window(self, tmp_path: Path):
        project_dir = self._gap_project(tmp_path)
        b = _end_of(ANCHOR_EP2)
        fake = _FakeTextGenerator(
            [_plan_response([{"title": "辞别", "hook": "钩", "end_anchor": "踏上去往青云城的路。"}])]
        )
        more = []

        async def _more() -> None:
            more.append(True)

        planner = EpisodePlanner(project_dir, generator=fake, window_chars=30)
        result = await planner.plan(gap=("source/novel.txt", b), on_more_to_plan=_more)

        assert more == [True]
        assert result.source_exhausted is False
        assert [e["episode"] for e in _load_project(project_dir)["episodes"]] == [1, 10, 9, 3]
