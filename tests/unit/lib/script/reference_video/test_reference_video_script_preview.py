"""Utterance mark derivation from video unit bodies and degradation visibility warnings."""

import unicodedata

import pytest

from lib.i18n import MESSAGES, _
from lib.script.reference_video.script_preview import (
    WARN_BRACES_NOT_SPEECH,
    WARN_REFERENCE_AUDIO_OVERFLOW,
    WARN_SILENT_EPISODE,
    WARN_SILENT_MODEL,
    WARN_SPEAKER_AUDIO_NEEDS_IMAGE,
    WARN_SPEAKER_AUDIO_UNAVAILABLE,
    WARN_SPEAKER_WITHOUT_AUDIO,
    WARN_UNCLOSED_BRACE,
    WARN_UNIT_WITHOUT_SCENE,
    WARN_UNREGISTERED_MENTION,
    WARN_UNREGISTERED_SPEAKER,
    build_script_preview,
    derive_utterances,
    derive_voice_bindings,
)
from lib.script.reference_video.text_parser import (
    derive_references_from_text,
    extract_mentions,
    line_speech_marks,
)
from lib.script.reference_video.voice_settings import VoiceRenderSettings

PROJECT = {
    "characters": {
        "张三": {"description": "x", "reference_audio": "assets/audio/zhangsan.wav"},
        "李四": {"description": "x"},
        "旁白者": {"description": "x", "reference_audio": "assets/audio/pangbai.wav"},
    },
    "scenes": {"酒馆": {"description": "x"}},
    "props": {},
}

#: A project with no scene assets registered at all: when the body has no scene to reference, "this unit
#: references no scene" is not sent,
#: so grammar / voice cases unrelated to scenes keep a single concern.
PROJECT_WITHOUT_SCENES = {**PROJECT, "scenes": {}}

#: A character name with combining marks (Vietnamese): the two encodings look the same on screen but differ in
#: bytes; a coordinate-system case for asset name comparison.
_NAME_NFC = unicodedata.normalize("NFC", "Hiếu")
_NAME_NFD = unicodedata.normalize("NFD", "Hiếu")

#: Voice settings for cases unrelated to voice: ``soft`` with sound and no reference audio. The preview
#: entry's ``settings`` is required,
#: so these cases still pass one, taking the field defaults.
_SOFT = VoiceRenderSettings()


def keys(preview) -> list[str]:
    return [w["key"] for w in preview.warnings]


def marks(line: str) -> list[tuple[str, str]]:
    return [(mark.speaker, mark.text) for mark in line_speech_marks(line)]


@pytest.mark.parametrize(
    "line",
    [
        "@[张三]：{我来了}",
        "@[张三]:{我来了}",
        "  @[张三] ： {我来了}  ",
        "@张三：{我来了}",
        "@[张三]{我来了}",
        "中景，@[张三] 笑着，@[张三]{我来了} 说完转身",
    ],
)
def test_dialogue_mark_accepts_wrapped_bare_both_colons_and_inline(line: str):
    assert marks(line) == [("张三", "我来了")]


@pytest.mark.parametrize(
    "line",
    [
        "@[张三]：我来了",
        "@[张三]：{我来了",
        "@[ ]：{我来了}",
        "@[张三]：{}",
        "@[张三]：{   }",
    ],
)
def test_line_without_valid_mark_derives_nothing(line: str):
    assert marks(line) == []


def test_speaker_must_be_adjacent_to_the_braces():
    """A mention separated by description text is not the speaker: no "guess the speaker from the nearest
    mention in the line".
    """
    assert marks("他说 @[张三] 转身，屋里传出 {我来了}") == [("", "我来了")]


def test_blank_speaker_degrades_to_warning_instead_of_raising():
    """A blank speaker slot must not build an invalid Utterance: the read-only derivation must emit a
    warning, not raise a validation error.
    """
    preview = build_script_preview("中景。\n@[ ]：{我来了}", PROJECT_WITHOUT_SCENES, _SOFT)
    assert preview.utterances == []
    # Not a mark -> unrecognized-braces warning; the blank name is also named as an unregistered mention.
    assert keys(preview) == [WARN_UNREGISTERED_MENTION, WARN_BRACES_NOT_SPEECH]


def test_voiceover_mark_is_bare_braces_anywhere():
    assert marks("  {那年冬天格外冷}  ") == [("", "那年冬天格外冷")]
    assert marks("旁白：{那年冬天}") == [("", "那年冬天")]
    assert marks("镜头切到窗外。{那年冬天}") == [("", "那年冬天")]


@pytest.mark.parametrize("line", ["{}", "{   }"])
def test_blank_braces_are_not_utterances(line: str):
    """Empty dialogue is not derived: both ``Utterance`` and DataValidator require non-empty text."""
    assert marks(line) == []


def test_blank_braces_degrade_to_warning():
    preview = build_script_preview("中景。\n@[张三]：{}\n{   }", PROJECT_WITHOUT_SCENES, _SOFT)
    assert preview.utterances == []
    assert keys(preview) == [WARN_BRACES_NOT_SPEECH, WARN_BRACES_NOT_SPEECH]


def test_normative_lines_derive_dialogue_and_voiceover():
    text = "@[张三] 推门进来。\n@[张三]：{我来了}\n{那年冬天格外冷}\n@[李四] 抬眼。\n@[李四]：{你迟到了}"
    preview = build_script_preview(text, PROJECT, _SOFT)
    assert [(u.kind, u.speaker, u.text) for u in preview.utterances] == [
        ("dialogue", "张三", "我来了"),
        ("voiceover", None, "那年冬天格外冷"),
        ("dialogue", "李四", "你迟到了"),
    ]


def test_inline_dialogue_is_derived_alongside_the_description():
    """Dialogue following a picture description on the same line is derived as usual; the speaker only binds
    a voice, and assets in the description still become reference images.
    """
    text = "@[酒馆] 内景，@[张三] 推门。@[张三]{我来了}"
    preview = build_script_preview(text, PROJECT, _SOFT)
    assert [(u.kind, u.speaker, u.text) for u in preview.utterances] == [("dialogue", "张三", "我来了")]
    assert preview.warnings == []
    assert [r.name for r in derive_references_from_text(text, PROJECT)[0]] == ["酒馆", "张三"]


def test_marks_recognized_on_a_line_do_not_suppress_residual_brace_warning():
    preview = build_script_preview("中景。@[张三]{我来了} 然后 {坏", PROJECT_WITHOUT_SCENES, _SOFT)
    assert [u.text for u in preview.utterances] == ["我来了"]
    assert keys(preview) == [WARN_UNCLOSED_BRACE]


def test_script_without_dialogue_symbols_derives_nothing():
    """A body without dialogue symbols -> utterances is naturally empty, with no warnings."""
    text = "中景，@[张三] 推门进 @[酒馆]。"
    preview = build_script_preview(text, PROJECT, _SOFT)
    assert preview.utterances == []
    assert preview.warnings == []
    assert [r.name for r in derive_references_from_text(text, PROJECT)[0]] == ["张三", "酒馆"]


def test_speaker_position_is_excluded_from_references():
    text = "@[酒馆] 内景，人声嘈杂。\n@[张三]：{我来了}"
    preview = build_script_preview(text, PROJECT, _SOFT)
    assert [r.name for r in derive_references_from_text(text, PROJECT)[0]] == ["酒馆"]
    assert [u.speaker for u in preview.utterances] == ["张三"]


def test_padded_speaker_uses_registered_character_without_warning():
    preview = build_script_preview(
        "开场。\n@[ 张三 ]：{我来了}",
        PROJECT_WITHOUT_SCENES,
        VoiceRenderSettings(voice_consistency="native", max_reference_audio=3, audio_ready={" 张三 "}),
    )

    assert [u.speaker for u in preview.utterances] == ["张三"]
    assert preview.warnings == []


def test_extract_mentions_skips_speaker_position():
    """The shared rule exit for both derivation paths (the script_plan tool and review write-back)."""
    text = "@[酒馆] 内景。\n@[张三]：{我来了}\n@[张三] 抬眼。"
    assert extract_mentions(text) == ["酒馆", "张三"]
    assert extract_mentions("@[张三]：{我来了}") == []


def test_dialogue_only_line_derives_utterance_without_reference():
    """A line with only dialogue: the reference image side and the utterance side must agree, and the
    speaker does not become a reference image.
    """
    text = "@[张三]：{我来了}"
    preview = build_script_preview(text, PROJECT, _SOFT)
    assert derive_references_from_text(text, PROJECT)[0] == []
    assert [(u.kind, u.speaker) for u in preview.utterances] == [("dialogue", "张三")]
    assert extract_mentions(text) == []


def test_warn_unit_without_scene_when_project_has_scene_assets():
    """For a unit that references no scene, the model decides the location freely; this hint can only be
    sent when the project has registered scenes.
    """
    preview = build_script_preview("中景，@[张三] 推门。", PROJECT, _SOFT)
    assert keys(preview) == [WARN_UNIT_WITHOUT_SCENE]
    assert preview.warnings[0]["params"] == {}


def test_no_scene_warning_when_unit_references_a_scene():
    preview = build_script_preview("@[酒馆] 内景，@[张三] 推门。", PROJECT, _SOFT)
    assert keys(preview) == []


def test_no_scene_warning_when_project_registers_no_scene():
    preview = build_script_preview("中景，@[张三] 推门。", PROJECT_WITHOUT_SCENES, _SOFT)
    assert keys(preview) == []


def test_scene_warning_ignores_reference_image_clipping():
    """A scene reference clipped by the capability limit does not change the decision: this asks whether the
    author wrote the reference, not how many images were sent.
    """
    preview = build_script_preview(
        "@[张三] 推门进 @[酒馆]。",
        PROJECT,
        _SOFT,
    )
    assert keys(preview) == []


def test_warn_unregistered_mention():
    preview = build_script_preview("@[王五] 推门。", PROJECT_WITHOUT_SCENES, _SOFT)
    assert keys(preview) == [WARN_UNREGISTERED_MENTION]
    assert preview.warnings[0]["params"] == {"name": "王五"}


def test_warn_unclosed_brace():
    preview = build_script_preview("他说 {我来了。", PROJECT_WITHOUT_SCENES, _SOFT)
    assert keys(preview) == [WARN_UNCLOSED_BRACE]
    assert preview.warnings[0]["params"]["line"] == 1


def test_warn_braces_not_speech():
    """When the speaker slot is broken, do not silently degrade to voiceover; emit a warning so the author
    sees this passage was not recognized as dialogue.
    """
    preview = build_script_preview("@[]：{我来了}。", PROJECT_WITHOUT_SCENES, _SOFT)
    assert keys(preview) == [WARN_BRACES_NOT_SPEECH]


def test_warn_unregistered_speaker():
    preview = build_script_preview("开场。\n@[王五]：{我来了}", PROJECT_WITHOUT_SCENES, _SOFT)
    assert keys(preview) == [WARN_UNREGISTERED_SPEAKER]
    assert preview.warnings[0]["params"] == {"name": "王五"}


#: Project payload where Zhang San has one registered derivative (no scenes, to avoid stacking the "no scene
#: referenced" warning).
PROJECT_WITH_DERIVATIVE = {
    **PROJECT_WITHOUT_SCENES,
    "characters": {**PROJECT["characters"], "张三": {"derivatives": {"劲装": {}}}},
}


class TestDerivativeWarnings:
    """``@[character/derivative]`` only warns in the editor and does not block (docs/adr/0064 / 0072)."""

    def test_registered_derivative_is_silent(self):
        preview = build_script_preview("@[张三/劲装] 推门。@[张三/劲装]{我来了}", PROJECT_WITH_DERIVATIVE, _SOFT)

        assert keys(preview) == []

    def test_unregistered_derivative_in_a_mention_warns(self):
        preview = build_script_preview("@[张三/夜行衣] 推门。", PROJECT_WITH_DERIVATIVE, _SOFT)

        assert keys(preview) == [WARN_UNREGISTERED_MENTION]
        assert preview.warnings[0]["params"] == {"name": "张三/夜行衣"}

    def test_unregistered_derivative_in_the_speaker_slot_warns(self):
        """The speaker slot is not derived into reference images, so the unregistered fact must be reported
        separately here.
        """
        preview = build_script_preview("开场。\n@[张三/夜行衣]{我来了}", PROJECT_WITH_DERIVATIVE, _SOFT)

        assert keys(preview) == [WARN_UNREGISTERED_MENTION]
        assert preview.warnings[0]["params"] == {"name": "张三/夜行衣"}

    def test_same_unregistered_derivative_written_in_both_slots_warns_once(self):
        """Outside marks and the speaker slot are two independently deduplicated sources; the same name
        should be reported only once.
        """
        preview = build_script_preview("@[张三/夜行衣] 推门。@[张三/夜行衣]{我来了}", PROJECT_WITH_DERIVATIVE, _SOFT)

        assert keys(preview) == [WARN_UNREGISTERED_MENTION]
        assert preview.warnings[0]["params"] == {"name": "张三/夜行衣"}

    def test_unregistered_base_reports_only_the_speaker_warning(self):
        preview = build_script_preview("开场。\n@[无名氏/夜行衣]{我来了}", PROJECT_WITH_DERIVATIVE, _SOFT)

        assert keys(preview) == [WARN_UNREGISTERED_SPEAKER]
        assert preview.warnings[0]["params"] == {"name": "无名氏"}

    def test_derivative_speaker_binds_the_base_voice(self):
        preview = build_script_preview(
            "开场。\n@[张三/劲装]{我来了}",
            PROJECT_WITH_DERIVATIVE,
            VoiceRenderSettings(voice_consistency="native", max_reference_audio=3),
        )

        assert [u.speaker for u in preview.utterances] == ["张三"]
        assert keys(preview) == [WARN_SPEAKER_WITHOUT_AUDIO]


def test_warn_speaker_without_reference_audio_only_on_native():
    text = "开场。\n@[李四]：{你迟到了}"
    native = build_script_preview(
        text, PROJECT_WITHOUT_SCENES, VoiceRenderSettings(voice_consistency="native", max_reference_audio=3)
    )
    assert keys(native) == [WARN_SPEAKER_WITHOUT_AUDIO]
    soft = build_script_preview(text, PROJECT_WITHOUT_SCENES, VoiceRenderSettings(voice_consistency="soft"))
    assert keys(soft) == []


def test_warn_speaker_audio_unavailable_distinguished_from_unset():
    """When ``audio_ready`` is not None, "field has a value but the audio is unavailable (not in
    audio_ready)" and "field not set" must emit different warnings: in the former the field is filled and
    the audio it points at should be checked, in the latter audio should be added in the character
    settings.
    """
    text = "开场。\n@[张三]：{我来了}\n@[李四]：{你迟到了}"
    preview = build_script_preview(
        text, PROJECT, VoiceRenderSettings(voice_consistency="native", max_reference_audio=3)
    )
    bindings = derive_voice_bindings(
        preview.utterances,
        PROJECT["characters"],
        VoiceRenderSettings(
            voice_consistency="native",
            max_reference_audio=3,
            # Zhang San's field has a value, Li Si's is not set; an empty audio_ready means the execution
            # layer resolved not a single clip.
            audio_ready=set(),
        ),
    )
    assert {"key": WARN_SPEAKER_AUDIO_UNAVAILABLE, "params": {"name": "张三"}} in bindings.warnings
    assert {"key": WARN_SPEAKER_WITHOUT_AUDIO, "params": {"name": "张三"}} not in bindings.warnings
    assert {"key": WARN_SPEAKER_WITHOUT_AUDIO, "params": {"name": "李四"}} in bindings.warnings
    assert {"key": WARN_SPEAKER_AUDIO_UNAVAILABLE, "params": {"name": "李四"}} not in bindings.warnings


@pytest.mark.parametrize("registered", [_NAME_NFC, _NAME_NFD], ids=["登记NFC", "登记NFD"])
@pytest.mark.parametrize("written", [_NAME_NFC, _NAME_NFD], ids=["出场NFC", "出场NFD"])
def test_combining_char_speaker_binds_audio_in_every_encoding_pairing(registered: str, written: str):
    """The four NFC/NFD pairings of a combining-character name give the same binding result: no silent
    degradation due to encoding-form differences.

    Neither the "unregistered" nor the "no usable audio" warning is sent; they do not block generation,
    and missing one means the user gets a final cut without the voice bound, rather than an error they
    can investigate.
    """
    project = {
        "characters": {registered: {"reference_audio": "assets/audio/x.wav"}},
        "scenes": {},
        "props": {},
    }
    text = f"开场。\n@[{written}]：{{Tôi đến rồi.}}"

    preview = build_script_preview(
        text, project, VoiceRenderSettings(voice_consistency="native", max_reference_audio=3)
    )
    assert keys(preview) == []

    # Execution-layer rule: audio_ready is built by resolve_reference_audio_paths keyed by the asset table,
    # which may likewise be in either form
    bindings = derive_voice_bindings(
        preview.utterances,
        project["characters"],
        VoiceRenderSettings(
            voice_consistency="native",
            max_reference_audio=3,
            audio_ready={registered},
            requires_reference_image=True,
        ),
        speakers_with_reference_image={registered},
    )
    assert bindings.speakers == [_NAME_NFC]
    assert bindings.audio_speakers == [_NAME_NFC]
    assert bindings.warnings == []


def test_derive_voice_bindings_degrades_on_malformed_character_entry():
    """When the execution layer passes ``audio_ready``, a non-dict character entry (project.json corrupted
    externally) must not crash: audio_field_set just finds no value and degrades to "not set", rather
    than letting ``.get`` raise AttributeError.
    """
    text = "开场。\n@[张三]：{我来了}"
    preview = build_script_preview(
        text, {"characters": {"张三": "bad"}}, VoiceRenderSettings(voice_consistency="native")
    )
    bindings = derive_voice_bindings(
        preview.utterances,
        {"张三": "bad"},
        VoiceRenderSettings(voice_consistency="native", max_reference_audio=3, audio_ready=set()),
    )
    assert {"key": WARN_SPEAKER_WITHOUT_AUDIO, "params": {"name": "张三"}} in bindings.warnings


def test_warn_speaker_audio_needs_image_when_backend_requires_per_image_attachment():
    """A purely off-screen speaker (the speaker slot of a dialogue mark produces no reference image) meeting
    a backend that requires per-image audio attachment (such as wan2.7-r2v) must get the same decision as
    the execution layer: the preview must not show it bound while execution degrades.
    """
    text = "@[张三]：{我来了}"
    preview = build_script_preview(
        text,
        PROJECT_WITHOUT_SCENES,
        VoiceRenderSettings(voice_consistency="native", max_reference_audio=3, requires_reference_image=True),
    )
    assert keys(preview) == [WARN_SPEAKER_AUDIO_NEEDS_IMAGE]
    assert preview.warnings[0]["params"] == {"name": "张三"}


def test_preview_does_not_clip_references_when_model_accepts_none():
    """上限为 0 时执行层不裁参考图，原样交给执行时的校验拒绝；预览按同一条裁剪线，不把音频降级归咎于裁图。"""
    # Only when Zhang San is written in the description slot is a reference image derived; with a limit of 1
    text = "@[酒馆] 内景，@[张三] 推门。\n@[张三]：{我来了}"
    preview = build_script_preview(
        text,
        PROJECT,
        VoiceRenderSettings(voice_consistency="native", max_reference_audio=3, requires_reference_image=True),
    )
    assert keys(preview) == []


def test_warn_reference_audio_overflow():
    text = "开场。\n@[张三]：{我来了}\n@[旁白者]：{我也在}"
    preview = build_script_preview(
        text, PROJECT_WITHOUT_SCENES, VoiceRenderSettings(voice_consistency="native", max_reference_audio=1)
    )
    assert keys(preview) == [WARN_REFERENCE_AUDIO_OVERFLOW]
    assert preview.warnings[0]["params"] == {"limit": 1, "name": "旁白者"}


def test_warn_silent_model_notice():
    text = "开场。\n@[张三]：{我来了}"
    preview = build_script_preview(
        text, PROJECT_WITHOUT_SCENES, VoiceRenderSettings(voice_consistency="none", model_id="minimax-01")
    )
    assert keys(preview) == [WARN_SILENT_MODEL]
    assert preview.warnings[0]["params"] == {"provider": "", "model": "minimax-01"}


def test_silent_model_notice_skips_a_voiceover_only_script():
    """Unattributed narration never enters the prompt, so "dialogue is only used as prompt reference" would
    point the investigation in the wrong direction for a pure narration script.
    """
    preview = build_script_preview(
        "开场。\n{那年冬天格外冷}",
        PROJECT_WITHOUT_SCENES,
        VoiceRenderSettings(voice_consistency="none", model_id="minimax-01"),
    )
    assert preview.warnings == []


def test_silent_model_notice_covers_an_unregistered_speaker():
    """Dialogue from an unregistered speaker is rendered from the original text as usual, and it must still
    be noted that it is only a prompt reference.
    """
    preview = build_script_preview(
        "开场。\n@[路人]：{我也在}",
        PROJECT_WITHOUT_SCENES,
        VoiceRenderSettings(voice_consistency="none", model_id="minimax-01"),
    )
    assert WARN_SILENT_MODEL in keys(preview)


def test_silent_model_notice_not_emitted_without_any_utterance():
    preview = build_script_preview(
        "开场。", PROJECT_WITHOUT_SCENES, VoiceRenderSettings(voice_consistency="none", model_id="m")
    )
    assert preview.warnings == []


def test_silent_episode_drops_audio_bindings_on_native_model():
    """With the silence switch off, class A models no longer bind reference audio either: the request
    carries no audio clips.
    """
    text = "开场。\n@[张三]：{我来了}"
    bindings = derive_voice_bindings(
        derive_utterances(text)[0],
        PROJECT["characters"],
        VoiceRenderSettings(voice_consistency="native", requested_generate_audio=False, max_reference_audio=3),
    )
    assert bindings.audio_speakers == []
    assert bindings.speakers == ["张三"]
    assert [w["key"] for w in bindings.warnings] == [WARN_SILENT_EPISODE]


def test_silent_episode_notice_replaces_per_speaker_audio_warnings():
    """When silent, "no reference audio set" is no longer reported per character: the reason is that this
    episode is silent, not that the character lacks audio.
    """
    text = "开场。\n@[张三]：{我来了}\n@[李四]：{我也在}"
    preview = build_script_preview(
        text, PROJECT_WITHOUT_SCENES, VoiceRenderSettings(voice_consistency="native", requested_generate_audio=False)
    )
    assert keys(preview) == [WARN_SILENT_EPISODE]
    assert preview.warnings[0]["params"] == {}


def test_silent_episode_notice_takes_precedence_over_silent_model():
    preview = build_script_preview(
        "开场。\n@[张三]：{我来了}",
        PROJECT_WITHOUT_SCENES,
        VoiceRenderSettings(voice_consistency="none", requested_generate_audio=False, model_id="minimax-01"),
    )
    assert keys(preview) == [WARN_SILENT_EPISODE]


def test_silent_episode_notice_not_emitted_without_any_utterance():
    preview = build_script_preview(
        "开场。",
        PROJECT_WITHOUT_SCENES,
        VoiceRenderSettings(voice_consistency="native", requested_generate_audio=False),
    )
    assert preview.warnings == []


def test_silent_episode_keeps_utterances_for_lip_sync():
    """Dialogue is derived as usual: in a silent video dialogue is still sent, and the provider can use it
    as a lip-sync reference.
    """
    preview = build_script_preview(
        "开场。\n@[张三]：{我来了}",
        PROJECT,
        VoiceRenderSettings(voice_consistency="native", requested_generate_audio=False),
    )
    assert [u.text for u in preview.utterances] == ["我来了"]


WARNING_KEYS = [
    WARN_UNREGISTERED_MENTION,
    WARN_UNCLOSED_BRACE,
    WARN_BRACES_NOT_SPEECH,
    WARN_UNREGISTERED_SPEAKER,
    WARN_SPEAKER_WITHOUT_AUDIO,
    WARN_REFERENCE_AUDIO_OVERFLOW,
    WARN_SILENT_MODEL,
    WARN_SILENT_EPISODE,
    WARN_SPEAKER_AUDIO_NEEDS_IMAGE,
]

WARNING_PARAMS = {
    WARN_UNREGISTERED_MENTION: {"name": "王五"},
    WARN_UNCLOSED_BRACE: {"line": 1, "excerpt": "他说 {我来了。"},
    WARN_BRACES_NOT_SPEECH: {"line": 2},
    WARN_UNREGISTERED_SPEAKER: {"name": "王五"},
    WARN_SPEAKER_WITHOUT_AUDIO: {"name": "李四"},
    WARN_REFERENCE_AUDIO_OVERFLOW: {"limit": 3, "name": "李四"},
    WARN_SILENT_MODEL: {"provider": "", "model": "minimax-01"},
    WARN_SILENT_EPISODE: {},
    WARN_SPEAKER_AUDIO_NEEDS_IMAGE: {"name": "李四"},
}


@pytest.mark.parametrize("locale", ["zh", "en", "vi"])
@pytest.mark.parametrize("key", WARNING_KEYS)
def test_warning_messages_render_in_all_locales(locale: str, key: str):
    assert key in MESSAGES[locale]
    text = _(key, locale=locale, **WARNING_PARAMS[key])
    assert text != key
    # not count as a leftover placeholder)
    for param in WARNING_PARAMS[key]:
        assert f"{{{param}}}" not in text


def test_zh_braces_warning_shows_literal_syntax_example():
    text = _(WARN_BRACES_NOT_SPEECH, locale="zh", line=2)
    assert "@[角色]{台词}" in text
