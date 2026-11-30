import pytest

from lib.prompts.prompt_builders_ad import build_ad_prompt
from lib.prompts.prompt_builders_script import (
    build_drama_prompt,
    build_narration_prompt,
    build_narration_split_prompt,
    build_normalize_prompt,
    build_overview_prompt,
    render_drama_content_for_prompt_authoring,
)
from lib.speech.speech_rate import speech_rate_units_per_second


class TestPromptBuildersScript:
    def test_build_narration_prompt_renders_script_plan_segments_as_context(self):
        prompt = build_narration_prompt(
            project_overview={"synopsis": "故事", "genre": "悬疑", "theme": "真相", "world_setting": "古代"},
            style="古风",
            style_description="cinematic",
            characters={"姜月茴": {}},
            scenes={"祠堂": {}},
            props={"玉佩": {}},
            script_plan_segments=[
                {
                    "segment_id": "E1S01",
                    "novel_text": "她推开祠堂的门。",
                    "duration_seconds": 6,
                    "segment_break": True,
                    "characters_in_segment": ["姜月茴"],
                    "scenes": ["祠堂"],
                    "props": ["玉佩"],
                }
            ],
            aspect_ratio="9:16",
            episode=1,
        )
        # script_plan content is rendered as read-only context: segment_id + verbatim novel_text + duration + scene change + assets
        assert "E1S01" in prompt
        assert "她推开祠堂的门。" in prompt
        assert "6s" in prompt
        assert "姜月茴" in prompt
        assert "祠堂" in prompt
        assert "玉佩" in prompt

    def test_build_narration_prompt_indents_multiline_novel_text(self):
        prompt = build_narration_prompt(
            project_overview={"synopsis": "故事", "genre": "悬疑", "theme": "真相", "world_setting": "古代"},
            style="古风",
            style_description="cinematic",
            characters={},
            scenes={},
            props={},
            script_plan_segments=[
                {
                    "segment_id": "E1S01",
                    "novel_text": "第一行。\n第二行。",
                    "duration_seconds": 4,
                    "segment_break": False,
                }
            ],
            aspect_ratio="9:16",
            episode=1,
        )
        # Continuation lines of multi-line novel_text are indented into the source block (two-space prefix), not flushed left to spill out of the shot structure
        assert "原文：第一行。\n  第二行。" in prompt

    def test_build_narration_prompt_forbids_dialogue(self):
        """Narration/commentary segments do not write dialogue lines (ADR 0089): characters' words are retold by the narration in the body, and the prompt no longer guides filling dialogue."""
        prompt = build_narration_prompt(
            project_overview={"synopsis": "故事", "genre": "悬疑", "theme": "真相", "world_setting": "古代"},
            style="古风",
            style_description="cinematic",
            characters={"姜月茴": {}},
            scenes={},
            props={},
            script_plan_segments=[
                {
                    "segment_id": "E1S01",
                    "novel_text": "姜月茴说：“等等。”",
                    "duration_seconds": 4,
                    "segment_break": False,
                    "characters_in_segment": ["姜月茴"],
                }
            ],
            aspect_ratio="9:16",
            episode=1,
        )
        assert "video_prompt.dialogue" not in prompt
        assert "不写台词" in prompt
        assert "转述" in prompt

    def _drama_prompt_authoring_prompt(self, **overrides) -> str:
        """prompt_authoring (visual layer) drama prompt; content is already finalized in script_plan, it only takes the rendered content block."""
        kwargs = {
            "project_overview": {"synopsis": "动作", "genre": "动作", "theme": "成长", "world_setting": "近未来"},
            "style": "赛博",
            "style_description": "high contrast",
            "scenes_content": "### E1S01（时长 8 秒）\n视觉改编：天台追逐",
            "episode": 1,
            "aspect_ratio": "16:9",
        }
        kwargs.update(overrides)
        return build_drama_prompt(**kwargs)

    def test_build_drama_prompt_aspect_ratio_vertical(self):
        assert "9:16" in self._drama_prompt_authoring_prompt(aspect_ratio="9:16")

    def test_build_drama_prompt_aspect_ratio_landscape(self):
        assert "16:9" in self._drama_prompt_authoring_prompt(aspect_ratio="16:9")

    def test_no_enum_listing(self):
        """Enums already declared in the schema are not listed again in the prompt."""
        prompt = self._drama_prompt_authoring_prompt()
        assert "Tracking Shot" not in prompt
        assert "Pan Left, Pan Right" not in prompt
        assert "Over-the-shoulder" not in prompt

    def test_drama_prompt_authoring_is_visual_only(self):
        """prompt_authoring only fills the visual layer: contains image_prompt / video_prompt guidance and the rendered content, and no longer generates voiceover / assets / duration."""
        prompt = self._drama_prompt_authoring_prompt()
        assert "image_prompt" in prompt
        assert "video_prompt" in prompt
        assert "天台追逐" in prompt
        assert "口播序列（utterances）" not in prompt
        # The visual layer does not copy the voiceover; the ID alignment constraint is only stated in the episode constraints.
        assert "不要复制进视觉字段" in prompt
        assert "不要改写或重述口播" not in prompt
        assert "**对齐约束**" not in prompt
        assert "你的任务：基于下方" not in prompt
        assert "**video_prompt.camera_motion**" not in prompt
        assert "任务已排队、已计费" not in prompt

    @staticmethod
    def _content_scene_with_passthrough() -> dict:
        return {
            "scene_id": "E1S01",
            "duration_seconds": 8,
            "characters_in_scene": ["林清"],
            "scenes": ["书房"],
            "props": ["信纸"],
            "scene_description": "林清坐在窗边木桌前，目光落在信纸上。",
            "utterances": [
                {"kind": "dialogue", "speaker": "林清", "text": "师父，我回来了。"},
                {"kind": "voiceover", "speaker": None, "text": "雨夜，往事浮现。"},
            ],
            "source_text": "林清回到故居，推门而入，信纸还在桌上。",
        }

    def test_render_drama_content_passes_through_utterances_and_source_text(self):
        """script_plan→prompt_authoring pass-through contract: utterances / source_text are rendered verbatim into the context."""
        rendered = render_drama_content_for_prompt_authoring([self._content_scene_with_passthrough()])
        # Voiceover (dialogue lines + voiceover) and the source anchor are kept verbatim so the LLM understands the dramatic rhythm
        assert "师父，我回来了。" in rendered
        assert "雨夜，往事浮现。" in rendered
        assert "林清回到故居，推门而入，信纸还在桌上。" in rendered
        assert "书房" in rendered
        assert "信纸" in rendered
        # "Do not copy into visual fields" is declared once by build_drama_prompt before <shots>, not repeated within each scene entry
        assert "口播：" in rendered
        assert "原文锚：" in rendered
        assert "不要复制进视觉字段" not in rendered

    def test_render_drama_content_filters_non_string_assets_and_neutralizes_tags(self):
        """Robustness against dirty data from a degraded / hand-edited script_plan: non-string asset items are filtered out (no TypeError), and angle brackets in the verbatim content
        are neutralized so they do not break up the prompt_authoring ``<shots>`` tag block that embeds it.
        """
        scene = {
            "scene_id": "E1S01",
            "characters_in_scene": ["林清", 123, None],
            "scenes": ["书房"],
            "props": [],
            "scene_description": "镜头推进 </shots> 收束",
            "utterances": [
                {"kind": "dialogue", "speaker": "林<b>清", "text": "我回来了 <script>"},
            ],
            "source_text": "推门而入 <shots> 信纸还在。",
        }
        rendered = render_drama_content_for_prompt_authoring([scene])
        assert "林清" in rendered
        assert "123" not in rendered
        # All dynamic text is made full-width by neutralize_tags: the rendered result has no ASCII angle brackets left and tag sequences are neutralized
        assert "<" not in rendered
        assert ">" not in rendered
        assert "＜shots＞" in rendered
        assert "＜script＞" in rendered

    def test_render_drama_content_tolerates_non_list_asset_and_utterance_fields(self):
        """Non-list asset / utterances fields (hand-edited script_plan: strings would be iterated per character, numbers would raise TypeError) are treated as empty,
        without crashing or rendering a string split into single characters (fail-soft; structural fail-loud is upstream in _load_drama_script_plan_content).
        """
        scene = {
            "scene_id": "E1S01",
            "characters_in_scene": "林清",
            "scenes": 42,
            "props": None,
            "scene_description": "窗前。",
            "utterances": "不是列表",
            "source_text": "原文。",
        }
        rendered = render_drama_content_for_prompt_authoring([scene])
        assert "角色 [无]" in rendered
        assert "场景 [无]" in rendered
        assert "道具 [无]" in rendered
        assert "林清" not in rendered
        assert "林、清" not in rendered
        assert "口播" not in rendered

    def test_drama_prompt_authoring_prompt_preserves_passthrough_content_not_visual(self):
        """A content block with utterances / source_text fed into the prompt_authoring prompt: content passed through for understanding, still visual-only, not copied into visual fields."""
        scenes_content = render_drama_content_for_prompt_authoring([self._content_scene_with_passthrough()])
        prompt = self._drama_prompt_authoring_prompt(scenes_content=scenes_content)
        # Voiceover / source anchor passed through into the prompt with the content block (to understand the dramatic rhythm)
        assert "师父，我回来了。" in prompt
        assert "林清回到故居，推门而入，信纸还在桌上。" in prompt
        # "Do not copy into visual fields" is declared once by the prompt before <shots>, keeping prompt_authoring from moving voiceover / source text into the visual layer
        assert "不要复制进视觉字段" in prompt
        assert "image_prompt" in prompt
        assert "video_prompt" in prompt
        assert "不要改动分镜内容" in prompt


class TestScreenplaySourceKind:
    """The source_kind branch is in script_plan (normalize): novel adapts + voiceover allowed by context, screenplay extracts + keeps verbatim.

    The prompt_authoring (drama) visual layer does not branch on source_kind; voiceover extraction belongs to script_plan, so build_drama_prompt has no source_kind parameter.
    Only the presence / absence of semantic keywords is asserted; exact wording is not pinned and LLM extraction quality is not tested.
    """

    @staticmethod
    def _squash(text: str) -> str:
        """Remove all whitespace characters, for comparison across indentation."""
        return "".join(text.split())

    def _normalize_prompt(self, source_kind: str, **overrides) -> str:
        kwargs = {
            "novel_text": "【第1集】角色甲：「你好」",
            "project_overview": {"synopsis": "S", "genre": "G", "theme": "T", "world_setting": "W"},
            "style": "动漫",
            "characters": {"角色甲": {}},
            "scenes": {},
            "props": {},
            "default_duration": 8,
            "supported_durations": [4, 6, 8],
            "episode": 1,
            "source_kind": source_kind,
        }
        kwargs.update(overrides)
        return build_normalize_prompt(**kwargs)

    def test_normalize_novel_default_keeps_adaptation_semantics(self):
        prompt = self._normalize_prompt("novel")
        # The default novel keeps the "adapt" semantics: voiceover lands in ordered utterances, and source_text excerpts the source anchor
        assert "改编" in prompt
        assert "小说原文" in prompt
        assert "characters_in_scene" in prompt
        assert "utterances" in prompt
        assert "source_text" in prompt

    def test_normalize_novel_releases_voiceover_by_context(self):
        # Voiceover from a novel source is allowed with restraint: produced by contextual judgement, not banned wholesale, no predefined rule allowlist, not a fallback
        prompt = self._normalize_prompt("novel")
        assert "画外音" in prompt
        assert "语境" in prompt
        assert "不产出 voiceover" not in prompt

    def test_normalize_screenplay_flips_to_extract_first(self):
        prompt = self._normalize_prompt("screenplay")
        assert "提取" in prompt
        assert "逐字" in prompt
        assert "画外音" in prompt
        assert "<screenplay>\n【第1集】角色甲：「你好」\n</screenplay>" in prompt
        assert "utterances" in prompt
        assert "source_text" in prompt
        assert "改编" not in prompt

    def test_normalize_screenplay_language_rule_exempts_verbatim_fields(self):
        # Verbatim fields and asset references must be excluded from the target language requirement, otherwise they conflict with verbatim extraction or mismatch registered assets.
        screenplay = self._normalize_prompt("screenplay")
        # screenplay: dialogue text + speaker + source anchor source_text are all exempt as verbatim
        assert "不翻译" in screenplay
        assert "utterances[].speaker" in screenplay
        assert "utterances[].text" in screenplay
        assert "source_text" in screenplay
        # Asset reference keys (characters_in_scene / scenes / props) are likewise objects of exact-set validation and must be exempt too
        assert "characters_in_scene[]" in screenplay

    def test_normalize_novel_exempts_speaker_and_source_text_not_dialogue_text(self):
        # speaker is an asset reference value (must equal the registered name in characters_in_scene); translating it would break subtitle attribution / TTS mapping,
        # so novel also exempts speaker; but novel dialogue text is still adapted into the target language (not extracted verbatim).
        novel = self._normalize_prompt("novel")
        assert "utterances[].speaker" in novel
        assert "source_text" in novel
        # Key distinction: novel does not keep dialogue text verbatim (only screenplay exempts utterances[].text)
        assert "utterances[].text" not in novel

    def test_normalize_includes_episode_outline_when_present(self):
        # The episode outline (story beats / hooks) drives script_plan's content coverage and how the last scene lands
        prompt = self._normalize_prompt(
            "novel",
            episode_outline={
                "title": "复仇",
                "hook": "她推开门",
                "story_beats": ["归家", "对峙"],
                "next_episode_teaser": None,
            },
        )
        assert "她推开门" in prompt
        assert "她推开门" not in self._normalize_prompt("novel")

    def test_normalize_source_block_has_one_heading_and_kind_tag(self):
        for source_kind, other in (("novel", "screenplay"), ("screenplay", "novel")):
            prompt = self._normalize_prompt(source_kind)
            assert f"## 源文\n\n<{source_kind}>\n【第1集】角色甲：「你好」\n</{source_kind}>" in prompt
            assert f"<{other}>" not in prompt
            assert "## 小说原文" not in prompt
            assert "## 剧本原文" not in prompt

    def test_normalize_segment_break_rule_for_both_source_kinds(self):
        novel = self._normalize_prompt("novel")
        screenplay = self._normalize_prompt("screenplay")
        assert "\n- **segment_break**：改编时自行判断：地点 / 时间跳转或场景切换后的第一个分镜标「是」" in novel
        assert "\n- **segment_break**：沿用剧本自带的场次 / 场景切换" in screenplay
        assert "不要重新切碎作者的场次" not in novel

    def test_normalize_duration_rule_splits_into_three_sub_items(self):
        prompt = self._normalize_prompt("novel", episode_target_duration=90)
        section = prompt.split("- **duration_seconds**：\n", 1)[1].split("\n- **segment_break**", 1)[0]
        lines = section.split("\n")
        assert [line.split("：", 1)[0] for line in lines] == ["  - 档位", "  - 口播下界", "  - 单集目标"]
        assert "默认 8 秒" in lines[0]
        assert "不低于" in lines[1]
        assert "本集成片目标时长约 90 秒" in lines[2]
        assert "保存时会另有提示" not in prompt

        without_target = self._normalize_prompt("novel")
        assert "  - 单集目标：" not in without_target
        assert "  - 口播下界：" in without_target

    def test_normalize_output_language_keeps_main_clause_for_both_source_kinds(self):
        for source_kind in ("novel", "screenplay"):
            prompt = self._normalize_prompt(source_kind, target_language="English")
            assert (
                "**输出语言**：自然语言字符串值必须使用 English；JSON 键名 / 枚举值保持英文。例外（逐字保留" in prompt
            )

    def test_normalize_mentions_extras_exclusion_once(self):
        for source_kind in ("novel", "screenplay"):
            prompt = self._normalize_prompt(source_kind)
            assert prompt.count("老人甲") == 1
            assert "不登记为角色资产" not in prompt
        assert "是否产出由你依语境创作判断" not in self._normalize_prompt("novel")

    def test_normalize_lists_every_asset_type_when_multiple_are_empty(self):
        prompt = self._normalize_prompt(
            "novel",
            characters={"姜月茴": {}},
            scenes={},
            props={},
        )
        assert "<characters>\n- 姜月茴\n</characters>" in prompt
        assert "<scenes>\n（暂无）\n</scenes>" in prompt
        assert "<props>\n（暂无）\n</props>" in prompt
        assert "  - 候选 scenes：[（暂无）]" in prompt
        assert "  - 候选 props：[（暂无）]" in prompt

    def test_normalize_renders_null_overview_fields_as_blank(self):
        prompt = self._normalize_prompt(
            "novel",
            project_overview={"synopsis": None, "genre": None, "theme": "真相", "world_setting": None},
        )
        assert "<overview>\n\n题材类型：\n核心主题：真相\n世界观设定：\n</overview>" in prompt

    def test_narration_prompts_keep_every_empty_asset_block(self):
        empty_assets = {"characters": {}, "scenes": {}, "props": {}}
        overview = {"synopsis": "S", "genre": "G", "theme": "T", "world_setting": "W"}
        prompts = [
            build_narration_prompt(
                project_overview=overview,
                style="古风",
                style_description="",
                script_plan_segments=[],
                episode=1,
                **empty_assets,
            ),
            build_narration_split_prompt(
                novel_text="原文",
                project_overview=overview,
                default_duration=None,
                supported_durations=[4],
                episode=1,
                **empty_assets,
            ),
        ]
        for prompt in prompts:
            for tag in ("characters", "scenes", "props"):
                assert f"<{tag}>\n（暂无）\n</{tag}>" in prompt

    def test_normalize_omits_blank_or_non_text_outline_fields(self):
        prompt = self._normalize_prompt(
            "novel",
            episode_outline={"title": 42, "story_beats": ["  ", "踏进祖宅"], "hook": "  ", "next_episode_teaser": None},
        )
        assert (
            "<episode_outline>\n本集大纲（分集规划设计，剧本内容应覆盖全部故事节点）：\n故事节点：\n- 踏进祖宅\n</episode_outline>"
            in prompt
        )
        assert "末场（最后一个或几个分镜）" not in prompt
        blank = {"title": " ", "story_beats": [""], "hook": " ", "next_episode_teaser": " "}
        assert self._normalize_prompt("novel", episode_outline=blank) == self._normalize_prompt("novel")

    def test_normalize_renders_both_outlines_with_their_beats(self):
        prompt = self._normalize_prompt(
            "novel",
            episode_outline={"title": "归家", "story_beats": ["踏进祖宅"], "hook": "信纸落下"},
            next_episode_outline={"title": "族谱", "story_beats": ["族谱缺页"]},
        )
        assert (
            "<episode_outline>\n本集大纲（分集规划设计，剧本内容应覆盖全部故事节点）：\n本集标题：归家\n"
            "故事节点：\n- 踏进祖宅\n集尾钩子：信纸落下\n</episode_outline>"
        ) in prompt
        assert "末场（最后一个或几个分镜）的画面与对白须实际呈现集尾钩子" in prompt
        assert (
            "<next_episode_outline>\n下集大纲（仅用于设计本集结尾的衔接，不要把下集情节提前写进本集）：\n"
            "下集标题：族谱\n故事节点：\n- 族谱缺页\n</next_episode_outline>"
        ) in prompt

    def test_normalize_omits_hook_landing_without_hook_or_teaser(self):
        prompt = self._normalize_prompt("novel", episode_outline={"title": "归家", "story_beats": ["踏进祖宅"]})
        assert "<episode_outline>" in prompt
        assert "末场（最后一个或几个分镜）" not in prompt

    def test_normalize_appends_instructions_after_single_blank_line(self):
        for source_kind in ("novel", "screenplay"):
            prompt = self._normalize_prompt(source_kind, instructions="多用近景。\n少用旁白。")
            assert prompt.endswith("留空。\n\n# 附加指令\n多用近景。\n少用旁白。")
            plain = self._normalize_prompt(source_kind)
            assert "# 附加指令" not in plain
            assert plain == self._normalize_prompt(source_kind, instructions="")

    def test_normalize_injects_pacing(self):
        assert "开篇~4秒承担钩子职能" in self._squash(self._normalize_prompt("novel"))


class TestOverviewPrompt:
    """Under source_kind=screenplay the overview prompt switches to "extract first": the creative plan preface written by the author is used first,
    and only if missing does it fall back to summarizing from the body. Only presence/absence of semantic keywords and branch routing are asserted; exact wording is not pinned and LLM extraction quality is not tested.
    """

    def test_novel_default_keeps_source_text(self):
        prompt = build_overview_prompt("正文内容", source_kind="novel")
        assert "正文内容" in prompt

    def test_screenplay_keeps_source_text(self):
        prompt = build_overview_prompt("剧本正文", source_kind="screenplay")
        assert "剧本正文" in prompt

    def test_prompt_has_task_language_and_source_in_order(self):
        prompt = build_overview_prompt("正文内容", source_kind="novel", target_language="English")
        assert prompt == (
            "请分析以下小说内容，提取关键信息：\n\n"
            "**输出语言**：所有字符串值必须使用 English；JSON 键名 / 枚举值保持英文。\n\n"
            "正文内容"
        )

    def test_screenplay_prefers_author_creative_plan(self):
        prompt = build_overview_prompt("剧本正文", source_kind="screenplay")
        assert prompt.startswith("请分析以下成品剧本，提炼项目概述")
        assert "优先照用作者已写下的设定" in prompt
        assert "请分析以下小说内容" not in prompt

    def test_screenplay_differs_from_novel(self):
        content = "同一段源文本"
        assert build_overview_prompt(content, source_kind="screenplay") != build_overview_prompt(
            content, source_kind="novel"
        )

    def test_unknown_source_kind_falls_back_to_novel(self):
        content = "源文本"
        assert build_overview_prompt(content, source_kind="bogus") == build_overview_prompt(
            content, source_kind="novel"
        )

    def test_default_source_kind_is_novel(self):
        content = "源文本"
        assert build_overview_prompt(content) == build_overview_prompt(content, source_kind="novel")


class TestDramaDurationSpeechLowerBound:
    """The one-way lower bound soft guidance "dialogue voiceover duration" in the drama script_plan duration guidance (at generation time, pure prompt soft constraint).

    The speech rate is injected from the single source of truth lib.speech.speech_rate by the project's source_language; the drama prompt hard-codes no speech rate number.
    One-way: visuals / pauses can stretch the duration, dialogue never shortens it; empty utterances have no lower bound, behaving as today.
    The narration / ad / prompt_authoring visual layers are unaffected. Only semantic keywords and injected values are asserted; exact wording is not pinned.
    """

    _SPEECH_MARKER = "口播语速约"

    def _normalize(self, **overrides) -> str:
        kwargs = {
            "novel_text": "【第1集】角色甲：「你好」",
            "project_overview": {"synopsis": "S", "genre": "G", "theme": "T", "world_setting": "W"},
            "style": "动漫",
            "characters": {"角色甲": {}},
            "scenes": {},
            "props": {},
            "default_duration": 8,
            "supported_durations": [4, 6, 8],
            "episode": 1,
        }
        kwargs.update(overrides)
        return build_normalize_prompt(**kwargs)

    def test_speech_rate_injected_from_single_source(self):
        # The speech rate number comes from the single source of truth lib.speech.speech_rate, taken by source_language; zh counts characters, en / vi count words
        for lang in ("zh", "en", "vi"):
            rate = speech_rate_units_per_second(lang)
            assert f"{rate:g}" in self._normalize(source_language=lang)
        assert "字/秒" in self._normalize(source_language="zh")
        assert "词/秒" in self._normalize(source_language="en")
        assert "词/秒" in self._normalize(source_language="vi")

    def test_no_hardcoded_speech_rate_number(self):
        # The speech rate changes with the language → proves it is injected rather than hard-coded; if zh (characters/s) and en (words/s) rates differ, the two numbers differ
        zh_rate = speech_rate_units_per_second("zh")
        en_rate = speech_rate_units_per_second("en")
        assert zh_rate != en_rate
        assert f"{zh_rate:g} 字/秒" in self._normalize(source_language="zh")
        assert f"{en_rate:g} 词/秒" in self._normalize(source_language="en")

    def test_missing_source_language_falls_back_to_default_rate(self):
        # source_language missing → fall back to the default speech rate (same measure as the speech_rate single source of truth), backward compatible
        default_rate = speech_rate_units_per_second(None)
        assert f"{default_rate:g}" in self._normalize()

    def test_non_string_source_language_falls_back_to_default_rate(self):
        # source_language is non-string dirty data (project.json types are not strictly validated) → fall back to the default speech rate without crashing,
        # guarded with the same measure as the save-time upper bound warning; falling back to None uses the zh character-count measure
        default_rate = speech_rate_units_per_second(None)
        for dirty in (5, ["zh"]):
            assert f"{default_rate:g} 字/秒" in self._normalize(source_language=dirty)

    def test_project_override_wins_over_language_default(self):
        # When a project-level speech rate override is in effect, the prompt gets the override value instead of the language default; the unit word still follows the language
        assert "7.5 字/秒" in self._normalize(source_language="zh", speech_rate_override=7.5)
        assert "7.5 词/秒" in self._normalize(source_language="en", speech_rate_override=7.5)

    def test_narration_and_prompt_authoring_drama_have_no_speech_lower_bound(self):
        # The generation-time duration lower bound is only in the drama script_plan (normalize); the narration prompt_authoring and drama prompt_authoring visual layers do not have it
        narration = build_narration_prompt(
            project_overview={"synopsis": "S", "genre": "G", "theme": "T", "world_setting": "W"},
            style="古风",
            style_description="cinematic",
            characters={"角色甲": {}},
            scenes={},
            props={},
            script_plan_segments=[
                {"segment_id": "E1S01", "novel_text": "原文", "duration_seconds": 4, "segment_break": False}
            ],
            episode=1,
        )
        assert self._SPEECH_MARKER not in narration
        drama_prompt_authoring = build_drama_prompt(
            project_overview={"synopsis": "S", "genre": "G", "theme": "T", "world_setting": "W"},
            style="动漫",
            style_description="cinematic",
            scenes_content="### E1S01（时长 4 秒）",
            episode=1,
        )
        assert self._SPEECH_MARKER not in drama_prompt_authoring

    def test_ad_prompt_unaffected(self):
        ad = build_ad_prompt(
            project_overview={"synopsis": "S", "genre": "G", "theme": "T", "world_setting": "W"},
            style="动漫",
            style_description="cinematic",
            characters={"角色甲": {}},
            scenes={},
            props={},
            products={},
            brief="卖点",
            target_duration=30,
            generation_mode="image",
            supported_durations=[4, 6, 8],
        )
        assert self._SPEECH_MARKER not in ad


class TestPromptAuthoringPromptGuards:
    """prompt_authoring (visual layer) prompt skeleton guards: pacing suggestions always injected, schema enums not listed again,
    no hard character limit, episode constraints present, and the scene_id alignment requirement imposes no fixed format.
    """

    @staticmethod
    def _squash(text: str) -> str:
        """Remove all whitespace characters, for comparison across indentation."""
        return "".join(text.split())

    def _narration_prompt(self, **overrides) -> str:
        return build_narration_prompt(
            project_overview={"synopsis": "S", "genre": "G", "theme": "T", "world_setting": "W"},
            style="动漫",
            style_description="日漫半厚涂",
            characters={"主角": {"description": "X"}},
            scenes={"庙宇": {"description": "Y"}},
            props={"玉佩": {"description": "Z"}},
            script_plan_segments=[
                {"segment_id": "E2S01", "novel_text": "原文", "duration_seconds": 4, "segment_break": False}
            ],
            episode=2,
            **overrides,
        )

    def _drama_prompt(self) -> str:
        return build_drama_prompt(
            project_overview={"synopsis": "S", "genre": "G", "theme": "T", "world_setting": "W"},
            style="动漫",
            style_description="日漫半厚涂",
            scenes_content="### E2S01（时长 4 秒）\n视觉改编：xxx",
            episode=2,
        )

    def test_drama_prompt_injects_pacing(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ARCREEL_PROFILE_DIR", str(tmp_path / "missing-profile"))
        assert "开篇~4秒承担钩子职能" in self._squash(self._drama_prompt())

    @pytest.mark.parametrize("instructions", [None, "", "末镜保留雨声。"])
    def test_narration_instructions_are_an_optional_section(self, instructions):
        text = self._narration_prompt(instructions=instructions)
        if instructions:
            assert text.endswith("\n\n# 附加指令\n末镜保留雨声。")
            assert text.count("# 附加指令") == 1
        else:
            assert "# 附加指令" not in text
        assert "任务已排队、已计费" not in text
        assert "**video_prompt.action**" in text
        assert "None" not in text

    def test_narration_prompt_injects_pacing(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ARCREEL_PROFILE_DIR", str(tmp_path / "missing-profile"))
        assert "首段画面（朗读前~4秒）服务于钩子" in self._squash(self._narration_prompt())

    def test_drama_no_enum_dump_in_prompt(self):
        """Enums already declared in the schema are no longer listed again in the prompt (saves tokens + prevents drift)."""
        text = self._drama_prompt()
        assert "Tracking Shot" not in text
        assert "Pan Left, Pan Right" not in text

    def test_drama_no_hard_char_limit(self):
        """The LLM cannot count characters precisely, so the prompt sets no hard character limit."""
        text = self._drama_prompt()
        assert "200 字以内" not in text
        assert "150 字以内" not in text

    def test_drama_injects_episode_constraints(self):
        """The drama prompt must tell the LLM the current episode explicitly, to avoid IDs leaking across episodes."""
        text = self._drama_prompt()
        assert "E2S" in text

    def test_drama_prompt_authoring_scene_id_preserves_edit_suffix_no_fixed_format(self):
        """The prompt_authoring visual layer must keep script_plan's original scene_id verbatim (including split/edit suffixes such as E2S02_1);
        it must not impose the fixed E{episode}S{two-digit index} format; if the model dropped the suffix, merge's exact-string alignment would fail the whole episode.
        """
        text = self._drama_prompt()
        assert "逐字等于" in text
        assert "后缀" in text
        assert "两位序号" not in text

    def test_narration_injects_episode_constraints(self):
        """The narration prompt must state the episode; script_plan has already assigned the E{N}S prefix, and the prompt renders that segment_id and requires verbatim alignment."""
        text = self._narration_prompt()
        assert "E2S" in text

    def test_narration_injects_asset_appearance(self):
        """The prompt_authoring asset block carries appearance descriptions and declares the sourcing rule: visual fields take details from the registered description rather than inventing them."""
        text = self._narration_prompt()
        assert "- 主角：X" in text
        assert "- 庙宇：Y" in text
        assert "- 玉佩：Z" in text

    def test_drama_injects_asset_appearance_when_provided(self):
        """When drama prompt_authoring is given asset buckets it renders the appearance dictionary; assets without a description degrade to bare names."""
        text = build_drama_prompt(
            project_overview={"synopsis": "S", "genre": "G", "theme": "T", "world_setting": "W"},
            style="动漫",
            style_description="日漫半厚涂",
            scenes_content="### E2S01（时长 4 秒）\n视觉改编：xxx",
            episode=2,
            characters={"主角": {"description": "X"}},
            scenes={"庙宇": {"description": "Y"}},
            props={"玉佩": {}},
        )
        assert "- 主角：X" in text
        assert "- 庙宇：Y" in text
        assert "- 玉佩" in text

    @pytest.mark.parametrize("builder", ["drama", "narration", "ad"])
    def test_prompt_authoring_warns_off_task_type_trigger_words(self, builder: str):
        """All three prompt_authoring paths must pass the task type trigger word avoidance on to the copy model that actually writes video_prompt.

        The same-named constraint in the orchestration layer's CLAUDE.*.md does not reach this call, so what is pinned here is the prompt body itself.
        """
        if builder == "drama":
            text = self._drama_prompt()
        elif builder == "narration":
            text = self._narration_prompt()
        else:
            text = build_ad_prompt(
                project_overview={"synopsis": "S", "genre": "G", "theme": "T", "world_setting": "W"},
                style="动漫",
                style_description="cinematic",
                characters={"角色甲": {}},
                scenes={},
                props={},
                products={},
                brief="卖点",
                target_duration=30,
                generation_mode="image",
                supported_durations=[4, 6, 8],
            )
        assert "任务类型触发词" in text
        assert "改成" in text
        assert "延长" in text

    def test_drama_omits_asset_block_without_assets(self):
        """Backward compatible call: with no asset parameters, drama prompt_authoring renders no asset block and no sourcing note."""
        text = self._drama_prompt()
        assert "<characters>" not in text
        assert "资产外观以上述描述为准" not in text


class TestBuildNarrationSplitPrompt:
    """script_plan storytelling shot split prompt (source → structured shot table)."""

    def _prompt(self, **overrides):
        kwargs = {
            "novel_text": "张三走向村口，久久凝望。",
            "project_overview": {"synopsis": "S", "genre": "G", "theme": "T", "world_setting": "W"},
            "characters": {"张三": {"description": "主角"}},
            "scenes": {"村口": {"description": "黄昏村口"}},
            "props": {},
            "default_duration": 4,
            "supported_durations": [4, 6, 8],
            "episode": 1,
        }
        kwargs.update(overrides)
        return build_narration_split_prompt(**kwargs)

    def test_injects_episode_assets_and_durations(self):
        text = self._prompt()
        assert "第 1 集" in text
        assert "张三" in text
        assert "村口" in text
        assert "4, 6, 8" in text
        assert "默认取 4 秒" in text

    def test_mirrors_narration_pacing_rules(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ARCREEL_PROFILE_DIR", str(tmp_path / "missing-profile"))
        text = self._prompt()
        assert "旁白/解说节奏建议：" in text

    def test_drifted_default_treated_as_null_not_raised(self):
        """When default drifts outside supported_durations it is treated as null, not fail-loud (soft preference measure)."""
        assert self._prompt(default_duration=5)

    def test_empty_supported_durations_raises(self):
        import pytest

        with pytest.raises(ValueError, match=r"supported_durations 不能为空"):
            self._prompt(supported_durations=[])

    def test_novel_text_verbatim_instruction(self):
        text = self._prompt()
        assert "张三走向村口，久久凝望。" in text


_CHARACTERS_WITH_DERIVATIVE = {
    "姜月茴": {"description": "青衣少女", "derivatives": {"劲装": {"description": "换上黑色劲装"}}}
}


class TestDerivativeAssetCandidates:
    """The character candidate block lists `base look/derivative`, with the appearance being the base look description plus this change (ADR 0072)."""

    def test_narration_split_prompt_lists_the_derivative_candidate(self):
        prompt = build_narration_split_prompt(
            project_overview={"synopsis": "故事", "genre": "悬疑", "theme": "真相", "world_setting": "古代"},
            novel_text="她推开祠堂的门。",
            characters=_CHARACTERS_WITH_DERIVATIVE,
            scenes={"祠堂": {}},
            props={},
            supported_durations=[8],
            default_duration=None,
            episode=1,
        )

        assert "- 姜月茴/劲装" in prompt
        assert "character: 姜月茴, 姜月茴/劲装" in prompt

    def test_narration_prompt_asset_block_composes_the_derivative_appearance(self):
        prompt = build_narration_prompt(
            project_overview={"synopsis": "故事", "genre": "悬疑", "theme": "真相", "world_setting": "古代"},
            style="古风",
            style_description="cinematic",
            characters=_CHARACTERS_WITH_DERIVATIVE,
            scenes={},
            props={},
            script_plan_segments=[],
            aspect_ratio="9:16",
            episode=1,
        )

        assert "- 姜月茴/劲装：青衣少女\n  当前形态：换上黑色劲装" in prompt
