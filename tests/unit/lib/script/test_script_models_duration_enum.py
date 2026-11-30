"""Hard enum constraint on duration_seconds: script generation pins every shot duration within the video
model's supported_durations.

The script generator sends supported_durations as the enum of response_schema, so the LLM structured
output layer is pinned, and model_validate enforces membership; rather than relying only on soft prompt
text + a late failure at the execution layer.
"""

import pytest
from pydantic import BaseModel, ValidationError

from lib.script.script_models import build_episode_script_model


def _duration_enum(model: type[BaseModel]) -> list[int] | None:
    """Take the duration_seconds enum from the $defs of the model's JSON schema (None if absent)."""
    schema = model.model_json_schema()
    for definition in schema.get("$defs", {}).values():
        props = definition.get("properties", {})
        if "duration_seconds" in props:
            return props["duration_seconds"].get("enum")
    return None


def _duration_field_schema(model: type[BaseModel]) -> dict:
    schema = model.model_json_schema()
    for definition in schema.get("$defs", {}).values():
        props = definition.get("properties", {})
        if "duration_seconds" in props:
            return props["duration_seconds"]
    raise AssertionError("未在 $defs 中找到 duration_seconds 字段")


class TestBuildEpisodeScriptModel:
    def test_narration_duration_rendered_as_enum(self):
        model = build_episode_script_model("narration", [4, 6, 8])
        assert _duration_enum(model) == [4, 6, 8]

    def test_drama_duration_rendered_as_enum(self):
        model = build_episode_script_model("drama", [4, 6, 8])
        assert _duration_enum(model) == [4, 6, 8]

    def test_ad_duration_rendered_as_enum(self):
        model = build_episode_script_model("ad", [4, 6, 8])
        assert _duration_enum(model) == [4, 6, 8]

    def test_enum_replaces_open_range(self):
        """The constrained schema should no longer carry the original ge/le range (minimum/maximum)."""
        field_schema = _duration_field_schema(build_episode_script_model("narration", [4, 6, 8]))
        assert "minimum" not in field_schema
        assert "maximum" not in field_schema

    def test_durations_deduped_and_sorted(self):
        model = build_episode_script_model("narration", [8, 4, 6, 4])
        assert _duration_enum(model) == [4, 6, 8]

    def test_single_value_uses_const(self):
        field_schema = _duration_field_schema(build_episode_script_model("narration", [8]))
        assert field_schema.get("const") == 8 or field_schema.get("enum") == [8]

    def test_empty_supported_durations_raises(self):
        with pytest.raises(ValueError, match=r"supported_durations is empty"):
            build_episode_script_model("narration", [])


class TestConstrainedValidation:
    def _narration_payload(self, duration: int) -> dict:
        return {
            "title": "第一集",
            "segments": [
                {
                    "segment_id": "E1S01",
                    "duration_seconds": duration,
                    "segment_break": False,
                    "novel_text": "原文",
                    "characters_in_segment": ["甲"],
                    "image_prompt": {
                        "scene": "场景",
                        "composition": {"shot_type": "Medium Shot", "lighting": "暖光", "ambiance": "薄雾"},
                    },
                    "video_prompt": {
                        "action": "转身",
                        "camera_motion": "Static",
                        "ambiance_audio": "风声",
                        "dialogue": [],
                    },
                }
            ],
        }

    def test_in_set_duration_accepted(self):
        model = build_episode_script_model("narration", [4, 6, 8])
        validated = model.model_validate(self._narration_payload(6))
        assert validated.segments[0].duration_seconds == 6

    def test_out_of_set_duration_rejected(self):
        """5 is inside the [1,60] range but not a member of supported_durations; the old ge/le constraint
        would let it through, the enum constraint must refuse it.
        """
        model = build_episode_script_model("narration", [4, 6, 8])
        with pytest.raises(ValidationError):
            model.model_validate(self._narration_payload(5))

    def test_digit_string_duration_coerced_to_int(self):
        """The enum of the Gemini responseSchema channel only supports strings, so the duration enum is
        turned into a string enum at the wire layer, and under constrained decoding the model outputs
        "6"; the parse/recheck side mechanically converts it back to int and hits the Literal.
        """
        model = build_episode_script_model("narration", [4, 6, 8])
        payload = self._narration_payload(6)
        payload["segments"][0]["duration_seconds"] = "6"
        validated = model.model_validate(payload)
        assert validated.segments[0].duration_seconds == 6

    def test_out_of_set_digit_string_rejected(self):
        """The conversion only restores the type and does not relax the membership constraint: the string
        "5" is still refused by the enum after conversion.
        """
        model = build_episode_script_model("narration", [4, 6, 8])
        payload = self._narration_payload(6)
        payload["segments"][0]["duration_seconds"] = "5"
        with pytest.raises(ValidationError):
            model.model_validate(payload)

    def test_non_digit_string_rejected(self):
        model = build_episode_script_model("narration", [4, 6, 8])
        payload = self._narration_payload(6)
        payload["segments"][0]["duration_seconds"] = "six"
        with pytest.raises(ValidationError):
            model.model_validate(payload)

    def test_drama_out_of_set_duration_rejected(self):
        model = build_episode_script_model("drama", [4, 6, 8])
        payload = {
            "title": "第一集",
            "scenes": [
                {
                    "scene_id": "E1S01",
                    "duration_seconds": 7,
                    "segment_break": False,
                    "characters_in_scene": ["甲"],
                    "image_prompt": {
                        "scene": "场景",
                        "composition": {"shot_type": "Medium Shot", "lighting": "暖光", "ambiance": "薄雾"},
                    },
                    "video_prompt": {
                        "action": "转身",
                        "camera_motion": "Static",
                        "ambiance_audio": "风声",
                        "dialogue": [],
                    },
                }
            ],
        }
        with pytest.raises(ValidationError):
            model.model_validate(payload)

    def test_ad_out_of_set_duration_rejected(self):
        """When ad takes the storyboard path it is also hard-enumerated by supported_durations, without
        falling into the drama shape.
        """
        model = build_episode_script_model("ad", [4, 6, 8])
        payload = {
            "title": "短片",
            "shots": [
                {
                    "shot_id": "E1S01",
                    "section": "hook",
                    "duration_seconds": 5,
                    "voiceover_text": "口播",
                    "image_prompt": {
                        "scene": "场景",
                        "composition": {"shot_type": "Medium Shot", "lighting": "暖光", "ambiance": "薄雾"},
                    },
                    "video_prompt": {
                        "action": "转身",
                        "camera_motion": "Static",
                        "ambiance_audio": "风声",
                        "dialogue": [],
                    },
                }
            ],
        }
        with pytest.raises(ValidationError):
            model.model_validate(payload)
        payload["shots"][0]["duration_seconds"] = 6
        validated = model.model_validate(payload)
        assert validated.shots[0].duration_seconds == 6


class TestReferenceUnitsScriptPlanModel:
    """build_reference_units_script_plan_model: flat output + hard enum constraint on unit duration."""

    def _model(self):
        from lib.script.script_models import build_reference_units_script_plan_model

        return build_reference_units_script_plan_model([4, 6, 8])

    def _unit(self, **overrides) -> dict:
        unit = {"duration_seconds": 6, "source_text": "他起身。", "text": "镜头1：@[甲] 起身"}
        unit.update(overrides)
        return unit

    def test_flat_shape_with_duration_enum(self):
        schema = self._model().model_json_schema()
        unit_def = next(d for d in schema.get("$defs", {}).values() if "text" in d.get("properties", {}))
        assert unit_def["properties"]["duration_seconds"]["enum"] == [4, 6, 8]
        assert set(unit_def["properties"]) == {"duration_seconds", "source_text", "text"}

    def test_member_duration_accepted(self):
        draft = self._model().model_validate({"units": [self._unit()]})
        assert draft.model_dump()["units"][0]["duration_seconds"] == 6

    def test_out_of_set_duration_rejected(self):
        with pytest.raises(ValidationError):
            self._model().model_validate({"units": [self._unit(duration_seconds=5)]})

    def test_empty_units_rejected(self):
        with pytest.raises(ValidationError):
            self._model().model_validate({"units": []})

    def test_blank_required_text_rejected(self):
        with pytest.raises(ValidationError):
            self._model().model_validate({"units": [self._unit(text="")]})
        with pytest.raises(ValidationError):
            self._model().model_validate({"units": [self._unit(source_text="")]})
