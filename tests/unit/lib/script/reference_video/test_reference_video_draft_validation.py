"""Mechanical validation of the reference-to-video flat draft structure (shared by script_plan /
prompt_authoring).
"""

import unicodedata

import pytest

from lib.script.draft_violation import violation_entries
from lib.script.reference_video.draft_validation import (
    DraftViolation,
    DraftViolations,
    assert_dialogue_preserved,
    dialogue_speakers,
    normative_lines,
    validate_dialogue_load,
    validate_source_text_anchor,
    validate_unit_text,
)

PROJECT = {
    "characters": {"李明": {}, "王五": {}},
    "scenes": {"酒馆": {}},
    "props": {"长剑": {}},
}

#: Project payload with a character that has derivatives: registration checks for ``@[character/derivative]``
#: (docs/adr/0072).
DERIVATIVE_PROJECT = {
    "characters": {"李明": {"derivatives": {"劲装": {}}}, "王五": {}},
    "scenes": {"酒馆": {}},
    "props": {"长剑": {}},
}

#: A character name with combining marks (Vietnamese): the two encodings look the same on screen but differ in
#: bytes; a coordinate-system case for asset name comparison.
_NAME_NFC = unicodedata.normalize("NFC", "Hiếu")
_NAME_NFD = unicodedata.normalize("NFD", "Hiếu")


class TestSourceTextAnchor:
    def test_verbatim_substring_accepted(self):
        assert (
            validate_source_text_anchor("unit E1U01", "李明推开酒馆的门", "夜色深沉。李明推开酒馆的门，环视四周。")
            is None
        )

    def test_whitespace_differences_tolerated(self):
        """Compare after collapsing whitespace: restoring newlines / indentation is unreliable, but deleted
        or changed characters must be caught.
        """
        assert (
            validate_source_text_anchor("unit E1U01", "李明推开\n  酒馆的门", "李明推开 酒馆的门，环视四周。") is None
        )

    def test_unicode_form_differences_tolerated(self):
        """Source stored as NFD and written back by the model as NFC (common in languages with combining
        marks) is not a rewrite: both sides are normalized to NFC first.
        """
        novel = unicodedata.normalize("NFD", "Anh ấy mở cửa quán rượu.")
        anchor = unicodedata.normalize("NFC", "Anh ấy mở cửa")
        assert validate_source_text_anchor("unit E1U01", anchor, novel) is None

    def test_rewritten_text_rejected(self):
        with pytest.raises(DraftViolation, match="not a verbatim excerpt of the novel"):
            validate_source_text_anchor("unit E1U01", "李明走进了酒馆", "李明推开酒馆的门。")

    def test_blank_anchor_rejected(self):
        with pytest.raises(DraftViolation, match="empty source_text"):
            validate_source_text_anchor("unit E1U01", "   ", "李明推开酒馆的门。")


class TestUnitText:
    @pytest.mark.parametrize(("limit", "blocked"), [(1, True), (2, False), (None, False)])
    def test_speaker_limit(self, limit, blocked):
        text = "门开了\n@[李明]{走。}\n@[王五]{好。}"
        if blocked:
            with pytest.raises(DraftViolation, match="has 2 speakers, above the model limit of 1 reference audio clips") as exc:
                validate_unit_text("unit E1U01", text, PROJECT, max_refs=None, max_speakers=limit)
            assert exc.value.code == "speakers_over_limit"
            assert exc.value.label == "unit E1U01"
        else:
            assert validate_unit_text("unit E1U01", text, PROJECT, max_refs=None, max_speakers=limit) == []

    def test_speaker_limit_counts_identity_once(self):
        text = "门开了\n@[李明]{走。}\n@[李明/劲装]{快走。}"
        assert validate_unit_text("unit E1U01", text, DERIVATIVE_PROJECT, max_refs=None, max_speakers=1) == []

    def test_mixed_speech_is_a_structured_planning_violation(self):
        with pytest.raises(DraftViolations) as exc_info:
            validate_unit_text(
                "unit E1U01",
                "镜头1：门被推开\n@[李明]：{快走。}\n{风吹过旷野。}",
                PROJECT,
                max_refs=None,
            )

        problem = exc_info.value.items[0]
        assert problem.code == "mixed_speech"
        assert problem.label == "unit E1U01"
        assert violation_entries([problem]) == [
            {
                "code": "mixed_speech",
                "label": "unit E1U01",
                "message": str(problem),
                "line": None,
                "locations": [
                    {"path": ["text"], "line": 1},
                    {"path": ["text"], "line": 2},
                ],
                "reason": "character_and_narrator_mixed",
                "action": "replan_unit",
                "params": {"label": "unit E1U01", "location": "text:2, text:3"},
            }
        ]
        assert "character_and_narrator_mixed" in str(problem)
        assert "replan_unit" in str(problem)

    def test_derives_references_in_first_mention_order(self):
        refs = validate_unit_text(
            "unit E1U01",
            "@[李明] 推开 @[酒馆] 的门\n@[李明] 放下 @[长剑]",
            PROJECT,
            max_refs=None,
        )
        assert [(r.type, r.name) for r in refs] == [
            ("character", "李明"),
            ("scene", "酒馆"),
            ("prop", "长剑"),
        ]

    def test_dialogue_speaker_not_a_reference_image(self):
        """The speaker slot of a dialogue mark only drives the voice declaration and does not become a
        reference image (a character speaking off-screen should not be drawn in).
        """
        refs = validate_unit_text("unit E1U01", "镜头1：门在风里晃动\n@[李明]：{我来了。}", PROJECT, max_refs=None)
        assert refs == []

    def test_blank_text_rejected(self):
        with pytest.raises(DraftViolation, match="has empty text"):
            validate_unit_text("unit E1U01", "   \n  ", PROJECT, max_refs=None)

    def test_unclosed_brace_rejected(self):
        with pytest.raises(DraftViolation, match="unclosed curly brace") as exc_info:
            validate_unit_text("unit E1U01", "镜头1：@[李明] 说 {我来了", PROJECT, max_refs=None)
        assert exc_info.value.line == 0

    def test_fullwidth_braces_rejected_carries_line(self):
        with pytest.raises(DraftViolation, match="full-width curly braces") as exc_info:
            validate_unit_text("unit E1U01", "镜头1：门开了\n@[李明]：｛我来了。｝", PROJECT, max_refs=None)
        assert exc_info.value.line == 1

    def test_brace_in_description_rejected(self):
        """Braces not recognized as an utterance mark are still a violation: an empty line would derive an
        utterance with no content.
        """
        with pytest.raises(DraftViolation, match="curly braces in visual description"):
            validate_unit_text("unit E1U01", "镜头1：@[李明] 推门，音量 {}", PROJECT, max_refs=None)

    def test_inline_speech_marks_are_accepted(self):
        """Dialogue and voiceover written after a picture description on the same line are accepted as
        usual; the speaker slot does not become a reference image.
        """
        refs = validate_unit_text(
            "unit E1U01", "镜头1：@[李明] 推开 @[酒馆] 木门。@[李明]{我来了}", PROJECT, max_refs=None
        )
        assert [r.name for r in refs] == ["李明", "酒馆"]

    def test_unregistered_mention_rejected(self):
        with pytest.raises(DraftViolation, match="unregistered asset names"):
            validate_unit_text("unit E1U01", "镜头1：@[路人甲] 走过", PROJECT, max_refs=None)

    def test_unregistered_speaker_rejected(self):
        with pytest.raises(DraftViolation, match="speakers not registered"):
            validate_unit_text("unit E1U01", "镜头1：门开了\n@[无名氏]：{我来了。}", PROJECT, max_refs=None)

    def test_registered_derivative_accepted_in_a_mention_and_in_the_speaker_slot(self):
        """``@[character/derivative]`` and ``@[character/derivative]{line}``: a registered derivative is
        accepted in both places.
        """
        refs = validate_unit_text(
            "unit E1U01", "镜头1：@[李明/劲装] 推门。@[李明/劲装]{我来了}", DERIVATIVE_PROJECT, max_refs=None
        )

        assert [(r.type, r.name) for r in refs] == [("character", "李明/劲装")]

    def test_unregistered_derivative_in_a_mention_rejected(self):
        with pytest.raises(DraftViolation, match="unregistered asset names"):
            validate_unit_text("unit E1U01", "镜头1：@[李明/夜行衣] 推门", DERIVATIVE_PROJECT, max_refs=None)

    def test_unregistered_derivative_in_the_speaker_slot_rejected(self):
        """The speaker slot is not derived into reference images, so an unregistered fact must be caught
        separately here.
        """
        with pytest.raises(DraftViolation, match="variant the character does not have") as excinfo:
            validate_unit_text("unit E1U01", "镜头1：门开了\n@[李明/夜行衣]{我来了}", DERIVATIVE_PROJECT, max_refs=None)

        assert excinfo.value.code == "unregistered_speaker_derivative"

    def test_derivative_speaker_is_the_base_character(self):
        """A derivative speaking is still bound to the base character's voice, so the speaker slot is not
        judged an unregistered character because a derivative was written.
        """
        assert dialogue_speakers("@[李明/劲装]{我来了}") == ["李明"]

    @pytest.mark.parametrize("registered", [_NAME_NFC, _NAME_NFD], ids=["登记NFC", "登记NFD"])
    @pytest.mark.parametrize("written", [_NAME_NFC, _NAME_NFD], ids=["出场NFC", "出场NFD"])
    def test_combining_char_name_passes_in_every_encoding_pairing(self, registered: str, written: str):
        """The four NFC/NFD pairings of a combining-character name are judged the same: visually the same
        text, so no pairing should be judged unregistered.

        A description mention and a dialogue-mark speaker appear together; the two go through different
        comparison points (reference derivation / speaker registration), and missing normalization at
        either would surface here with a different violation code.
        """
        project = {"characters": {registered: {}}, "scenes": {}, "props": {}}
        text = f"镜头1：@[{written}] 推门而入\n@[{written}]：{{Tôi đến rồi.}}"

        refs = validate_unit_text("unit E1U01", text, project, max_refs=None)

        # Derived references are always in normalized form: downstream uses them to look up the asset table
        # and replace them with subject marks in the body, so they must match the form here
        assert [(r.type, r.name) for r in refs] == [("character", _NAME_NFC)]

    def test_unregistered_mention_still_rejected_after_normalization(self):
        """Normalization only removes encoding-form differences and does not relax the registration check:
        names that really are unregistered are still refused.
        """
        project = {"characters": {_NAME_NFC: {}}, "scenes": {}, "props": {}}
        with pytest.raises(DraftViolation, match="unregistered asset names"):
            validate_unit_text("unit E1U01", f"镜头1：@[{_NAME_NFD}Ⅱ] 推门而入", project, max_refs=None)

    def test_over_max_refs_rejected(self):
        with pytest.raises(DraftViolation, match="above the model limit"):
            validate_unit_text("unit E1U01", "镜头1：@[李明] 与 @[王五] 在 @[酒馆]", PROJECT, max_refs=2)

    def test_fullwidth_braces_rejected(self):
        """Fullwidth braces are not recognized by the utterance-mark syntax; letting them through would
        silently degrade the line into description while the speaker is derived into a reference image.
        """
        with pytest.raises(DraftViolation, match="full-width curly braces"):
            validate_unit_text("unit E1U01", "镜头1：门开了\n@[李明]：｛我来了。｝", PROJECT, max_refs=None)

    def test_dialogue_without_braces_rejected(self):
        """A dialogue line missing braces is treated as picture description: the whole line disappears and
        the speaker is derived into a reference image instead.
        """
        with pytest.raises(DraftViolation, match="invalid dialogue syntax"):
            validate_unit_text("unit E1U01", "镜头1：门开了\n@[李明]：我来了。", PROJECT, max_refs=None)

    def test_dialogue_followed_by_description_is_accepted(self):
        """A line-initial dialogue followed by description is no longer a violation: the mark can be written
        anywhere in the line, and the rest is picture description.
        """
        refs = validate_unit_text("unit E1U01", "镜头1：门开了\n@[李明]：{我来了}，然后转身", PROJECT, max_refs=None)
        assert [r.name for r in refs] == []

    def test_non_character_mention_with_colon_is_a_description(self):
        """Using a scene / prop as a subheading is a valid way to write a picture description, and must not"""
        refs = validate_unit_text("unit E1U01", "镜头1：@[酒馆]：木门被风吹开，灯笼摇晃", PROJECT, max_refs=None)
        assert [(r.type, r.name) for r in refs] == [("scene", "酒馆")]

    def test_fullwidth_mention_delimiters_rejected(self):
        """全角 `＠` / `［］` 不被 mention 语法识别：参考图会从视频请求里静默消失。"""
        with pytest.raises(DraftViolation, match="malformed asset reference"):
            validate_unit_text("unit E1U01", "镜头1：@［李明］ 推开门", PROJECT, max_refs=None)

    def test_malformed_mention_rejected(self):
        """A broken `@[` does not enter references, yet goes into the provider request as-is (rendering only
        replaces mentions it recognizes).
        """
        with pytest.raises(DraftViolation, match="malformed asset reference"):
            validate_unit_text("unit E1U01", "镜头1：@[李明 推开门", PROJECT, max_refs=None)

    def test_empty_mention_rejected(self):
        with pytest.raises(DraftViolation, match="malformed asset reference"):
            validate_unit_text("unit E1U01", "镜头1：@[] 推开门", PROJECT, max_refs=None)

    def test_dialogue_only_text_rejected(self):
        """A body with only dialogue has no picture to generate: the picture is what the unit must produce,
        it cannot be sound only.
        """
        with pytest.raises(DraftViolation, match="no visual description"):
            validate_unit_text("unit E1U01", "@[李明]：{我来了。}\n{风吹过。}", PROJECT, max_refs=None)

    def test_dialogue_written_on_shot_header_line_is_normative(self):
        """写在 ``镜头N：`` 同一行的台词在切分后就是规范行，判定须在剥 header 之后。"""
        refs = validate_unit_text("unit E1U01", "镜头1：@[李明]：{我来了。}\n门在风里晃动", PROJECT, max_refs=None)
        assert refs == []


class TestDialogueLoad:
    def test_within_budget_accepted(self):
        assert validate_dialogue_load("unit E1U01", "镜头1：门开了\n@[李明]：{我来了。}", 4, "zh") is None

    def test_overload_rejected(self):
        long_line = "这是一段非常长的台词" * 6
        with pytest.raises(DraftViolation, match="longer than the unit"):
            validate_dialogue_load("unit E1U01", f"镜头1：门开了\n@[李明]：{{{long_line}}}", 4, "zh")

    def test_tolerance_admits_slight_overrun(self):
        """Allowed within the tolerance factor: speech rate is a statistical estimate, and normal output
        that "just fills it" should not be judged a violation.
        """
        # 21 characters ÷ 5 characters/second = 4.2 seconds, within the tolerance limit of 4 seconds × 1.2 =
        # 4.8 seconds
        line = "一二三四五六七八九十一二三四五六七八九十。"
        assert validate_dialogue_load("unit E1U01", f"@[李明]：{{{line}}}", 4, "zh") is None

    def test_voiceover_counts_toward_budget(self):
        long_line = "画外音很长很长的一段" * 6
        with pytest.raises(DraftViolation, match="longer than the unit"):
            validate_dialogue_load("unit E1U01", f"镜头1：空镜\n{{{long_line}}}", 4, "zh")

    def test_project_override_changes_budget(self):
        """A project-level speech rate override takes effect: the same line is judged overloaded under a
        slow override and allowed under a fast one.
        """
        text = "镜头1：门开了\n@[李明]：{一二三四五六七八九十一二三四五六七八九十。}"
        with pytest.raises(DraftViolation, match="longer than the unit"):
            validate_dialogue_load("unit E1U01", text, 4, "zh", 2.0)
        validate_dialogue_load("unit E1U01", text, 4, "zh", 10.0)

    def test_non_string_language_falls_back_to_default_rate(self):
        """source_language in project.json may be dirty data: estimation uses the default rate without
        raising AttributeError.
        """
        assert validate_dialogue_load("unit E1U01", "@[李明]：{我来了。}", 4, 123) is None

    def test_normalizes_unicode_before_estimating(self):
        """NFD dialogue is normalized before estimating: word counting splits combining marks into several
        units, and without normalization a unit that can be spoken in time would be judged overloaded.
        """
        line = "Anh ấy mở cửa quán rượu ngay lập tức"
        text = f"镜头1：@[李明] 推门\n@[李明]：{{{unicodedata.normalize('NFD', line)}}}"
        assert validate_dialogue_load("unit E1U01", text, 4, "vi") is None


class TestNormativeLines:
    def test_extracts_dialogue_and_voiceover_in_order(self):
        text = "镜头1：门开了\n@[李明]：{我来了。}\n{夜色深沉。}"
        assert normative_lines(text) == [
            ("dialogue", "李明", "我来了。"),
            ("voiceover", "", "夜色深沉。"),
        ]

    def test_dialogue_speakers_deduped_in_first_seen_order(self):
        text = "@[王五]：{在。}\n@[李明]：{我来了。}\n@[王五]：{知道了。}"
        assert dialogue_speakers(text) == ["王五", "李明"]


class TestDialoguePreserved:
    SCRIPT_PLAN = "镜头1：@[李明] 推门\n@[李明]：{我来了。}"

    def test_description_expansion_accepted(self):
        assert_dialogue_preserved(
            "unit E1U01",
            self.SCRIPT_PLAN,
            "镜头1：中景，平视。@[李明] 推开 @[酒馆] 的门，跨过门槛\n@[李明]：{我来了。}",
        )

    def test_unicode_form_difference_not_a_rewrite(self):
        """script_plan storing NFD and prompt_authoring writing back NFC is a pure encoding difference and
        should not turn an already-paid expansion into a rewording.
        """
        line = "Anh ấy mở cửa"
        script_plan = f"镜头1：@[李明] 推门\n@[李明]：{{{unicodedata.normalize('NFD', line)}}}"
        prompt_authoring = f"镜头1：中景。@[李明] 推开木门\n@[李明]：{{{unicodedata.normalize('NFC', line)}}}"
        assert_dialogue_preserved("unit E1U01", script_plan, prompt_authoring)

    def test_rewritten_dialogue_rejected(self):
        with pytest.raises(DraftViolation, match="dialogue line 1 was rewritten"):
            assert_dialogue_preserved("unit E1U01", self.SCRIPT_PLAN, "镜头1：@[李明] 推门\n@[李明]：{我到了。}")

    def test_speaker_change_rejected(self):
        with pytest.raises(DraftViolation, match="dialogue line 1 was rewritten"):
            assert_dialogue_preserved("unit E1U01", self.SCRIPT_PLAN, "镜头1：@[李明] 推门\n@[王五]：{我来了。}")

    def test_added_dialogue_rejected(self):
        with pytest.raises(DraftViolation, match="dialogue line count changed"):
            assert_dialogue_preserved(
                "unit E1U01", self.SCRIPT_PLAN, "镜头1：@[李明] 推门\n@[李明]：{我来了。}\n{夜色深沉。}"
            )

    def test_dropped_dialogue_rejected(self):
        with pytest.raises(DraftViolation, match="dialogue line count changed"):
            assert_dialogue_preserved("unit E1U01", self.SCRIPT_PLAN, "镜头1：@[李明] 推门")


class TestNeutralLayerReexport:
    """The violation entry types are defined in the route-neutral ``lib.script.draft_violation``; this
    module only re-exports them.

    If they forked into two type definitions, ``except DraftViolation`` would silently miss half of them
    depending on the import path; the validators and draft envelopes of all three routes rely on the same
    except. The import-linter contract "the route-neutral layer does not depend on the reference-to-video
    subpackage" governs direction; this case governs identity.
    """

    def test_symbols_are_the_neutral_layer_objects(self):
        from lib.script import draft_violation
        from lib.script.reference_video import draft_validation

        assert draft_validation.DraftViolation is draft_violation.DraftViolation
        assert draft_validation.DraftViolations is draft_violation.DraftViolations
        assert draft_validation.collect_violations is draft_violation.collect_violations
        assert draft_validation.render_violation_report is draft_violation.render_violation_report
        assert draft_validation.violation_items is draft_violation.violation_items
