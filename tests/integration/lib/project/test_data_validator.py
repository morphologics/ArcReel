import json
from pathlib import Path

import pytest

from lib.project.data_validator import (
    DRAMA_SPEECH_OVERFLOW_TOLERANCE,
    DataValidator,
    validate_episode,
    validate_project,
)
from lib.speech.speech_rate import estimate_spoken_seconds


def _write_json(path: Path, payload: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _project_payload(content_mode: str = "narration") -> dict:
    return {
        "title": "Demo",
        "content_mode": content_mode,
        "generation_mode": "storyboard",
        "style": "Anime",
        "characters": {
            "姜月茴": {"description": "女主"},
        },
        "scenes": {
            "古宅": {"description": "废弃古宅，阴暗潮湿"},
        },
        "props": {
            "玉佩": {"description": "关键道具"},
        },
    }


class TestDataValidator:
    def test_validate_project_success(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload())

        validator = DataValidator(projects_dir=str(tmp_path / "projects"))
        result = validator.validate_project("demo")

        assert result.valid
        assert result.errors == []
        assert "Validation passed" in str(result)

    @pytest.mark.parametrize("style", [None, ""], ids=["absent", "empty"])
    def test_validate_project_accepts_project_without_style(self, tmp_path, style):
        """A project without a selected style (custom style image or not chosen yet) is valid; style is not a required field."""
        payload = _project_payload()
        if style is None:
            del payload["style"]
        else:
            payload["style"] = style
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", payload)

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

        assert result.valid
        assert result.errors == []

    @pytest.mark.parametrize("style", [None, 123, False, [], {}], ids=["null", "int", "bool", "list", "dict"])
    def test_validate_project_rejects_non_string_style(self, tmp_path, style):
        """A style value, when present, must be a string; explicit null and other types are reported as type errors, not
        let through as "no style selected".
        """
        payload = _project_payload()
        payload["style"] = style
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", payload)

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

        assert not result.valid
        assert any("字段类型错误：style 应为字符串" in error for error in result.errors)

    @pytest.mark.parametrize("style", [None, "", " \n"], ids=["absent", "empty", "whitespace"])
    def test_validate_project_rejects_selected_template_without_snapshot(self, tmp_path, style):
        """A project with a selected style template must carry the expanded snapshot, or the settings page shows the template
        as selected while the generation side gets no style.
        """
        payload = _project_payload()
        payload["style_template_id"] = "live_cinematic"
        if style is None:
            del payload["style"]
        else:
            payload["style"] = style
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", payload)

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

        assert not result.valid
        assert any("缺少必填字段：style" in error for error in result.errors)

    @pytest.mark.parametrize("template_id", [0, ["live_cinematic"]], ids=["falsy", "truthy"])
    def test_validate_project_rejects_non_string_template_id(self, tmp_path, template_id):
        """A non-string template id is reported as a type error and does not take part in the "selected template must have a
        snapshot" check.
        """
        payload = _project_payload()
        payload["style_template_id"] = template_id
        payload["style"] = ""
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", payload)

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

        assert not result.valid
        assert any("字段类型错误：style_template_id 应为字符串" in error for error in result.errors)
        assert not any("缺少必填字段：style" in error for error in result.errors)

    def test_validate_project_treats_empty_template_id_as_none(self, tmp_path):
        """The create API decides by truthiness whether to expand the template; an empty-string id is the same as null and
        requires no snapshot.
        """
        payload = _project_payload()
        payload["style_template_id"] = ""
        payload["style"] = ""
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", payload)

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

        assert result.valid

    def test_validate_project_accepts_selected_template_with_snapshot(self, tmp_path):
        payload = _project_payload()
        payload["style_template_id"] = "live_cinematic"
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", payload)

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

        assert result.valid

    def test_validate_project_reports_missing_and_invalid_fields(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        # Only a completely missing title field is an error; an empty string is valid under the new policy (frontend i18n
        # fallback)
        _write_json(
            project_dir / "project.json",
            {
                "content_mode": "invalid",
                "style": "",
                "characters": {"A": []},
                "scenes": {
                    "X": {"description": ""},
                },
                "props": {
                    "Y": {"description": ""},
                },
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

        assert not result.valid
        # title completely missing -> "missing required field", distinct from "wrong field type"
        assert any("缺少必填字段：title" in error for error in result.errors)
        assert any("content_mode" in error for error in result.errors)
        assert any("角色 'A' 数据格式错误" in error for error in result.errors)
        # Scenes / props with an empty description are not errors
        assert not any("场景 'X'" in error for error in result.errors)
        assert not any("道具 'Y'" in error for error in result.errors)

    def test_validate_project_rejects_non_string_title(self, tmp_path):
        # When the title field exists but its type is not string (e.g. int / null / list), give a clear message distinct
        # from "missing", so callers do not think the field was not written.
        project_dir = tmp_path / "projects" / "demo"
        payload = _project_payload()
        payload["title"] = 123
        _write_json(project_dir / "project.json", payload)

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

        assert not result.valid
        assert any("字段类型错误：title 应为字符串" in error for error in result.errors)
        assert not any("缺少必填字段：title" in error for error in result.errors)

    def test_validate_project_allows_empty_title(self, tmp_path):
        # An empty-string title is valid: the frontend falls back to the "Untitled project" i18n string; the lib layer no
        # longer requires a non-empty title, so the ProjectManager write path is not forced to store the slug as fallback.
        project_dir = tmp_path / "projects" / "demo"
        payload = _project_payload()
        payload["title"] = ""
        _write_json(project_dir / "project.json", payload)

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

        assert result.valid
        assert not any("title" in error for error in result.errors)

    def test_validate_project_rejects_non_string_voice_updated_at(self, tmp_path):
        # voice_updated_at is not in extra_string_fields (a system-only timestamp field, not open to generic PATCH), but its
        # type must still be validated: an external edit/import writing a non-string would silently produce NaN in the
        # frontend timestamp comparison.
        project_dir = tmp_path / "projects" / "demo"
        payload = _project_payload()
        payload["characters"]["姜月茴"]["voice_updated_at"] = 12345
        _write_json(project_dir / "project.json", payload)

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

        assert not result.valid
        assert any("voice_updated_at 必须是字符串" in error for error in result.errors)

    def test_validate_project_rejects_unparseable_voice_updated_at(self, tmp_path):
        # A string that is not valid ISO8601 is not caught by the type check above, but the frontend's
        # `new Date(iso).getTime()` parse yields NaN, which always compares false -- the banner thus silently stops working
        # instead of erroring, more hidden than a type error, so the value itself must be validated as parseable.
        project_dir = tmp_path / "projects" / "demo"
        payload = _project_payload()
        payload["characters"]["姜月茴"]["voice_updated_at"] = "not-a-date"
        _write_json(project_dir / "project.json", payload)

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

        assert not result.valid
        assert any("voice_updated_at 不是合法的 ISO8601 时间戳" in error for error in result.errors)

    def test_validate_project_rejects_unparseable_voice_notice_dismissed_at(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        payload = _project_payload()
        payload["characters"]["姜月茴"]["voice_notice_dismissed_at"] = "not-a-date"
        _write_json(project_dir / "project.json", payload)

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

        assert not result.valid
        assert any("voice_notice_dismissed_at 不是合法的 ISO8601 时间戳" in error for error in result.errors)

    def test_validate_project_accepts_z_and_offset_voice_timestamps(self, tmp_path):
        # Both formats actually written in the repo must pass: second-precision Z suffix (version restore) and
        # microsecond-precision +00:00 offset (datetime.now(UTC).isoformat()).
        project_dir = tmp_path / "projects" / "demo"
        payload = _project_payload()
        payload["characters"]["姜月茴"]["voice_updated_at"] = "2026-01-02T00:00:00.500000+00:00"
        payload["characters"]["姜月茴"]["voice_notice_dismissed_at"] = "2026-01-02T00:00:00Z"
        _write_json(project_dir / "project.json", payload)

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

        assert result.valid

    def test_validate_episode_narration_success_with_warnings(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload("narration"))
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "第一集",
                "content_mode": "narration",
                "segments": [
                    {
                        "segment_id": "E1S01",
                        "novel_text": "原文",
                        "characters_in_segment": ["姜月茴"],
                        "scenes": ["古宅"],
                        "props": ["玉佩"],
                        "image_prompt": "img",
                        "video_prompt": "vid",
                    }
                ],
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        assert result.valid
        assert any("缺少 duration_seconds" in w for w in result.warnings)

    def test_validate_episode_accepts_an_empty_title(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload("narration"))
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {"episode": 1, "title": "", "content_mode": "narration", "segments": []},
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        assert not any("title" in error for error in result.errors)

    def test_validate_episode_rejects_missing_narration_audio_file(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload("narration"))
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "第一集",
                "content_mode": "narration",
                "segments": [
                    {
                        "segment_id": "E1S01",
                        "novel_text": "原文",
                        "characters_in_segment": ["姜月茴"],
                        "image_prompt": "img",
                        "video_prompt": "vid",
                        "generated_assets": {"narration_audio": "audio/segment_E1S01.wav"},
                    }
                ],
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        # Referenced audio file does not exist -> central validation errors (no longer silently let through by an
        # allowlist)
        assert not result.valid
        assert any("narration_audio" in error for error in result.errors)

    def test_validate_episode_accepts_existing_narration_audio(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload("narration"))
        audio_file = project_dir / "audio" / "segment_E1S01.wav"
        audio_file.parent.mkdir(parents=True, exist_ok=True)
        audio_file.write_bytes(b"RIFFfakewav")
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "第一集",
                "content_mode": "narration",
                "segments": [
                    {
                        "segment_id": "E1S01",
                        "novel_text": "原文",
                        "characters_in_segment": ["姜月茴"],
                        "image_prompt": "img",
                        "video_prompt": "vid",
                        "generated_assets": {"narration_audio": "audio/segment_E1S01.wav"},
                    }
                ],
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        # File exists -> the whole validation chain should pass with no narration_audio-related errors
        assert result.valid
        assert not any("narration_audio" in error for error in result.errors)

    def test_validate_episode_accepts_split_segment_ids_and_missing_scenes_props_warning(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload("narration"))
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "第一集",
                "content_mode": "narration",
                "segments": [
                    {
                        "segment_id": "E1S03_1",
                        "novel_text": "原文",
                        "characters_in_segment": ["姜月茴"],
                        "image_prompt": "img",
                        "video_prompt": "vid",
                    }
                ],
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        assert result.valid
        # scenes/props are both optional; a warning is expected when missing
        assert any("缺少 scenes" in warning for warning in result.warnings)
        assert any("缺少 props" in warning for warning in result.warnings)

    def test_validate_episode_reports_invalid_references_and_fields(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload("narration"))
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": "bad",
                "title": "",
                "content_mode": "narration",
                "segments": [
                    {
                        "segment_id": "bad-id",
                        "duration_seconds": 5,
                        "novel_text": "",
                        "characters_in_segment": ["未知角色"],
                        "scenes": ["未知场景"],
                        "props": ["未知道具"],
                        "image_prompt": "",
                        "video_prompt": "",
                    }
                ],
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        assert not result.valid
        assert any("episode (整数)" in error for error in result.errors)
        assert any("segment_id 格式错误" in error for error in result.errors)
        # 5 is a positive integer -> valid, should no longer report a duration_seconds error
        assert not any("duration_seconds 值无效" in error for error in result.errors)
        assert any("不存在于 project.json 的角色" in error for error in result.errors)
        assert any("不存在于 project.json 的场景" in error for error in result.errors)
        assert any("不存在于 project.json 的道具" in error for error in result.errors)

    def test_validate_episode_accepts_nfc_nfd_mismatch_on_narration_segment_refs(self, tmp_path):
        """Segment character/scene/prop references are always compared after NFC normalization: since the registration gate
        stores NFC, existing scripts keeping the original NFD spelling must still pass, or valid scripts would be judged as
        referencing unregistered assets.
        """
        import unicodedata

        name_nfc = unicodedata.normalize("NFC", "Hiếu")
        name_nfd = unicodedata.normalize("NFD", "Hiếu")
        assert name_nfc != name_nfd

        project = _project_payload("narration")
        project["characters"] = {name_nfc: {"description": "女主"}}
        project["scenes"] = {name_nfc: {"description": "场景"}}
        project["props"] = {name_nfc: {"description": "道具"}}

        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", project)
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "第一集",
                "content_mode": "narration",
                "segments": [
                    {
                        "segment_id": "E1S01",
                        "duration_seconds": 4,
                        "novel_text": "原文",
                        "characters_in_segment": [name_nfd],
                        "scenes": [name_nfd],
                        "props": [name_nfd],
                        "image_prompt": "img",
                        "video_prompt": "vid",
                    }
                ],
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")
        assert result.valid, result.errors

    def test_validate_episode_accepts_nfc_nfd_mismatch_on_drama_scene_refs(self, tmp_path):
        """The three reference kinds of drama scenes are normalized the same way as narration segments."""
        import unicodedata

        name_nfc = unicodedata.normalize("NFC", "Hiếu")
        name_nfd = unicodedata.normalize("NFD", "Hiếu")

        project = _project_payload("drama")
        project["characters"] = {name_nfc: {"description": "女主"}}
        project["scenes"] = {name_nfc: {"description": "场景"}}
        project["props"] = {name_nfc: {"description": "道具"}}

        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", project)
        _write_json(
            project_dir / "scripts" / "episode_2.json",
            {
                "episode": 2,
                "title": "第二集",
                "content_mode": "drama",
                "scenes": [
                    {
                        "scene_id": "E2S01",
                        "duration_seconds": 8,
                        "characters_in_scene": [name_nfd],
                        "scenes": [name_nfd],
                        "props": [name_nfd],
                        "image_prompt": "img",
                        "video_prompt": "vid",
                    }
                ],
            },
        )

        result = validate_episode("demo", "episode_2.json", projects_dir=str(tmp_path / "projects"))
        assert result.valid, result.errors

    @pytest.mark.parametrize("bad_duration", [0, -1, "5", 4.5, True])
    def test_validate_episode_rejects_non_positive_integer_duration(self, tmp_path, bad_duration):
        """Non-positive-integer duration_seconds must still error (0 / negative / string / float / bool)."""
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload("narration"))
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "x",
                "content_mode": "narration",
                "segments": [
                    {
                        "segment_id": "E1S01",
                        "duration_seconds": bad_duration,
                        "novel_text": "x",
                        "image_prompt": "x",
                        "video_prompt": "x",
                    }
                ],
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        assert not result.valid, f"bad={bad_duration}"
        assert any("duration_seconds 值无效" in e for e in result.errors), f"bad={bad_duration}; errors={result.errors}"

    def test_validate_episode_drama_mode(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload("drama"))
        _write_json(
            project_dir / "scripts" / "episode_2.json",
            {
                "episode": 2,
                "title": "第二集",
                "content_mode": "drama",
                "scenes": [
                    {
                        "scene_id": "E2S01",
                        "duration_seconds": 8,
                        "characters_in_scene": ["姜月茴"],
                        "scenes": ["古宅"],
                        "props": ["玉佩"],
                        "image_prompt": "img",
                        "video_prompt": "vid",
                    }
                ],
            },
        )

        result = validate_episode("demo", "episode_2.json", projects_dir=str(tmp_path / "projects"))
        assert result.valid

    def _drama_episode_with_scene(self, tmp_path, scene_extra: dict, project_extra: dict | None = None):
        # Build a minimal drama episode; the scene merges scene_extra (for targeted utterances validation)
        project_dir = tmp_path / "projects" / "demo"
        project = _project_payload("drama")
        project.update(project_extra or {})
        _write_json(project_dir / "project.json", project)
        scene = {
            "scene_id": "E2S01",
            "duration_seconds": 8,
            "characters_in_scene": ["姜月茴"],
            "scenes": ["古宅"],
            "props": ["玉佩"],
            "image_prompt": "img",
            "video_prompt": "vid",
        }
        scene.update(scene_extra)
        _write_json(
            project_dir / "scripts" / "episode_2.json",
            {"episode": 2, "title": "第二集", "content_mode": "drama", "scenes": [scene]},
        )
        return validate_episode("demo", "episode_2.json", projects_dir=str(tmp_path / "projects"))

    def test_validate_episode_drama_accepts_valid_utterances(self, tmp_path):
        # Valid utterances (dialogue with speaker, voiceover without speaker) -> pass
        result = self._drama_episode_with_scene(
            tmp_path,
            {
                "utterances": [
                    {"kind": "dialogue", "speaker": "姜月茴", "text": "你来了。"},
                    {"kind": "voiceover", "speaker": None, "text": "那是命运的开端。"},
                ]
            },
        )
        assert result.valid

    def test_validate_episode_drama_rejects_non_list_utterances(self, tmp_path):
        # utterances present but not an array -> structural error
        result = self._drama_episode_with_scene(tmp_path, {"utterances": "这不是数组"})
        assert not result.valid
        assert any("utterances" in error for error in result.errors)

    def test_validate_episode_drama_rejects_dialogue_without_speaker(self, tmp_path):
        # kind <-> speaker: dialogue lacking a non-empty speaker -> validation fails
        result = self._drama_episode_with_scene(
            tmp_path, {"utterances": [{"kind": "dialogue", "speaker": "", "text": "无主台词"}]}
        )
        assert not result.valid
        assert any("speaker" in error for error in result.errors)

    def test_validate_episode_drama_rejects_voiceover_with_speaker(self, tmp_path):
        # kind <-> speaker: voiceover with a speaker -> validation fails
        result = self._drama_episode_with_scene(
            tmp_path, {"utterances": [{"kind": "voiceover", "speaker": "旁白人", "text": "解说"}]}
        )
        assert not result.valid
        assert any("speaker" in error for error in result.errors)

    def test_validate_episode_drama_rejects_non_string_speaker(self, tmp_path):
        # speaker neither string nor null (e.g. a number) -> validation fails: mirrors Pydantic's speaker: str | None type
        # constraint, instead of silently passing structural validation and only crashing in Pydantic
        result = self._drama_episode_with_scene(
            tmp_path, {"utterances": [{"kind": "voiceover", "speaker": 123, "text": "解说"}]}
        )
        assert not result.valid
        assert any("speaker" in error for error in result.errors)

    def test_validate_episode_drama_accepts_voiceover_blank_speaker(self, tmp_path):
        # An empty / whitespace-only voiceover speaker is equivalent to "no speaker" (same rule as Pydantic
        # _normalize_speaker) -> passes; not stricter than the authoritative Pydantic model
        result = self._drama_episode_with_scene(
            tmp_path, {"utterances": [{"kind": "voiceover", "speaker": "  ", "text": "解说"}]}
        )
        assert result.valid

    def test_validate_episode_drama_legacy_voiceover_tolerated(self, tmp_path):
        # Existing drama (no utterances, leftover old voiceover) goes through read-time migration; the validation layer lets
        # it through without blocking export
        result = self._drama_episode_with_scene(tmp_path, {"voiceover": ["旧画外音"]})
        assert result.valid

    def test_validate_episode_drama_warns_when_speech_overflows_scene(self, tmp_path):
        # One-sided upper bound: estimated speaking time (dialogue lines) exceeding scene duration x tolerance -> warn only,
        # does not block saving
        # 120 Chinese-character reading units, far above the tolerance upper bound of an 8-second scene
        long_line = "台词" * 60
        assert estimate_spoken_seconds(long_line, None) > 8 * (1 + DRAMA_SPEECH_OVERFLOW_TOLERANCE)
        result = self._drama_episode_with_scene(
            tmp_path,
            {
                "duration_seconds": 8,
                "utterances": [{"kind": "dialogue", "speaker": "姜月茴", "text": long_line}],
            },
        )
        assert result.valid, result.errors
        assert any("说话时长" in w for w in result.warnings)

    def test_validate_episode_drama_speech_overflow_uses_project_speech_rate(self, tmp_path):
        # Project-level speech rate override takes effect: the same dialogue line no longer triggers the speech-amount upper
        # bound warning under a fast override
        line = "台词" * 60
        scene = {
            "duration_seconds": 8,
            "utterances": [{"kind": "dialogue", "speaker": "姜月茴", "text": line}],
        }
        slow = self._drama_episode_with_scene(tmp_path / "slow", scene)
        assert any("说话时长" in w for w in slow.warnings)
        fast = self._drama_episode_with_scene(tmp_path / "fast", scene, {"speech_rate_units_per_second": 20})
        assert not any("说话时长" in w for w in fast.warnings)

    def test_validate_project_rejects_out_of_range_speech_rate(self, tmp_path):
        # A project-level speech rate override, when present, must fall within the hard range; out of range / non-numeric
        # are errors. 10**400 is an integer literal valid in project.json but beyond double range; it must report out of
        # range rather than abort validation
        for index, bad in enumerate((0, -1, 20.5, "5", 10**400)):
            case_root = tmp_path / f"case-{index}"
            project_dir = case_root / "projects" / "demo"
            payload = _project_payload("drama")
            payload["speech_rate_units_per_second"] = bad
            _write_json(project_dir / "project.json", payload)
            result = validate_project("demo", projects_dir=str(case_root / "projects"))
            assert not result.valid
            assert any("speech_rate_units_per_second" in e for e in result.errors)

    def test_validate_project_accepts_in_range_speech_rate(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        payload = _project_payload("drama")
        payload["speech_rate_units_per_second"] = 6.5
        _write_json(project_dir / "project.json", payload)
        result = validate_project("demo", projects_dir=str(tmp_path / "projects"))
        assert result.valid, result.errors

    def test_validate_project_rejects_out_of_range_episode_target_duration(self, tmp_path):
        # When present it must be integer seconds within the hard range; out of range / float / non-numeric are errors
        for index, bad in enumerate((5, 900, 120.0, "120")):
            case_root = tmp_path / f"etd-{index}"
            project_dir = case_root / "projects" / "demo"
            payload = _project_payload("drama")
            payload["episode_target_duration"] = bad
            _write_json(project_dir / "project.json", payload)
            result = validate_project("demo", projects_dir=str(case_root / "projects"))
            assert not result.valid
            assert any("episode_target_duration" in e for e in result.errors)

    def test_validate_project_accepts_in_range_episode_target_duration(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        payload = _project_payload("drama")
        payload["episode_target_duration"] = 120
        _write_json(project_dir / "project.json", payload)
        result = validate_project("demo", projects_dir=str(tmp_path / "projects"))
        assert result.valid, result.errors

    def test_validate_episode_drama_speech_overflow_counts_voiceover(self, tmp_path):
        # Speech amount includes voiceover: dialogue + voiceover are both counted in the estimate (same rule as subtitle
        # derivation)
        long_vo = "旁白" * 60
        result = self._drama_episode_with_scene(
            tmp_path,
            {
                "duration_seconds": 8,
                "utterances": [{"kind": "voiceover", "speaker": None, "text": long_vo}],
            },
        )
        assert result.valid, result.errors
        assert any("说话时长" in w for w in result.warnings)

    def test_validate_episode_drama_no_warning_when_speech_fits(self, tmp_path):
        # In bounds: speech amount within scene duration x tolerance -> no speech-amount warning
        result = self._drama_episode_with_scene(
            tmp_path,
            {
                "duration_seconds": 8,
                "utterances": [
                    {"kind": "dialogue", "speaker": "姜月茴", "text": "你来了。"},
                    {"kind": "voiceover", "speaker": None, "text": "夜色渐深。"},
                ],
            },
        )
        assert result.valid, result.errors
        assert not any("说话时长" in w for w in result.warnings)

    def test_validate_episode_drama_no_warning_when_speech_far_under_duration(self, tmp_path):
        # One-sided upper bound: speech far shorter than the shot duration is not warned (duration is driven by visuals,
        # silence is fine; "too little speech" is not checked)
        result = self._drama_episode_with_scene(
            tmp_path,
            {
                "duration_seconds": 30,
                "utterances": [{"kind": "dialogue", "speaker": "姜月茴", "text": "嗯。"}],
            },
        )
        assert result.valid, result.errors
        assert not any("说话时长" in w for w in result.warnings)

    def test_validate_episode_drama_no_speech_warning_without_utterances(self, tmp_path):
        # No utterances (existing / not filled) -> no speech-amount warning, and no crash
        result = self._drama_episode_with_scene(tmp_path, {"duration_seconds": 8})
        assert result.valid, result.errors
        assert not any("说话时长" in w for w in result.warnings)

    def test_validate_episode_drama_accepts_source_text(self, tmp_path):
        # source_text (verbatim source anchor) is a string -> pass
        result = self._drama_episode_with_scene(tmp_path, {"source_text": "推门而入，信纸还在桌上。"})
        assert result.valid

    def test_validate_episode_drama_accepts_missing_source_text(self, tmp_path):
        # source_text missing (existing / best-effort left empty) -> passes, defaults to empty string
        result = self._drama_episode_with_scene(tmp_path, {})
        assert result.valid

    @pytest.mark.parametrize("field", ["source_text", "scene_description"])
    def test_validate_episode_drama_rejects_non_string_text_field(self, tmp_path, field):
        # Non-string (e.g. a number) -> validation fails: mirrors Pydantic's str type constraint
        result = self._drama_episode_with_scene(tmp_path, {field: 123})
        assert not result.valid
        assert any(field in error for error in result.errors)

    def test_validate_episode_drama_accepts_scene_description(self, tmp_path):
        # The visual adaptation description passed through by conversion is a string -> pass (also accepted by the final
        # shot with extra=forbid)
        result = self._drama_episode_with_scene(tmp_path, {"scene_description": "雨夜天台，阿离背身而立"})
        assert result.valid

    def test_validate_episode_drama_rejects_null_source_text(self, tmp_path):
        # Explicit null source_text -> validation fails: distinguish "key missing" (passes, defaults to empty string) from
        # "explicit null" (rejected), same rule as the shared model's source_text: str (rejects null under extra=forbid), so
        # the validator does not pass what the model layer then fails
        result = self._drama_episode_with_scene(tmp_path, {"source_text": None})
        assert not result.valid
        assert any("source_text" in error for error in result.errors)

    def test_validate_helpers_on_missing_files(self, tmp_path):
        result = validate_project("missing", projects_dir=str(tmp_path / "projects"))
        assert not result.valid
        assert any("无法加载 project.json" in error for error in result.errors)

    def test_project_json_validates_scenes_and_props(self, tmp_path):
        """New schema: both the scenes and props dicts pass validation"""
        project_dir = tmp_path / "projects" / "demo"
        _write_json(
            project_dir / "project.json",
            {
                "title": "Test",
                "content_mode": "narration",
                "generation_mode": "storyboard",
                "style": "Anime",
                "characters": {},
                "scenes": {
                    "书房": {"description": "昏暗的古代书房"},
                    "庭院": {"description": "月下庭院"},
                },
                "props": {
                    "长剑": {"description": "寒光闪闪的长剑"},
                },
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")
        assert result.valid
        assert result.errors == []

    def test_project_json_rejects_legacy_clues(self, tmp_path):
        """A top-level clues field should report a deprecation error"""
        project_dir = tmp_path / "projects" / "demo"
        _write_json(
            project_dir / "project.json",
            {
                "title": "Test",
                "content_mode": "narration",
                "style": "Anime",
                "characters": {},
                "clues": {"玉佩": {"type": "prop", "description": "xxx", "importance": "major"}},
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")
        assert not result.valid
        assert any("已废弃字段 clues" in error for error in result.errors)

    def test_validate_episode_drama_invalid_scene_prop_refs(self, tmp_path):
        """Drama: references to undefined scenes/props should error"""
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload("drama"))
        _write_json(
            project_dir / "scripts" / "episode_3.json",
            {
                "episode": 3,
                "title": "第三集",
                "content_mode": "drama",
                "scenes": [
                    {
                        "scene_id": "E3S01",
                        "duration_seconds": 8,
                        "characters_in_scene": ["姜月茴"],
                        "scenes": ["未知场景"],
                        "props": ["未知道具"],
                        "image_prompt": "img",
                        "video_prompt": "vid",
                    }
                ],
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_3.json")
        assert not result.valid
        assert any("不存在于 project.json 的场景" in error for error in result.errors)
        assert any("不存在于 project.json 的道具" in error for error in result.errors)

    def test_validate_episode_malformed_segment_ref_reports_error_not_typeerror(self, tmp_path):
        """When segments[*].scenes mixes in unhashable elements such as dicts (the comparison branch of
        ``_validate_segment_refs``), it must take the validation-failure branch rather than crash on set operations --
        episode JSON comes from external files, and dirty data must be reported, not make validate_episode raise.
        """
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload("narration"))
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "第一集",
                "content_mode": "narration",
                "segments": [
                    {
                        "segment_id": "E1S01",
                        "duration_seconds": 5,
                        "novel_text": "text",
                        "characters_in_segment": ["姜月茴"],
                        "scenes": [{"malformed": True}],
                        "props": [],
                        "image_prompt": "img",
                        "video_prompt": "vid",
                    }
                ],
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")
        assert not result.valid
        assert any("不存在于 project.json 的场景" in error for error in result.errors)

    def test_legacy_scene_type_field_does_not_block_export(self, tmp_path):
        """Arbitrary leftover values in existing projects such as scene_type='dialogue'/'action'/'transition' (in Chinese)
        must not block export.

        The scene_type field is deprecated and the validator no longer checks it.
        """
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload("drama"))
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "x",
                "content_mode": "drama",
                "scenes": [
                    {
                        "scene_id": f"E1S{i:02d}",
                        "scene_type": legacy_value,
                        "duration_seconds": 8,
                        "characters_in_scene": ["姜月茴"],
                        "image_prompt": "img",
                        "video_prompt": "vid",
                    }
                    for i, legacy_value in enumerate(["对话", "动作", "过渡", "剧情", "空镜", "随便写"], start=1)
                ],
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")
        assert result.valid, f"导出预检查不应被 scene_type 阻断,errors={result.errors}"


class TestDerivativeReferences:
    """``characters_in_*`` accepts ``character/derivative``: the valid reference set is the same as for body references
    (docs/adr/0072).
    """

    @staticmethod
    def _episode(character_reference: str) -> dict:
        return {
            "episode": 1,
            "title": "第一集",
            "content_mode": "narration",
            "segments": [
                {
                    "segment_id": "E1S01",
                    "duration_seconds": 8,
                    "novel_text": "原文",
                    "characters_in_segment": [character_reference],
                    "scenes": ["古宅"],
                    "props": ["玉佩"],
                    "image_prompt": "img",
                    "video_prompt": "vid",
                }
            ],
        }

    def _validate(self, tmp_path, character_reference: str):
        project_dir = tmp_path / "projects" / "demo"
        payload = _project_payload()
        payload["characters"]["姜月茴"]["derivatives"] = {"劲装": {"description": "换上劲装", "character_sheet": ""}}
        _write_json(project_dir / "project.json", payload)
        _write_json(project_dir / "scripts" / "episode_1.json", self._episode(character_reference))

        return DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

    def test_registered_derivative_accepted(self, tmp_path):
        assert self._validate(tmp_path, "姜月茴/劲装").valid

    def test_unregistered_derivative_rejected(self, tmp_path):
        result = self._validate(tmp_path, "姜月茴/夜行衣")

        assert not result.valid
        assert any("不存在于 project.json 的角色" in error for error in result.errors)


class TestEpisodeLedgerFields:
    """Episode ledger fields: all may be missing (no position record for that episode); when present, their shape is
    validated against the lib.episode.episode_ledger model.
    """

    def _validate(self, tmp_path, episode_entry=None, whole_source_files="__absent__"):
        payload = _project_payload()
        if episode_entry is not None:
            payload["episodes"] = [episode_entry]
        if whole_source_files != "__absent__":
            payload["whole_source_files"] = whole_source_files
        _write_json(tmp_path / "projects" / "demo" / "project.json", payload)
        return DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

    def _entry(self, **ledger_fields):
        return {"episode": 1, "title": "开端", "script_file": "scripts/episode_1.json", **ledger_fields}

    def test_legacy_entry_without_ledger_fields_is_valid(self, tmp_path):
        result = self._validate(tmp_path, self._entry())
        assert result.valid, result.errors

    def test_bool_episode_num_rejected(self, tmp_path):
        """True/False are int subclasses but not valid episode numbers: they would collide with episodes 1/0 on the same
        key, so they must be explicitly rejected.
        """
        result = self._validate(tmp_path, self._entry(episode=True))
        assert any("episode" in e for e in result.errors)

    def test_full_ledger_entry_is_valid(self, tmp_path):
        result = self._validate(
            tmp_path,
            self._entry(
                source_range={"source_file": "source/novel.txt", "start": 0, "end": 100},
                hook="悬念钩子",
                outline={"story_beats": ["开端", "冲突"], "next_episode_teaser": "下集更精彩"},
                ledger_status="planned",
            ),
            whole_source_files=[{"source_file": "source/novel.txt"}],
        )
        assert result.valid, result.errors

    def test_empty_title_allowed_on_episode_entry(self, tmp_path):
        # Entries newly created by orphan-entry registration have an empty-string title; the writer (script sync) also
        # writes "" when the script lacks a title
        entry = self._entry()
        entry["title"] = ""
        result = self._validate(tmp_path, entry)
        assert result.valid, result.errors

    def test_missing_title_still_reported(self, tmp_path):
        entry = self._entry()
        del entry["title"]
        result = self._validate(tmp_path, entry)
        assert any("title" in e for e in result.errors)

    def test_unknown_ledger_status_tolerated(self, tmp_path):
        """Values outside the current status set are tolerated as "no status": existing projects may keep deprecated status
        values.
        """
        result = self._validate(tmp_path, self._entry(ledger_status="done"))
        assert result.valid, result.errors

    def test_non_string_ledger_status_rejected(self, tmp_path):
        result = self._validate(tmp_path, self._entry(ledger_status=3))
        assert any("ledger_status" in e for e in result.errors)

    def test_malformed_source_range_rejected(self, tmp_path):
        result = self._validate(
            tmp_path,
            self._entry(source_range={"source_file": "source/novel.txt", "start": 100, "end": 1}),
        )
        assert any("source_range" in e for e in result.errors)

    def test_escaping_source_file_rejected(self, tmp_path):
        # source_file is what consumers use to read the source by path; out-of-bounds values (..) must be rejected at the
        # validation layer
        result = self._validate(
            tmp_path,
            self._entry(source_range={"source_file": "../outside.txt", "start": 0, "end": 1}),
        )
        assert any("source_range" in e for e in result.errors)

    @pytest.mark.parametrize(
        "item",
        [
            {"source_file": "/etc/passwd"},
            {"source_file": "source/nested/a.txt"},
            {"source_file": "source/episode_1.txt"},
            {"source_file": "source/cover.png"},
            "source/novel.txt",
        ],
    )
    def test_invalid_whole_source_file_rejected(self, tmp_path, item):
        result = self._validate(tmp_path, whole_source_files=[item])
        assert any("whole_source_files[0]" in e for e in result.errors)

    def test_whole_source_files_must_be_an_array(self, tmp_path):
        result = self._validate(tmp_path, whole_source_files={"source_file": "source/novel.txt"})
        assert any("whole_source_files" in e for e in result.errors)

    def test_unknown_source_origin_rejected(self, tmp_path):
        result = self._validate(tmp_path, self._entry(source_origin="pasted"))
        assert any("source_origin" in e for e in result.errors)

    @pytest.mark.parametrize("origin", ["own", "none"])
    def test_source_range_requires_a_cut_episode(self, tmp_path, origin):
        result = self._validate(
            tmp_path,
            self._entry(source_origin=origin, source_range={"source_file": "source/novel.txt", "start": 0, "end": 1}),
        )
        assert any("source_range" in e for e in result.errors)

    def test_unhashable_source_origin_is_reported_not_raised(self, tmp_path):
        result = self._validate(
            tmp_path,
            self._entry(source_origin=["own"], source_range={"source_file": "source/novel.txt", "start": 0, "end": 1}),
        )
        assert any("source_origin" in e for e in result.errors)

    def test_legacy_status_with_source_range_tolerated(self, tmp_path):
        """Legacy status value + valid source_range are no longer validated as mutually exclusive: position truth looks only
        at source_range itself.
        """
        result = self._validate(
            tmp_path,
            self._entry(
                ledger_status="已废弃的状态",
                source_range={"source_file": "source/novel.txt", "start": 0, "end": 1},
            ),
        )
        assert result.valid, result.errors

    def test_non_string_hook_rejected(self, tmp_path):
        result = self._validate(tmp_path, self._entry(hook=123))
        assert any("hook" in e for e in result.errors)

    def test_malformed_outline_rejected(self, tmp_path):
        result = self._validate(tmp_path, self._entry(outline={"story_beats": "不是列表"}))
        assert any("outline" in e for e in result.errors)

    def test_empty_whole_source_files_is_valid(self, tmp_path):
        result = self._validate(tmp_path, whole_source_files=[])
        assert result.valid, result.errors

    def test_tree_validation_allows_missing_script_for_ledgered_entry(self, tmp_path):
        """A ledger entry's script_file is a forward-looking contract: a script not generated yet is not a tree validation
        error.
        """
        payload = _project_payload()
        payload["episodes"] = [
            {
                "episode": 1,
                "title": "",
                "script_file": "scripts/episode_1.json",
                "ledger_status": "planned",
                "source_range": {"source_file": "source/novel.txt", "start": 0, "end": 5},
            }
        ]
        _write_json(tmp_path / "projects" / "demo" / "project.json", payload)
        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project_tree(
            tmp_path / "projects" / "demo"
        )
        assert not any("script_file" in e for e in result.errors), result.errors

    def test_tree_validation_allows_missing_script_for_entry_without_ledger_status(self, tmp_path):
        """The v2->v3 migration no longer backfills ledger_status, so entries of upgraded old projects may never have that
        field: a valid shape (episode number parseable) counts as a normal ledger entry, and a missing script does not
        block either.
        """
        payload = _project_payload()
        payload["episodes"] = [{"episode": 1, "title": "x", "script_file": "scripts/episode_1.json"}]
        _write_json(tmp_path / "projects" / "demo" / "project.json", payload)
        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project_tree(
            tmp_path / "projects" / "demo"
        )
        assert not any("script_file" in e for e in result.errors), result.errors

    def test_tree_validation_missing_script_still_blocks_malformed_entry(self, tmp_path):
        """A malformed entry whose episode number cannot be parsed is not a valid ledger entry: script_file must still exist."""
        payload = _project_payload()
        payload["episodes"] = [{"title": "x", "script_file": "scripts/episode_1.json"}]
        _write_json(tmp_path / "projects" / "demo" / "project.json", payload)
        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project_tree(
            tmp_path / "projects" / "demo"
        )
        assert any("episodes[0].script_file" in e for e in result.errors)

    @pytest.mark.parametrize("bad_episode_num", [0, -1])
    def test_tree_validation_missing_script_still_blocks_non_positive_episode_num(self, tmp_path, bad_episode_num):
        """0/negative episode numbers can be parsed by parse_episode_num but are not valid episode numbers: script_file must
        still exist.
        """
        payload = _project_payload()
        payload["episodes"] = [{"episode": bad_episode_num, "title": "x", "script_file": "scripts/episode_1.json"}]
        _write_json(tmp_path / "projects" / "demo" / "project.json", payload)
        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project_tree(
            tmp_path / "projects" / "demo"
        )
        assert any("episodes[0].script_file" in e for e in result.errors)

    def test_tree_validation_traversal_still_rejected_for_ledgered_entry(self, tmp_path):
        """missing_ok only exempts "file does not exist"; path traversal is still rejected for ledger entries."""
        payload = _project_payload()
        payload["episodes"] = [
            {
                "episode": 1,
                "title": "",
                "script_file": "../outside.json",
                "ledger_status": "planned",
            }
        ]
        _write_json(tmp_path / "projects" / "demo" / "project.json", payload)
        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project_tree(
            tmp_path / "projects" / "demo"
        )
        assert any("越界" in e for e in result.errors)

    def test_tree_validation_reference_audio_missing_field_is_valid(self, tmp_path):
        """reference_audio is optional: a character without that field / with an empty string must not error."""
        payload = _project_payload()
        _write_json(tmp_path / "projects" / "demo" / "project.json", payload)
        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project_tree(
            tmp_path / "projects" / "demo"
        )
        assert not any("reference_audio" in e for e in result.errors)

    def test_tree_validation_reference_audio_accepts_existing_file(self, tmp_path):
        payload = _project_payload()
        payload["characters"]["姜月茴"]["reference_audio"] = "characters/refs_audio/姜月茴.wav"
        _write_json(tmp_path / "projects" / "demo" / "project.json", payload)
        audio_path = tmp_path / "projects" / "demo" / "characters" / "refs_audio" / "姜月茴.wav"
        audio_path.parent.mkdir(parents=True, exist_ok=True)
        audio_path.write_bytes(b"fake-wav-bytes")

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project_tree(
            tmp_path / "projects" / "demo"
        )
        assert not any("reference_audio" in e for e in result.errors)

    def test_tree_validation_reference_audio_missing_file_rejected(self, tmp_path):
        payload = _project_payload()
        payload["characters"]["姜月茴"]["reference_audio"] = "characters/refs_audio/姜月茴.wav"
        _write_json(tmp_path / "projects" / "demo" / "project.json", payload)

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project_tree(
            tmp_path / "projects" / "demo"
        )
        assert any("reference_audio" in e for e in result.errors)

    def test_tree_validation_reference_audio_rejects_path_traversal(self, tmp_path):
        payload = _project_payload()
        payload["characters"]["姜月茴"]["reference_audio"] = "../outside.wav"
        _write_json(tmp_path / "projects" / "demo" / "project.json", payload)

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project_tree(
            tmp_path / "projects" / "demo"
        )
        assert any("reference_audio" in e and "越界" in e for e in result.errors)


def _ad_project_payload(**overrides) -> dict:
    payload = {
        "title": "速干杯带货",
        "content_mode": "ad",
        "generation_mode": "storyboard",
        "style": "Realistic",
        "target_duration": 60,
        "brief": "突出 3 秒速干卖点",
        "episodes": [{"episode": 1, "title": "", "script_file": "scripts/episode_1.json"}],
        "characters": {"主播": {"description": "出镜模特"}},
        "scenes": {"客厅": {"description": "现代客厅"}},
        "props": {"速干杯": {"description": "主推商品"}},
    }
    payload.update(overrides)
    return payload


class TestAdProjectValidation:
    """project.json validation for ad/short projects: target_duration/brief fields and the always-single-episode
    constraint.
    """

    def _validate(self, tmp_path, payload: dict):
        _write_json(tmp_path / "projects" / "demo" / "project.json", payload)
        return DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

    def test_valid_ad_project_passes(self, tmp_path):
        result = self._validate(tmp_path, _ad_project_payload())
        assert result.valid, result.errors

    def test_ad_accepts_arbitrary_positive_target_duration(self, tmp_path):
        # The UI only offers four options, but the data layer accepts any positive integer seconds
        result = self._validate(tmp_path, _ad_project_payload(target_duration=47))
        assert result.valid, result.errors

    def test_ad_missing_target_duration_rejected(self, tmp_path):
        payload = _ad_project_payload()
        del payload["target_duration"]
        result = self._validate(tmp_path, payload)
        assert not result.valid
        assert any("target_duration" in e for e in result.errors)

    def test_ad_non_positive_target_duration_rejected(self, tmp_path):
        for bad in (0, -5, "60", True):
            result = self._validate(tmp_path, _ad_project_payload(target_duration=bad))
            assert not result.valid, f"target_duration={bad!r} 应被拒绝"
            assert any("target_duration" in e for e in result.errors)

    def test_ad_non_string_brief_rejected(self, tmp_path):
        result = self._validate(tmp_path, _ad_project_payload(brief=123))
        assert not result.valid
        assert any("brief" in e for e in result.errors)

    def test_ad_with_default_duration_rejected(self, tmp_path):
        result = self._validate(tmp_path, _ad_project_payload(default_duration=8))
        assert not result.valid
        assert any("default_duration" in e for e in result.errors)

    def test_ad_with_episode_target_duration_rejected(self, tmp_path):
        result = self._validate(tmp_path, _ad_project_payload(episode_target_duration=120))
        assert not result.valid
        assert any("episode_target_duration" in e for e in result.errors)

    def test_ad_episodes_must_be_single_episode_one(self, tmp_path):
        multi = _ad_project_payload(
            episodes=[
                {"episode": 1, "title": "", "script_file": "scripts/episode_1.json"},
                {"episode": 2, "title": "", "script_file": "scripts/episode_2.json"},
            ]
        )
        result = self._validate(tmp_path, multi)
        assert not result.valid
        assert any("episodes" in e for e in result.errors)

        wrong_num = _ad_project_payload(episodes=[{"episode": 2, "title": "", "script_file": "scripts/episode_2.json"}])
        result = self._validate(tmp_path, wrong_num)
        assert not result.valid

        empty = _ad_project_payload(episodes=[])
        result = self._validate(tmp_path, empty)
        assert not result.valid

    def test_target_duration_and_brief_rejected_outside_ad(self, tmp_path):
        payload = _project_payload("narration")
        payload["target_duration"] = 60
        result = self._validate(tmp_path, payload)
        assert not result.valid
        assert any("target_duration" in e for e in result.errors)

        payload = _project_payload("drama")
        payload["brief"] = "x"
        result = self._validate(tmp_path, payload)
        assert not result.valid
        assert any("brief" in e for e in result.errors)

    def test_narration_and_drama_payloads_unaffected(self, tmp_path):
        for mode in ("narration", "drama"):
            result = self._validate(tmp_path, _project_payload(mode))
            assert result.valid, result.errors

    def test_ad_grid_storyboard_rejected(self, tmp_path):
        result = self._validate(tmp_path, _ad_project_payload(grid_storyboard=True))
        assert not result.valid
        assert any("grid_storyboard" in e for e in result.errors)

    def test_ad_grid_storyboard_false_passes(self, tmp_path):
        result = self._validate(tmp_path, _ad_project_payload(grid_storyboard=False))
        assert result.valid, result.errors


class TestGenerationModeValidation:
    """Validation of the required two-valued generation mode (generation_mode) and the type of the grid switch
    (grid_storyboard).
    """

    def _validate(self, tmp_path, payload: dict):
        _write_json(tmp_path / "projects" / "demo" / "project.json", payload)
        return DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

    @pytest.mark.parametrize("mode", ["storyboard", "reference_video"])
    def test_binary_route_values_pass(self, tmp_path, mode):
        payload = _project_payload()
        payload["generation_mode"] = mode
        result = self._validate(tmp_path, payload)
        assert result.valid, result.errors

    def test_missing_generation_mode_rejected(self, tmp_path):
        payload = _project_payload()
        del payload["generation_mode"]
        result = self._validate(tmp_path, payload)
        assert not result.valid
        assert any("缺少必填字段：generation_mode" in e for e in result.errors)

    @pytest.mark.parametrize("mode", ["grid", "single", "bogus"])
    def test_non_binary_route_rejected(self, tmp_path, mode):
        payload = _project_payload()
        payload["generation_mode"] = mode
        result = self._validate(tmp_path, payload)
        assert not result.valid
        assert any("generation_mode 值无效" in e for e in result.errors)

    @pytest.mark.parametrize("mode", [{"value": "storyboard"}, ["storyboard"], 5])
    def test_non_scalar_route_reported_as_error(self, tmp_path, mode):
        """Non-scalar dirty values are reported as validation errors rather than raising -- archive import relies on this to
        return 400 instead of 500.
        """
        payload = _project_payload()
        payload["generation_mode"] = mode
        result = self._validate(tmp_path, payload)
        assert not result.valid
        assert any("generation_mode 值无效" in e for e in result.errors)

    def test_grid_storyboard_true_passes_on_storyboard_route(self, tmp_path):
        payload = _project_payload()
        payload["grid_storyboard"] = True
        result = self._validate(tmp_path, payload)
        assert result.valid, result.errors

    def test_grid_storyboard_non_bool_rejected(self, tmp_path):
        payload = _project_payload()
        payload["grid_storyboard"] = "yes"
        result = self._validate(tmp_path, payload)
        assert not result.valid
        assert any("grid_storyboard" in e for e in result.errors)


class TestAdEpisodeValidation:
    """Structure and reference integrity validation of ad/short scripts (flat shots[])."""

    def _ad_shot(self, **overrides) -> dict:
        shot = {
            "shot_id": "E1S01",
            "section": "hook",
            "duration_seconds": 3,
            "voiceover_text": "三秒速干，告别水渍",
            "characters_in_shot": ["主播"],
            "scenes": ["客厅"],
            "props": [],
            "products_in_shot": [],
            "image_prompt": "img",
            "video_prompt": "vid",
        }
        shot.update(overrides)
        return shot

    def _validate(self, tmp_path, shots: list[dict], project: dict | None = None):
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", project or _ad_project_payload())
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {"episode": 1, "title": "速干杯带货", "content_mode": "ad", "shots": shots},
        )
        return DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

    def test_valid_ad_script_passes(self, tmp_path):
        result = self._validate(tmp_path, [self._ad_shot()])
        assert result.valid, result.errors

    def test_empty_shots_are_a_legal_empty_script(self, tmp_path):
        result = self._validate(tmp_path, [])
        assert result.valid, result.errors

    def test_bad_shot_id_rejected(self, tmp_path):
        result = self._validate(tmp_path, [self._ad_shot(shot_id="S01")])
        assert not result.valid
        assert any("shot_id" in e for e in result.errors)

    def test_missing_voiceover_text_rejected(self, tmp_path):
        shot = self._ad_shot()
        del shot["voiceover_text"]
        result = self._validate(tmp_path, [shot])
        assert not result.valid
        assert any("voiceover_text" in e for e in result.errors)

    def test_non_string_voiceover_text_rejected(self, tmp_path):
        result = self._validate(tmp_path, [self._ad_shot(voiceover_text=42)])
        assert not result.valid
        assert any("voiceover_text" in e for e in result.errors)

    def test_unknown_character_reference_rejected(self, tmp_path):
        result = self._validate(tmp_path, [self._ad_shot(characters_in_shot=["不存在的人"])])
        assert not result.valid
        assert any("characters_in_shot" in e for e in result.errors)

    def test_unknown_product_reference_rejected(self, tmp_path):
        result = self._validate(tmp_path, [self._ad_shot(products_in_shot=["不存在的商品"])])
        assert not result.valid
        assert any("products_in_shot" in e for e in result.errors)

    def test_shot_product_reference_accepts_nfc_nfd_mismatch_on_storyboard_path(self, tmp_path):
        """products_in_shot is normalized the same way as storyboard image generation input (resolved via the reference
        catalog): valid product names with NFC/NFD mismatch must pass, or the validation layer would be stricter than
        assembly at actual generation time and block products assembly can in fact resolve.
        """
        import unicodedata

        name_nfc = unicodedata.normalize("NFC", "Hiếu")
        name_nfd = unicodedata.normalize("NFD", "Hiếu")
        assert name_nfc != name_nfd

        project = _ad_project_payload(products={name_nfd: {"description": "主推商品"}})
        result = self._validate(tmp_path, [self._ad_shot(products_in_shot=[name_nfc])], project=project)
        assert result.valid, result.errors

    def test_shot_reference_accepts_nfc_nfd_mismatch_on_storyboard_path(self, tmp_path):
        """Asset references on the storyboard path are also compared after NFC normalization: that path's reference image
        assembly (lib.artifacts.generation_input, resolved via the reference catalog) indexes after normalization; if the
        validation layer compared raw here it would reject valid names that assembly can in fact resolve.
        """
        import unicodedata

        name_nfc = unicodedata.normalize("NFC", "Hiếu")
        name_nfd = unicodedata.normalize("NFD", "Hiếu")
        assert name_nfc != name_nfd

        project = _ad_project_payload(characters={name_nfd: {"description": "出镜模特"}})
        result = self._validate(tmp_path, [self._ad_shot(characters_in_shot=[name_nfc])], project=project)
        assert result.valid, result.errors

    def test_missing_duration_warns_with_default(self, tmp_path):
        shot = self._ad_shot()
        del shot["duration_seconds"]
        result = self._validate(tmp_path, [shot])
        assert result.valid, result.errors
        assert any("duration_seconds" in w for w in result.warnings)

    def test_storyboard_path_accepts_duration_above_reference_cap(self, tmp_path):
        """Member validation on the storyboard path lives in the generation schema layer (supported_durations enum); the
        validator only checks positive integers, and 16 seconds is not rejected by the reference range.
        """
        result = self._validate(tmp_path, [self._ad_shot(duration_seconds=16)])
        assert result.valid, result.errors

    def test_total_duration_drift_warns_but_passes(self, tmp_path):
        """Total script duration deviating from target_duration beyond the threshold only warns, does not block."""
        project = _ad_project_payload(target_duration=60)
        result = self._validate(tmp_path, [self._ad_shot(duration_seconds=3)], project=project)
        assert result.valid, result.errors
        assert any("target_duration" in w for w in result.warnings)

    def test_total_duration_close_to_target_no_warning(self, tmp_path):
        project = _ad_project_payload(target_duration=12)
        shots = [
            self._ad_shot(shot_id="E1S01", duration_seconds=3),
            self._ad_shot(shot_id="E1S02", duration_seconds=4),
            self._ad_shot(shot_id="E1S03", duration_seconds=4),
        ]
        result = self._validate(tmp_path, shots, project=project)
        assert result.valid, result.errors
        assert not any("target_duration" in w for w in result.warnings)


class TestAdEpisodeValidationEdgeCases:
    """Dirty-data tolerance for ad storyboard scripts."""

    def test_non_string_shot_id_reported_not_crash(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _ad_project_payload())
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "T",
                "content_mode": "ad",
                "shots": [{"shot_id": 101, "voiceover_text": "x", "image_prompt": "i", "video_prompt": "v"}],
            },
        )
        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")
        assert not result.valid
        assert any("shot_id" in e for e in result.errors)

    def test_products_bucket_not_dict_reported_not_crash(self, tmp_path):
        project = _ad_project_payload()
        project["products"] = ["速干杯"]
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", project)
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "T",
                "content_mode": "ad",
                "shots": [
                    {
                        "shot_id": "E1S01",
                        "voiceover_text": "x",
                        "products_in_shot": ["速干杯"],
                        "image_prompt": "i",
                        "video_prompt": "v",
                    }
                ],
            },
        )
        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")
        assert not result.valid
        assert any("products_in_shot" in e for e in result.errors)

    def test_ad_missing_episodes_key_rejected(self, tmp_path):
        payload = _ad_project_payload()
        del payload["episodes"]
        _write_json(tmp_path / "projects" / "demo" / "project.json", payload)
        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")
        assert not result.valid
        assert any("恒为第 1 集单条" in e for e in result.errors)


class TestAdReferenceVideoUnitsValidation:
    """Ad reference-to-video shares the self-contained video_units validation with the other content modes."""

    @staticmethod
    def _unit(**overrides) -> dict:
        unit = {
            "unit_id": "E1U1",
            "text": "@[主播] 展示 @[速干杯]",
            "duration_seconds": 7,
            "generated_assets": {"status": "pending"},
        }
        unit.update(overrides)
        return unit

    def _validate(self, tmp_path, units) -> object:
        project_dir = tmp_path / "projects" / "demo"
        project = _ad_project_payload(
            generation_mode="reference_video",
            products={"速干杯": {"description": "主推商品"}},
        )
        _write_json(project_dir / "project.json", project)
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {"episode": 1, "title": "速干杯带货", "content_mode": "ad", "video_units": units},
        )
        return DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

    def test_valid_self_contained_unit_passes(self, tmp_path):
        result = self._validate(tmp_path, [self._unit()])
        assert result.valid, result.errors

    def test_replan_shell_allows_empty_text_and_zero_duration(self, tmp_path):
        result = self._validate(tmp_path, [self._unit(text="", duration_seconds=0, needs_replan=True)])
        assert result.valid, result.errors

    def test_normal_unit_rejects_empty_text_and_zero_duration(self, tmp_path):
        result = self._validate(tmp_path, [self._unit(text="   ", duration_seconds=0, needs_replan=False)])
        assert not result.valid
        assert any("text" in error for error in result.errors)
        assert any("duration_seconds" in error for error in result.errors)

    def test_text_must_be_a_string(self, tmp_path):
        result = self._validate(tmp_path, [self._unit(text=["镜头1"])])
        assert not result.valid
        assert any("text" in error for error in result.errors)

    def test_needs_replan_must_be_boolean(self, tmp_path):
        result = self._validate(tmp_path, [self._unit(needs_replan="yes")])
        assert not result.valid
        assert any("needs_replan" in error for error in result.errors)

    def test_unregistered_mention_is_not_a_structural_error(self, tmp_path):
        """Reference images are derived at execution time: an unregistered `@[name]` in the body only warns on the render
        side and is not judged a structural error.
        """
        result = self._validate(tmp_path, [self._unit(text="@[不存在的资产] 出现在画面里")])
        assert result.valid, result.errors

    def test_unparseable_video_generated_at_rejected(self, tmp_path):
        unit = self._unit(generated_assets={"status": "completed", "video_generated_at": "not-a-date"})
        result = self._validate(tmp_path, [unit])
        assert not result.valid
        assert any("video_generated_at 不是合法的 ISO8601 时间戳" in error for error in result.errors)

    def test_malformed_entry_rejected(self, tmp_path):
        result = self._validate(tmp_path, ["not-a-dict", {"unit_id": "E1U2"}])
        assert not result.valid
        assert any("video_units[0]" in error for error in result.errors)
        assert any("text" in error for error in result.errors)


class TestSourceKindValidation:
    """Source kind is recorded with the source file: missing passes as novel, only invalid values are blocked; also locks
    in the generic-speaker regression.
    """

    def _validate(self, tmp_path, project):
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", project)
        return DataValidator(projects_dir=str(tmp_path / "projects")).validate_project("demo")

    def _payload(self, file_kind: object = None, episode_kind: object = None) -> dict:
        payload = _project_payload("drama")
        payload["whole_source_files"] = [
            {"source_file": "source/novel.txt", **({} if file_kind is None else {"source_kind": file_kind})}
        ]
        payload["episodes"] = [
            {
                "episode": 1,
                "title": "第一集",
                "script_file": "scripts/episode_1.json",
                "source_origin": "own",
                **({} if episode_kind is None else {"source_kind": episode_kind}),
            }
        ]
        return payload

    def test_missing_source_kind_is_valid(self, tmp_path):
        result = self._validate(tmp_path, self._payload())
        assert result.valid, result.errors

    @pytest.mark.parametrize("kind", ["novel", "screenplay"])
    def test_valid_source_kind_passes(self, tmp_path, kind):
        result = self._validate(tmp_path, self._payload(kind, kind))
        assert result.valid, result.errors

    @pytest.mark.parametrize(("file_kind", "episode_kind"), [("screen_play", None), (None, "screen_play")])
    def test_invalid_source_kind_rejected(self, tmp_path, file_kind, episode_kind):
        result = self._validate(tmp_path, self._payload(file_kind, episode_kind))
        assert not result.valid
        assert any("source_kind" in e for e in result.errors)

    def test_generic_speaker_in_drama_dialogue_passes_validation(self, tmp_path):
        """A generic speaker (unregistered character) only goes into dialogue, not characters_in_scene -> validation passes.

        The validator only requires characters_in_scene members to be registered characters and does not constrain
        dialogue.speaker; extras' dialogue lines extracted from a screenplay (speaker=Old Man A) must pass validation
        without being force-registered.
        """
        project_dir = tmp_path / "projects" / "demo"
        payload = self._payload("screenplay")
        _write_json(project_dir / "project.json", payload)
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "第一集",
                "content_mode": "drama",
                "scenes": [
                    {
                        "scene_id": "E1S01",
                        "duration_seconds": 8,
                        "characters_in_scene": ["姜月茴"],
                        "scenes": ["古宅"],
                        "props": ["玉佩"],
                        "image_prompt": "img",
                        "video_prompt": {
                            "action": "转身",
                            "camera_motion": "Static",
                            "ambiance_audio": "风声",
                            # A generic extra speaker is not in characters and is still valid
                            "dialogue": [{"speaker": "老人甲", "line": "天黑了，快回家。"}],
                        },
                        "voiceover": ["多年以后，她仍记得那个夜晚。"],
                    }
                ],
            },
        )
        result = validate_episode("demo", "episode_1.json", projects_dir=str(tmp_path / "projects"))
        assert result.valid, result.errors


def _episode_for_kind(kind: str, items: object) -> tuple[dict, dict]:
    """Build (project, episode) for a skeleton kind: the episode's skeleton array key is set to the given items (may be
    invalid values).
    """
    array_key, content_mode, gen_mode = {
        "segments": ("segments", "narration", None),
        "scenes": ("scenes", "drama", None),
        "shots": ("shots", "ad", None),
        "video_units": ("video_units", "narration", "reference_video"),
    }[kind]
    project = _ad_project_payload() if content_mode == "ad" else _project_payload(content_mode)
    episode: dict = {"episode": 1, "title": "第一集", "content_mode": content_mode, array_key: items}
    if gen_mode:
        project["generation_mode"] = gen_mode
        episode["generation_mode"] = gen_mode
    return project, episode


class TestSkeletonEntryTypeGuards:
    """The validation loops of all four skeletons, on non-dict entries / a non-list skeleton field: record an error,
    valid=False, no exception.
    """

    def _validate(self, tmp_path, project: dict, episode: dict):
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", project)
        _write_json(project_dir / "scripts" / "episode_1.json", episode)
        return DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

    @pytest.mark.parametrize(
        ("kind", "array_key"),
        [
            ("segments", "segments"),
            ("scenes", "scenes"),
            ("shots", "shots"),
            ("video_units", "video_units"),
        ],
    )
    def test_non_dict_entry_reported_not_crash(self, tmp_path, kind, array_key):
        # Skeleton array contains a non-dict entry (string): record "wrong entry type" and continue, valid=False, no exception
        project, episode = _episode_for_kind(kind, ["不是对象", {}])
        result = self._validate(tmp_path, project, episode)
        assert not result.valid
        assert any(f"{array_key}[0]" in error for error in result.errors), result.errors

    @pytest.mark.parametrize(
        ("kind", "array_key"),
        [
            ("segments", "segments"),
            ("scenes", "scenes"),
            ("shots", "shots"),
            ("video_units", "video_units"),
        ],
    )
    def test_non_list_skeleton_field_reported_not_crash(self, tmp_path, kind, array_key):
        # The skeleton array field itself is not a list (dict): record "must be an array", valid=False, no exception
        project, episode = _episode_for_kind(kind, {"E1S01": {}})
        result = self._validate(tmp_path, project, episode)
        assert not result.valid
        assert any(array_key in error and "数组" in error for error in result.errors), result.errors


class TestRouteSkeletonMismatchValidation:
    """Existing mismatched scripts (mixed episodes that once had an episode-level generation mode override): report a
    structural conclusion + re-split guidance, not field-by-field missing reports.
    """

    def test_unit_script_under_storyboard_route_is_rejected(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload())
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {"episode": 1, "title": "第一集", "content_mode": "narration", "video_units": []},
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        assert not result.valid
        assert any("骨架" in error and "重新拆分" in error for error in result.errors), result.errors
        # Report only the generation mode mismatch conclusion, without stacking downstream noise like "missing segments".
        assert len(result.errors) == 1, result.errors

    def test_storyboard_script_under_reference_route_is_rejected(self, tmp_path):
        payload = _project_payload()
        payload["generation_mode"] = "reference_video"
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", payload)
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {"episode": 1, "title": "第一集", "content_mode": "narration", "segments": []},
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        assert not result.valid
        assert any("generate_script_plan" in error for error in result.errors), result.errors

    def test_reference_route_script_with_residual_segments_is_not_a_mismatch(self, tmp_path):
        """A reference-to-video script with a leftover shot array is not a mismatch: with video_units present it is validated
        as units, and import is not blocked.
        """
        payload = _project_payload()
        payload["generation_mode"] = "reference_video"
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", payload)
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "第一集",
                "content_mode": "narration",
                "video_units": [],
                "segments": [{"segment_id": "E1S1"}],
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        assert not any("骨架" in error for error in result.errors), result.errors

    def test_residual_route_stamp_is_ignored(self, tmp_path):
        """A leftover generation_mode stamp in existing scripts is an unknown field: it does not take part in the decision
        and does not fail validation.
        """
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload())
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "第一集",
                "content_mode": "narration",
                "generation_mode": "reference_video",
                "segments": [],
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        # Still validated as a segments skeleton (an empty array has its own error), not judged a mismatch because of the
        # leftover stamp.
        assert not any("骨架" in error for error in result.errors), result.errors


class TestInvalidContentModeEpisodeValidation:
    """content_mode present but invalid (legacy/dirty data): resolve_declared_kind fails loud with ValueError here, but
    the episode-level validation contract is to report dirty data as structured errors without letting the exception
    propagate.
    """

    def test_validate_episode_reports_structured_error_not_crash(self, tmp_path):
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload("bogus_legacy"))
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {"episode": 1, "title": "第一集", "segments": []},
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        assert not result.valid
        assert any("content_mode" in error for error in result.errors), result.errors

    def test_validate_project_tree_reports_structured_error_not_crash(self, tmp_path):
        payload = _project_payload("bogus_legacy")
        payload["episodes"] = [{"episode": 1, "title": "x", "script_file": "scripts/episode_1.json"}]
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", payload)
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {"episode": 1, "title": "第一集", "segments": []},
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_project_tree(project_dir)

        assert not result.valid
        assert any("content_mode" in error for error in result.errors), result.errors

    def test_episode_level_invalid_content_mode_also_reported(self, tmp_path):
        # Project-level content_mode is valid, but the episode's own declared content_mode is invalid (overriding the
        # project value): also a structured error, no exception.
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload("narration"))
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {"episode": 1, "title": "第一集", "content_mode": "bogus_legacy", "segments": []},
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        assert not result.valid
        assert any("content_mode" in error for error in result.errors), result.errors

    def test_missing_episode_content_mode_still_falls_back_to_project_value(self, tmp_path):
        # Regression guard: when episode-level content_mode is entirely missing it should still fall back to the project
        # value / "narration", without hitting the error branch added by this change.
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload("narration"))
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "第一集",
                "segments": [
                    {
                        "segment_id": "E1S01",
                        "novel_text": "原文",
                        "characters_in_segment": ["姜月茴"],
                        "scenes": ["古宅"],
                        "props": ["玉佩"],
                        "image_prompt": "img",
                        "video_prompt": "vid",
                        "duration_seconds": 3,
                    }
                ],
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        assert result.valid, result.errors


# Skeleton kind -> the (content_mode, generation_mode) that triggers it, i.e. the inverse of resolve_declared_kind.
_KIND_TO_MODES = {
    "segments": ("narration", None),
    "scenes": ("drama", None),
    "shots": ("ad", None),
    "video_units": ("narration", "reference_video"),
}
# Skeleton kind -> the validator method name that skeleton should reach.
_KIND_TO_VALIDATOR = {
    "segments": "_validate_segments",
    "scenes": "_validate_scenes",
    "shots": "_validate_shots",
    "video_units": "_validate_reference_video_script",
}


class TestDataValidatorSkeletonExhaustiveness:
    """Exhaustiveness assertion: the skeleton -> validator dispatch of _validate_episode_payload covers all keys of
    SKELETONS.

    When a fifth skeleton is added to SKELETONS (+ the canonical resolution mapping), the dispatch else branch fails
    loud and this test goes red for each.
    """

    @pytest.mark.parametrize("kind", list(_KIND_TO_MODES))
    def test_episode_dispatch_covers_every_skeleton_kind(self, kind, tmp_path, monkeypatch):
        from lib.script.script_skeleton import SKELETONS

        # Iterate all SKELETONS keys: adding a fifth skeleton without registering it in the mapping below goes red with
        # KeyError.
        assert set(_KIND_TO_MODES) == set(SKELETONS)
        assert set(_KIND_TO_VALIDATOR) == set(SKELETONS)

        content_mode, gen_mode = _KIND_TO_MODES[kind]
        called: list[str] = []
        spied = (*_KIND_TO_VALIDATOR.values(), "_warn_ad_target_duration_drift")
        for name in spied:
            monkeypatch.setattr(DataValidator, name, lambda *a, _n=name, **k: called.append(_n))

        project = {"content_mode": content_mode, "products": {}}
        # Scripts carry no generation mode marker; lay out the skeleton array per kind, or the generation mode gate rejects
        # it as a mismatch first.
        episode = {"episode": 1, "title": "第一集", "content_mode": content_mode, kind: []}
        if gen_mode:
            project["generation_mode"] = gen_mode

        validator = DataValidator(projects_dir=str(tmp_path / "projects"))
        validator._validate_episode_payload(tmp_path, project, episode, [], [])

        assert _KIND_TO_VALIDATOR[kind] in called

    def test_narration_data_in_scenes_key_is_validated_as_scenes(self, tmp_path, monkeypatch):
        """After the gate lets through a historical in-family shape (narration data under the scenes key), validate it by the
        script's actual skeleton.

        Dispatching by the declared segments would read a nonexistent array, and none of the data in scenes would be
        validated.
        """
        called: list[str] = []
        for name in _KIND_TO_VALIDATOR.values():
            monkeypatch.setattr(DataValidator, name, lambda *a, _n=name, **k: called.append(_n))

        project = {"content_mode": "narration", "products": {}}
        episode = {"episode": 1, "title": "第一集", "content_mode": "narration", "scenes": []}

        validator = DataValidator(projects_dir=str(tmp_path / "projects"))
        validator._validate_episode_payload(tmp_path, project, episode, [], [])

        assert called == ["_validate_scenes"]


class TestCharacterDerivativesStructure:
    """Structure validation of the derivative table: both fields are consumed as text downstream, so non-strings must be
    rejected before writing to disk.
    """

    @staticmethod
    def _keys(derivatives: object) -> list[str]:
        project = _project_payload()
        project["characters"]["姜月茴"]["derivatives"] = derivatives
        result = DataValidator("/tmp").validate_project_payload(project)
        return [message.key for message in result.error_messages]

    def test_well_formed_table_passes(self):
        assert self._keys({"战斗装": {"description": "换上黑色重甲", "character_sheet": ""}}) == []

    def test_empty_and_missing_tables_pass(self):
        assert self._keys({}) == []
        assert DataValidator("/tmp").validate_project_payload(_project_payload()).error_messages == []

    def test_non_object_table_rejected(self):
        assert self._keys("dirty") == ["val_asset_field_must_be_object"]

    def test_non_object_table_reaches_the_asset_definition_subset(self):
        """Derivative table structural errors must carry the ``val_asset_`` prefix, or the asset subset validation would
        judge the dirty shape valid.
        """
        project = _project_payload()
        project["characters"]["姜月茴"]["derivatives"] = "dirty"
        result = DataValidator("/tmp").validate_asset_definitions(project)
        assert not result.valid
        assert [message.key for message in result.error_messages] == ["val_asset_field_must_be_object"]

    def test_non_object_derivative_rejected(self):
        assert self._keys({"战斗装": "dirty"}) == ["val_asset_format_object"]

    @pytest.mark.parametrize("derivative", [{"description": 3}, {"character_sheet": ["a.png"]}])
    def test_non_string_derivative_fields_rejected(self, derivative):
        assert self._keys({"战斗装": derivative}) == ["val_asset_field_must_be_string"]

    def test_derivative_error_names_the_reference_form(self):
        project = _project_payload()
        project["characters"]["姜月茴"]["derivatives"] = {"战斗装": {"description": 3}}
        errors = DataValidator("/tmp").validate_project_payload(project).errors
        assert "姜月茴/战斗装" in errors[0]

    def test_types_without_the_capability_ignore_the_field(self):
        project = _project_payload()
        project["scenes"]["古宅"]["derivatives"] = "dirty"
        assert DataValidator("/tmp").validate_project_payload(project).error_messages == []


class TestAssetDescription:
    """The asset description is only an input for generating the asset sheet: when present it must be a string; empty
    string and absence are both valid.
    """

    _BUCKETS = ("characters", "scenes", "props", "products")

    @staticmethod
    def _payload_with(bucket: str, entry: dict) -> dict:
        project = _project_payload()
        project["products"] = {"保温杯": {"description": "不锈钢保温杯"}}
        project[bucket] = {"无描述资产": entry}
        return project

    @pytest.mark.parametrize("bucket", _BUCKETS)
    @pytest.mark.parametrize("entry", [{"description": ""}, {}], ids=["empty", "absent"])
    def test_empty_or_absent_description_passes(self, bucket, entry):
        project = self._payload_with(bucket, entry)

        result = DataValidator("/tmp").validate_asset_definitions(project)

        assert result.valid
        assert result.error_messages == []

    @pytest.mark.parametrize("bucket", _BUCKETS)
    @pytest.mark.parametrize("description", [None, 3, {"text": "x"}, ["x"]])
    def test_non_string_description_rejected(self, bucket, description):
        project = self._payload_with(bucket, {"description": description})

        result = DataValidator("/tmp").validate_asset_definitions(project)

        assert not result.valid
        assert [message.key for message in result.error_messages] == ["val_asset_field_must_be_string"]
        assert "无描述资产" in result.errors[0]
        assert "description" in result.errors[0]


class TestPendingPromptValidation:
    def test_pending_prompts_are_not_reported_as_missing(self, tmp_path):
        """Entries written by mechanical conversion have image_prompt / video_prompt as None: that is the pending state, and
        validation does not error.
        """
        project_dir = tmp_path / "projects" / "demo"
        _write_json(project_dir / "project.json", _project_payload())
        _write_json(
            project_dir / "scripts" / "episode_1.json",
            {
                "episode": 1,
                "title": "第一集",
                "content_mode": "narration",
                "segments": [
                    {
                        "segment_id": "E1S01",
                        "duration_seconds": 5,
                        "novel_text": "他推开门。",
                        "characters_in_segment": [],
                        "scenes": [],
                        "props": [],
                        "image_prompt": None,
                        "video_prompt": None,
                    }
                ],
            },
        )

        result = DataValidator(projects_dir=str(tmp_path / "projects")).validate_episode("demo", "episode_1.json")

        assert not any("image_prompt" in error or "video_prompt" in error for error in result.errors)
