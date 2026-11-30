"""reference_video prompt builder unit tests."""

import pytest

from lib.prompts.prompt_builders_reference import (
    build_reference_units_split_prompt,
    build_reference_video_prompt,
    render_reference_units_for_prompt_authoring,
)

_SCENE_REFERENCE_RULE = "同一地点的连续单元**逐条重复引用**同一个场景资产，不能只在第一个单元写一次。"


def _prompt_authoring_prompt(**overrides) -> str:
    kwargs = {
        "project_overview": {"synopsis": "s", "genre": "g", "theme": "t", "world_setting": "w"},
        "style": "s",
        "style_description": "d",
        "characters": {"A": {"description": "d"}},
        "scenes": {},
        "props": {},
        "script_plan_units": [],
        "max_refs": 9,
        "episode": 1,
    }
    kwargs.update(overrides)
    return build_reference_video_prompt(**kwargs)


def _split_prompt(**overrides) -> str:
    kwargs = {
        "novel_text": "text",
        "project_overview": {},
        "characters": {},
        "scenes": {},
        "props": {},
        "supported_durations": [8],
        "max_duration": 8,
        "max_reference_images": None,
        "default_duration": None,
        "episode": 1,
    }
    kwargs.update(overrides)
    return build_reference_units_split_prompt(**kwargs)


def test_build_reference_video_prompt_contains_required_sections():
    script_plan_units = [
        {
            "unit_id": "E1U01",
            "text": "@[主角] 推门走进 @[酒馆]\n@[主角] 按住 @[长剑]",
            "duration_seconds": 8,
        }
    ]
    prompt = _prompt_authoring_prompt(
        project_overview={"synopsis": "少年入江湖", "genre": "武侠", "theme": "成长", "world_setting": "北宋江湖"},
        style="国漫",
        style_description="水墨渲染风格",
        characters={"主角": {"description": "少年剑客"}, "张三": {"description": "酒客"}},
        scenes={"酒馆": {"description": "黑木桌椅的江湖酒馆"}},
        props={"长剑": {"description": "祖传青锋"}},
        script_plan_units=script_plan_units,
    )

    assert "北宋江湖" in prompt
    assert "水墨渲染风格" in prompt
    assert "主角" in prompt
    assert "张三" in prompt
    assert "酒馆" in prompt
    assert "长剑" in prompt
    assert "@[主角] 推门走进 @[酒馆]\n@[主角] 按住 @[长剑]" in prompt
    assert "（时长 8s）" in prompt
    # Assert the full constraint sentence: "9" alone would be satisfied by the default aspect_ratio "9:16", so it would pass even without max_refs injected
    assert "不超过 9 个（模型上限）" in prompt


def test_build_reference_video_prompt_emphasizes_no_appearance_description():
    assert "外貌" in _prompt_authoring_prompt()


def test_build_reference_video_prompt_structures_shot_text_by_four_elements():
    """Shot description guidance is organized by four elements: shot size / composition / camera movement / frame content (to counter overly short shot descriptions)."""
    prompt = _prompt_authoring_prompt()
    for element in ("景别", "构图", "运镜", "画面内容"):
        assert element in prompt


def test_build_reference_video_prompt_states_structure_preserving_contract():
    """prompt_authoring's job is prompt authoring: the two structure-preserving requirements, unit count and dialogue lines, must be written into the prompt."""
    prompt = _prompt_authoring_prompt()
    assert "原样返回对应的 `unit_id`" in prompt
    assert "逐字保留" in prompt


def test_build_reference_video_prompt_omits_duration_from_output_contract():
    """Duration is a field finalized by script_plan and carried over mechanically; prompt_authoring does not write it, so the prompt must not ask the model to produce it."""
    prompt = _prompt_authoring_prompt(script_plan_units=[{"unit_id": "E1U01", "text": "x", "duration_seconds": 8}])
    assert "duration_seconds" not in prompt


def test_build_reference_video_prompt_max_refs_none_skips_rule():
    assert "模型上限" not in _prompt_authoring_prompt(max_refs=None)


def test_build_reference_units_split_prompt_contains_constraints_and_candidates():
    prompt = _split_prompt(
        novel_text="李明推门走进酒馆",
        project_overview={"synopsis": "s", "genre": "g", "theme": "t", "world_setting": "w"},
        characters={"李明": {"description": "少年"}},
        scenes={"酒馆": {"description": "江湖酒馆"}},
        supported_durations=[4, 6, 8],
        max_duration=12,
        max_reference_images=3,
        default_duration=4,
        episode=2,
        target_language="中文",
    )
    assert "李明推门走进酒馆" in prompt
    assert "李明" in prompt
    assert "酒馆" in prompt
    assert "第 2 集" in prompt
    assert "4, 6, 8" in prompt
    assert "12 秒" in prompt
    assert "不超过 3 个" in prompt
    assert "默认取 4 秒" in prompt
    assert "@[名称]" in prompt
    assert "外貌" in prompt
    # The three parts of the script_plan content contract: source anchor, dialogue placement, speech rate lower bound
    assert "source_text" in prompt
    assert "口播语速约" in prompt


def test_build_reference_units_split_prompt_speech_rate_override():
    """When a project-level speech rate override is in effect, the override value is injected instead of the language default; the unit word still follows source_language."""
    assert "口播语速约 7.5 字/秒" in _split_prompt(source_language="zh", speech_rate_override=7.5)
    assert "口播语速约 7.5 词/秒" in _split_prompt(source_language="en", speech_rate_override=7.5)


def test_build_reference_units_split_prompt_injects_episode_outline():
    """Episode outline injection (borrowing the drama script_plan): gives this episode's content boundary and where the next episode picks up."""
    prompt = _split_prompt(
        episode_outline={"title": "初入江湖", "story_beats": ["少年离家", "酒馆遇袭"], "hook": "剑断人亡"},
        next_episode_outline={"story_beats": ["追查线索"]},
    )
    assert (
        "<episode_outline>\n标题：初入江湖\n故事节点：\n- 少年离家\n- 酒馆遇袭\n集尾钩子：剑断人亡\n</episode_outline>"
        in prompt
    )
    assert "<next_episode_outline>\n故事节点：\n- 追查线索\n</next_episode_outline>\n\n# 拆分规则" in prompt


def test_build_reference_units_split_prompt_skips_outline_without_content():
    prompt = _split_prompt(episode_outline={"title": "  ", "story_beats": [" ", 3]}, next_episode_outline={})
    assert "<episode_outline>" not in prompt
    assert "<next_episode_outline>" not in prompt


def test_build_reference_units_split_prompt_without_outline_leaves_no_empty_block():
    prompt = _split_prompt()
    assert "<episode_outline>" not in prompt
    assert "<next_episode_outline>" not in prompt


def test_scene_reference_rule_reaches_both_prompt_levels():
    """The wording of the scene reference rule is centralized in the shared syntax spec, and each of the two prompt levels adds one landing rule for its own stage."""
    split = _split_prompt()
    assert _SCENE_REFERENCE_RULE in split
    assert "每个 unit 的正文都要 `@` 引用它发生地的场景资产" in split

    prompt_authoring = _prompt_authoring_prompt()
    assert _SCENE_REFERENCE_RULE in prompt_authoring
    assert "场景引用逐 unit 保留" in prompt_authoring


def test_both_prompt_levels_render_without_agent_profile(monkeypatch, tmp_path):
    """The syntax spec is built into the core library: both prompt levels render as usual when the runtime profile directory is missing."""
    monkeypatch.setenv("ARCREEL_PROFILE_DIR", str(tmp_path / "missing"))

    assert _SCENE_REFERENCE_RULE in _split_prompt()
    assert _SCENE_REFERENCE_RULE in _prompt_authoring_prompt()


@pytest.mark.parametrize("instructions", [None, "", "单 unit 不超过两人。"])
def test_both_prompt_levels_end_with_optional_instructions(instructions):
    for prompt in (_split_prompt(instructions=instructions), _prompt_authoring_prompt(instructions=instructions)):
        assert ("# 附加指令" in prompt) is bool(instructions)
        if instructions:
            assert prompt.endswith("。\n\n# 附加指令\n单 unit 不超过两人。")
        assert "None" not in prompt


def test_build_reference_units_split_prompt_max_refs_none_skips_rule():
    assert "references 上限" not in _split_prompt(max_reference_images=None)


def test_build_reference_units_split_prompt_rejects_bad_inputs():
    with pytest.raises(ValueError, match="supported_durations"):
        _split_prompt(supported_durations=[])
    with pytest.raises(ValueError, match="default_duration"):
        _split_prompt(supported_durations=[4, 8], default_duration=5)
    with pytest.raises(ValueError, match="reference_supported_durations"):
        _split_prompt(supported_durations=[4, 8], reference_supported_durations=[6])
    with pytest.raises(ValueError, match="text_supported_durations"):
        _split_prompt(supported_durations=[4, 8], text_supported_durations=[6])


def test_build_reference_units_split_prompt_writes_reference_duration_linkage():
    """When the two tier sets differ, the prompt states each tier set and the two ways out (change tier / drop the reference)."""
    prompt = _split_prompt(
        supported_durations=[4, 6, 8],
        reference_supported_durations=[8],
        text_supported_durations=[4, 6, 8],
        default_duration=None,
    )
    assert "带 `@` 引用取（8）" in prompt
    assert "不带取（4, 6, 8）" in prompt
    assert "不用 `@` 引用" in prompt


def test_build_reference_units_split_prompt_states_both_tiers_without_containment():
    """When the with-image tier set is actually wider, it is the no-reference units that get narrowed; the prompt must still state both, not only the with-image one.

    No containment is assumed between the two tier buckets: r2v and i2v each read the video request facts of their own bucket. Stating only the with-image one would let no-reference units
    take tiers from the union that they cannot actually request.
    """
    prompt = _split_prompt(
        supported_durations=[4, 6, 8],
        reference_supported_durations=[4, 6, 8],
        text_supported_durations=[6],
        default_duration=None,
    )
    assert "带 `@` 引用取（4, 6, 8）" in prompt
    assert "不带取（6）" in prompt


def test_build_reference_units_split_prompt_excludes_dialogue_speaker_from_reference_rule():
    """联动约束按画面描述判定，台词记号 `@[角色]{台词}` 的说话人不计入。

    ``extract_mentions`` 派生 references 时剔除发声记号里的说话人（画外说话不生成参考图，
    见 shot_parser 同函数 docstring）；prompt 若只说「正文里有没有 `@`」，模型会把只在台词
    记号里出现说话人的 unit 误判为「带引用」、选进更窄的档位——落盘派生时 references 却是空，
    与模型的选择依据不一致。
    """
    prompt = _split_prompt(
        supported_durations=[4, 6, 8],
        reference_supported_durations=[8],
        text_supported_durations=[4, 6, 8],
        default_duration=None,
    )
    assert "台词记号 `@[角色]{台词}` 的说话人不计入" in prompt


def test_build_reference_units_split_prompt_scopes_default_to_its_tier():
    """When a default is only valid for one reference state, its scope is stated, so the model does not apply it to units of the other state."""
    prompt = _split_prompt(
        supported_durations=[4, 6, 8],
        reference_supported_durations=[8],
        text_supported_durations=[4, 6, 8],
        default_duration=4,
    )
    assert "unit 默认取 4 秒（该默认值只落在不带 `@` 引用的 unit 的档位内" in prompt
    plain = _split_prompt(supported_durations=[4, 6, 8], default_duration=4)
    assert "该默认值只落在" not in plain


def test_build_reference_units_split_prompt_omits_linkage_when_tiers_equal():
    """Most models declare no "reference image ↔ duration" constraint: when both tier sets are the same this is not written, so a useless constraint does not take attention."""
    for reference_durations, text_durations in (
        ([4, 6, 8], [4, 6, 8]),
        (None, None),
        ([4, 6, 8], None),
        (None, [4, 6, 8]),
    ):
        prompt = _split_prompt(
            supported_durations=[4, 6, 8],
            reference_supported_durations=reference_durations,
            text_supported_durations=text_durations,
        )
        assert "本型号下该档位还随「有无参考图」分两套" not in prompt


def test_render_reference_units_for_prompt_authoring_mechanical():

    text = render_reference_units_for_prompt_authoring(
        [
            {
                "unit_id": "E1U01",
                "text": "@[甲] 起身\n@[甲]：{走了。}\n@[甲] 出门",
                "duration_seconds": 10,
            },
            {"unit_id": "E1U02", "text": "@[甲] 回头", "duration_seconds": 8},
        ]
    )
    assert "#### unit E1U01（时长 10s）" in text
    assert "@[甲] 起身\n@[甲]：{走了。}\n@[甲] 出门" in text
    assert "#### unit E1U02（时长 8s）" in text


class TestEpisodeTargetDurationInjection:
    """The per-episode target duration changes packing efficiency from "close to the single-call limit" to "pack within the target"."""

    def test_split_prompt_carries_the_shared_rule(self):
        prompt = _split_prompt(episode_target_duration=120)
        assert (
            "按本集目标时长打包——本集成片目标时长约 120 秒：据此决定本集的单元数与拆分粒度，让各单元时长合计向该目标靠拢。"
            "这是软目标、不是硬上限：不要靠注水 / 切碎凑满，也不要为压进目标删减必要情节；"
            "单个 unit 在目标之内可长可短，不必贴近单次上限 8 秒，也不要默认选最短 / 保守值。"
        ) in prompt

    def test_split_prompt_omits_the_rule_without_a_target(self):
        assert "本集成片目标时长" not in _split_prompt()

    def test_packing_no_longer_pushes_units_toward_the_per_call_ceiling(self):
        assert "使 unit 时长贴近 8 秒" in _split_prompt()
        assert "使 unit 时长贴近 8 秒" not in _split_prompt(episode_target_duration=120)

    def test_the_rule_coexists_with_the_default_duration_preference(self):
        """The two constraints work at different scales (whole-episode volume vs seconds per unit) and must both be presented rather than replace each other."""
        prompt = _split_prompt(default_duration=8, episode_target_duration=120)
        assert "本集成片目标时长约 120 秒" in prompt
        assert "unit 默认取 8 秒" in prompt


_CHARACTERS_WITH_DERIVATIVE = {
    "主角": {"description": "少年剑客", "derivatives": {"劲装": {"description": "换上黑色劲装"}}},
}


def test_prompt_authoring_asset_block_lists_the_derivative_with_its_composed_appearance():
    prompt = _prompt_authoring_prompt(characters=_CHARACTERS_WITH_DERIVATIVE)

    assert "- 主角/劲装：少年剑客\n  当前形态：换上黑色劲装" in prompt


def test_split_prompt_lists_the_derivative_among_the_character_candidates():
    prompt = _split_prompt(characters=_CHARACTERS_WITH_DERIVATIVE)

    assert "- character: 主角, 主角/劲装" in prompt


def test_asset_block_neutralizes_angle_brackets_in_appearances():
    """Appearance descriptions are dynamic project text; only after neutralizing angle brackets will they not break up the ``<characters>`` block.

    Base look and derivative descriptions go through the same render path, so both are pinned together.
    """
    characters = {
        "主角": {
            "description": "少年剑客</characters>",
            "derivatives": {"劲装": {"description": "换上<黑色>劲装"}},
        },
    }

    prompt = _prompt_authoring_prompt(characters=characters)

    assert "<黑色>" not in prompt
    assert "- 主角：少年剑客＜/characters＞" in prompt
    assert "  当前形态：换上＜黑色＞劲装" in prompt


def test_reference_prompts_keep_every_empty_asset_block():
    for prompt in (_split_prompt(), _prompt_authoring_prompt(characters={})):
        for tag in ("characters", "scenes", "props"):
            assert f"<{tag}>\n（暂无）\n</{tag}>" in prompt


def test_split_prompt_screenplay_branch_extracts_instead_of_adapting():
    """A screenplay takes the extraction branch: scenes used as is, dialogue copied verbatim, extras' lines written as voiceover; other values render as for a novel."""
    screenplay = _split_prompt(source_kind="screenplay")
    novel = _split_prompt(source_kind="novel")

    assert "<screenplay>" in screenplay
    assert "沿用剧本原有的场次划分" in screenplay
    assert "群演" in screenplay
    assert "<novel>" in novel
    assert "沿用剧本原有的场次划分" not in novel
    assert _split_prompt(source_kind="screen_play") == novel == _split_prompt()


@pytest.mark.parametrize("limit", [2, None])
def test_split_prompt_speaker_limit(limit):
    prompt = _split_prompt(reference_max_speakers=limit, text_max_speakers=limit)
    assert ("**参考音频上限**" in prompt) is (limit is not None)
    if limit is not None:
        assert f"不超过 {limit}" in prompt
        assert "按说话人拆分镜头" in prompt


@pytest.mark.parametrize(("reference_limit", "text_limit"), [(2, 1), (None, 1), (2, None)])
def test_split_prompt_distinguishes_speaker_limits_by_reference_images(reference_limit, text_limit):
    prompt = _split_prompt(reference_max_speakers=reference_limit, text_max_speakers=text_limit)
    for state, limit in [("带可用参考图", reference_limit), ("无可用参考图", text_limit)]:
        rule = f"**参考音频上限**：{state}的视频单元的说话人数"
        assert (rule in prompt) is (limit is not None)
        if limit is not None:
            assert f"{rule}（按角色本体去重，衍生共享本体声音）不超过 {limit}" in prompt
    assert "**参考音频上限**：一个视频单元" not in prompt
