import asyncio
import json
import logging
import re
import threading
from pathlib import Path
from typing import cast

import pytest

from lib.artifacts.artifact_activation import activate_artifact_target_state
from lib.config.resolver import ConfigResolver
from lib.generation.video_request_facts import (
    ENDPOINT_FIXED_PLANNING_DURATIONS,
    VideoRequestFacts,
    VideoRequestFactsError,
    VideoRequestFactsFailure,
)
from lib.project.project_migrations import CURRENT_SCHEMA_VERSION
from lib.script.prompt_authoring_scope import select_prompt_authoring
from lib.script.script_generator import AdScriptRejected, PlanningVideoFacts, PromptAuthoringTargets, ScriptGenerator
from lib.script.script_review import content_fingerprint, script_plan_path
from lib.speech.speech_composition import SpeechAdmissionError
from tests.factories import make_video_request_facts
from tests.fakes import FakeConfigResolver
from tests.speech_contract_cases import SPEECH_CONTRACT_CASES, SpeechContractCase


def _write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_json(path: Path, payload: dict):
    _write(path, json.dumps(payload, ensure_ascii=False, indent=2))


def _write_project_json(project_path: Path, payload: dict) -> None:
    """Write a production-shaped project.json.

    ProjectManager always writes schema_version and generation_mode when creating a project, and the episode ledger
    is bound before the script is written; a project missing either does not exist in production, and both the
    artifact manifest and typed bases reject it on that basis.
    """
    _write_json(
        project_path / "project.json",
        {
            "schema_version": CURRENT_SCHEMA_VERSION,
            "generation_mode": "storyboard",
            "episodes": [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
            **payload,
        },
    )


def _activate_project_artifacts(project_path: Path, episode: int = 1) -> None:
    """After filling in the episode's provenance inputs, do a full artifact activation on the project.

    The artifact manifest is the only rule for reading generated artifacts: being on disk does not mean registered,
    and an unregistered script_plan cannot enter a paid call. ``episode`` only decides which episode's
    ``source/episode_{episode}.txt`` is filled in; the registration scope is the whole project.
    """
    source = project_path / "source" / f"episode_{episode}.txt"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("原文", encoding="utf-8")
    activate_artifact_target_state(project_path, bump_schema=False)


def _valid_narration_response() -> dict:
    return {
        "episode": 1,
        "title": "第一集",
        "content_mode": "narration",
        "duration_seconds": 4,
        "summary": "摘要",
        "novel": {"title": "小说", "chapter": "1"},
        "segments": [
            {
                "segment_id": "E1S01",
                "duration_seconds": 4,
                "segment_break": False,
                "novel_text": "原文",
                "characters_in_segment": ["姜月茴"],
                "image_prompt": {
                    "scene": "场景",
                    "composition": {
                        "shot_type": "Medium Shot",
                        "lighting": "暖光",
                        "ambiance": "薄雾",
                    },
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


def _write_drama_ledger_project(project_path: Path, episodes: list[dict], characters: dict | None = None) -> None:
    """Write the project.json of a minimal drama project with an episode ledger entry."""
    _write_project_json(
        project_path,
        {
            "title": "项目",
            "content_mode": "drama",
            "overview": {},
            "characters": characters or {},
            "style": "古风",
            "style_description": "cinematic",
            "episodes": episodes,
        },
    )


def _drama_project(tmp_path):
    """Build a minimal drama project and return its path; duration options come from video request facts, independent
    of project fields.
    """
    project_path = tmp_path / "projects" / "demo"
    _write_drama_ledger_project(
        project_path,
        [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
    )
    return project_path


def _drama_script_plan_content() -> dict:
    """Structured drama script_plan content: includes utterances + source_text + scene_description (visual adaptation)."""
    return {
        "title": "第一集",
        "scenes": [
            {
                "scene_id": "E1S01",
                "duration_seconds": 8,
                "segment_break": False,
                "characters_in_scene": ["姜月茴"],
                "scenes": [],
                "props": [],
                "scene_description": "姜月茴立于庭院，目光沉静，晨光斜照。",
                "utterances": [{"kind": "dialogue", "speaker": "姜月茴", "text": "你来了。"}],
                "source_text": "姜月茴缓步走进庭院，抬眼望来。",
            }
        ],
    }


def _drama_visual_response() -> dict:
    """Drama prompt_authoring visual layer response: only scene_id + image_prompt + video_prompt (no dialogue)."""
    return {
        "scenes": [
            {
                "scene_id": "E1S01",
                "image_prompt": {
                    "scene": "场景",
                    "composition": {"shot_type": "Medium Shot", "lighting": "暖光", "ambiance": "薄雾"},
                },
                "video_prompt": {"action": "转身", "camera_motion": "Static", "ambiance_audio": "风声"},
            }
        ],
    }


class _FakeTextBackend:
    def __init__(self, response_text: str = "{}"):
        self._response_text = response_text
        self.last_request = None

    @property
    def name(self):
        return "fake"

    @property
    def model(self):
        return "fake-model"

    @property
    def capabilities(self):
        return set()

    async def generate(self, request):
        self.last_request = request
        from lib.backends.text_backends.base import TextGenerationResult

        return TextGenerationResult(text=self._response_text, provider="fake", model="fake-model")


class _FakeTextGenerator:
    """Fake TextGenerator wrapping _FakeTextBackend."""

    def __init__(self, response_text: str = "{}"):
        self.backend = _FakeTextBackend(response_text)
        self.model = self.backend.model

    async def generate(self, request, project_name=None):
        return await self.backend.generate(request)


class TestScriptGenerator:
    @pytest.fixture(autouse=True)
    def _fixed_tier_facts(self, video_request_facts) -> None:
        """Cases in this class do not care about the duration option branch: video request facts fix the three options
        4/6/8. Cases that need narrower options override the facts in place.
        """

    async def test_build_prompt_renders_pending_formal_segments(self, tmp_path):
        """build_prompt is usable without a client (dry-run mode): narration renders the content fields of pending shots in
        the final script.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_project_json(
            project_path,
            {
                "title": "项目",
                "content_mode": "narration",
                "overview": {"synopsis": "概述"},
                "characters": {"姜月茴": {}},
                "clues": {"玉佩": {}},
                "style": "古风",
                "style_description": "cinematic",
            },
        )
        _write_script_plan_json(project_path, 1, [_script_plan_seg("E1S01", "第一段原文，逐字保留。", duration=4)])
        await _materialized_script(project_path)

        generator = ScriptGenerator(project_path, config_resolver=_resolver())
        prompt = await generator.build_prompt(1)

        assert "E1S01" in prompt
        assert "第一段原文，逐字保留。" in prompt
        assert "姜月茴" in prompt

    async def test_build_prompt_appends_user_instructions(self, tmp_path):
        """instructions are appended to the end of the prompt as a neutral "instructions" section; without them there is no
        such section.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_project_json(
            project_path,
            {
                "title": "项目",
                "content_mode": "narration",
                "overview": {"synopsis": "概述"},
                "characters": {"姜月茴": {}},
                "style": "古风",
                "style_description": "cinematic",
            },
        )
        _write_script_plan_json(project_path, 1, [_script_plan_seg("E1S01", "第一段原文，逐字保留。", duration=4)])
        await _materialized_script(project_path)

        generator = ScriptGenerator(project_path, config_resolver=_resolver())

        plain = await generator.build_prompt(1)
        assert "# 附加指令" not in plain

        prompt = await generator.build_prompt(1, instructions="多给人物面部特写")
        assert prompt.endswith("# 附加指令\n多给人物面部特写")

    async def test_narration_prompt_authoring_build_prompt_uses_project_source_language(self, tmp_path):
        """The output language of the narration prompt_authoring (visual layer) prompt must come from the project's
        source_language (same rule as drama); non-Chinese projects must not fall back to Chinese.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_project_json(
            project_path,
            {
                "title": "项目",
                "content_mode": "narration",
                "overview": {"synopsis": "概述"},
                "characters": {"姜月茴": {}},
                "style": "古风",
                "style_description": "cinematic",
                "source_language": "English",
            },
        )
        _write_script_plan_json(project_path, 1, [_script_plan_seg("E1S01", "verbatim source line.", duration=4)])
        await _materialized_script(project_path)

        generator = ScriptGenerator(project_path, config_resolver=_resolver())
        prompt = await generator.build_prompt(1)

        # Output language locked to the project's source_language, not falling back to default Chinese
        assert "所有字符串值必须使用 English" in prompt
        assert "所有字符串值必须使用 中文" not in prompt

    async def test_load_script_plan_drama_missing_raises_without_fallback(self, tmp_path):
        """A drama episode missing script_plan_normalized_script.json errors explicitly; it must not degrade to reading the
        narration split table.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_project_json(
            project_path,
            {
                "title": "项目",
                "content_mode": "drama",
                "overview": {},
                "characters": {},
                "clues": {},
            },
        )
        _write(project_path / "drafts" / "episode_1" / "script_plan_segments.md", "其他模式中间文件")

        generator = ScriptGenerator(project_path)
        with pytest.raises(FileNotFoundError, match=re.escape("script_plan_normalized_script.json")):
            generator._load_script_plan(1)

    async def test_load_drama_script_plan_content_rejects_non_dict_top_level(self, tmp_path):
        """Drama script_plan top level not an object (e.g. a JSON array) -> ValueError, not silently treated as an empty
        script.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_drama_ledger_project(
            project_path,
            [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
        )
        _write(project_path / "drafts" / "episode_1" / "script_plan_normalized_script.json", "[]")
        _activate_project_artifacts(project_path)
        generator = ScriptGenerator(project_path)
        with pytest.raises(ValueError, match="top level must be an object"):
            generator._load_drama_script_plan_content(1)

    async def test_load_drama_script_plan_content_rejects_non_list_scenes(self, tmp_path):
        """Drama script_plan scenes not a list (e.g. an object) -> ValueError fail-fast, not continued as an empty script."""
        project_path = tmp_path / "projects" / "demo"
        _write_drama_ledger_project(
            project_path,
            [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
        )
        _write_drama_script_plan_json(
            project_path,
            1,
            {"title": "第一集", "scenes": {}},
        )
        generator = ScriptGenerator(project_path)
        with pytest.raises(ValueError, match="scenes must be a non-empty"):
            generator._load_drama_script_plan_content(1)

    async def test_load_drama_script_plan_content_rejects_empty_scenes(self, tmp_path):
        """Drama script_plan scenes an empty list -> ValueError fail-fast (an empty script is not a valid script_plan
        artifact; avoids writing scenes=[]).
        """
        project_path = tmp_path / "projects" / "demo"
        _write_drama_ledger_project(
            project_path,
            [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
        )
        _write_drama_script_plan_json(
            project_path,
            1,
            {"title": "第一集", "scenes": []},
        )
        generator = ScriptGenerator(project_path)
        with pytest.raises(ValueError, match="scenes must be a non-empty"):
            generator._load_drama_script_plan_content(1)

    async def test_load_drama_script_plan_content_rejects_non_dict_scene_item(self, tmp_path):
        """Drama script_plan scenes list contains non-object items (number / string) -> ValueError, rather than blowing up
        later at the render/merge stage.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_drama_ledger_project(
            project_path,
            [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
        )
        _write_drama_script_plan_json(
            project_path,
            1,
            {"title": "第一集", "scenes": [{"scene_id": "E1S01"}, 42]},
        )
        generator = ScriptGenerator(project_path)
        with pytest.raises(ValueError, match="must be a shot object"):
            generator._load_drama_script_plan_content(1)

    async def test_load_drama_script_plan_content_rejects_empty_scene_id(self, tmp_path):
        """Drama script_plan shot with empty / missing scene_id -> ValueError fail-fast (otherwise only exposed at the merge
        stage).
        """
        project_path = tmp_path / "projects" / "demo"
        _write_drama_ledger_project(
            project_path,
            [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
        )
        _write_drama_script_plan_json(
            project_path,
            1,
            {"title": "第一集", "scenes": [{"scene_id": ""}]},
        )
        generator = ScriptGenerator(project_path)
        with pytest.raises(ValueError, match="scene_id must be a non-empty string"):
            generator._load_drama_script_plan_content(1)

    async def test_load_drama_script_plan_content_rejects_rewritten_scene_id_collision(self, tmp_path):
        """Original scene_ids distinct but colliding after rewriting the episode prefix (E1S02_1 and E2S02_1 both become
        E2S02_1 in ep2) -> fail-loud, avoiding collisions of downstream artifact file names / asset keys (same rule as
        _load_narration_script_plan).
        """
        project_path = tmp_path / "projects" / "demo"
        _write_drama_ledger_project(
            project_path,
            [{"episode": 2, "title": "第二集", "script_file": "scripts/episode_2.json"}],
        )
        _write_drama_script_plan_json(
            project_path,
            2,
            {"title": "第二集", "scenes": [{"scene_id": "E1S02_1"}, {"scene_id": "E2S02_1"}]},
        )
        generator = ScriptGenerator(project_path)
        with pytest.raises(ValueError, match="duplicates after rewriting to episode=2"):
            generator._load_drama_script_plan_content(2)

    async def test_drama_prompt_authoring_rejects_script_plan_duration_out_of_constrained_set(
        self, tmp_path, set_video_request_facts
    ):
        """script_plan split under loose duration options, facts narrowed to only 8 seconds, then prompt_authoring runs ->
        out-of-range durations fail loud.

        prompt_authoring passes script_plan durations through unchanged, and the static check before writing only
        requires positive integers; without this check out-of-range values would be stored in the script all the way
        until video enqueueing rejects them. Symmetric with the script_plan read-back checks of narration /
        reference_video.
        """
        set_video_request_facts(make_video_request_facts(supported_durations=(4, 6, 8), allowed_durations=(8,)))
        project_path = _drama_project(tmp_path)

        content = _drama_script_plan_content()
        content["scenes"][0]["duration_seconds"] = 4
        generator = ScriptGenerator(project_path)
        with pytest.raises(ValueError, match="script_plan has invalid fixed shot durations"):
            await generator._assert_drama_script_plan_durations(content["scenes"])

    @pytest.mark.parametrize(
        "raw",
        ["4", 4.0],
        ids=["numeric-string", "integral-float"],
    )
    async def test_drama_prompt_authoring_rejects_out_of_range_duration_in_coercible_form(
        self, tmp_path, set_video_request_facts, raw
    ):
        """Hand-edited `"4"` / `4.0` are also blocked: the final schema normalizes them to 4 when writing, so they must not
        bypass the check.

        A check by `isinstance(..., int)` would skip these two forms entirely, opening a bypass for out-of-range values.
        """
        set_video_request_facts(make_video_request_facts(supported_durations=(4, 6, 8), allowed_durations=(8,)))
        project_path = _drama_project(tmp_path)

        content = _drama_script_plan_content()
        content["scenes"][0]["duration_seconds"] = raw
        generator = ScriptGenerator(project_path)
        with pytest.raises(ValueError, match="script_plan has invalid fixed shot durations"):
            await generator._assert_drama_script_plan_durations(content["scenes"])

    async def test_drama_prompt_authoring_checks_declared_default_when_duration_absent(
        self, tmp_path, set_video_request_facts
    ):
        """When the duration_seconds key is missing, check against the field's declared default -- not filling it does not
        mean not checking, and the default is exactly what gets written.

        The facts only give 6 seconds (Hailuo 1080p) while DramaSceneContent defaults to 8 seconds, so this scene must be
        blocked.
        """
        set_video_request_facts(
            make_video_request_facts(
                provider_id="minimax",
                model_id="MiniMax-Hailuo-2.3",
                supported_durations=(6, 10),
                allowed_durations=(6,),
            )
        )
        project_path = _drama_project(tmp_path)

        content = _drama_script_plan_content()
        del content["scenes"][0]["duration_seconds"]
        generator = ScriptGenerator(project_path)
        with pytest.raises(ValueError, match="script_plan has invalid fixed shot durations"):
            await generator._assert_drama_script_plan_durations(content["scenes"])

    async def test_drama_prompt_authoring_checks_declared_default_when_duration_null(
        self, tmp_path, set_video_request_facts
    ):
        """Explicit null follows the same rule as a missing key: both are checked against the declared default, no bypass.

        `dict.get`'s default only applies to missing keys; explicit null yields None. Without special-casing, the scene
        would skip the check and only be rejected by Pydantic when writing after prompt_authoring finishes, wasting a full
        script generation call.
        """
        set_video_request_facts(
            make_video_request_facts(
                provider_id="minimax",
                model_id="MiniMax-Hailuo-2.3",
                supported_durations=(6, 10),
                allowed_durations=(6,),
            )
        )
        project_path = _drama_project(tmp_path)

        content = _drama_script_plan_content()
        content["scenes"][0]["duration_seconds"] = None
        generator = ScriptGenerator(project_path)
        with pytest.raises(ValueError, match="script_plan has invalid fixed shot durations"):
            await generator._assert_drama_script_plan_durations(content["scenes"])

    async def test_drama_prompt_authoring_accepts_script_plan_duration_within_constrained_set(
        self, tmp_path, set_video_request_facts
    ):
        """With facts narrowed to only 8 seconds, 8 seconds is still valid -- members of the narrowed set must not be wrongly
        rejected by this check.
        """
        set_video_request_facts(make_video_request_facts(supported_durations=(4, 6, 8), allowed_durations=(8,)))
        project_path = _drama_project(tmp_path)

        generator = ScriptGenerator(project_path)

        assert await generator._assert_drama_script_plan_durations(_drama_script_plan_content()["scenes"]) is None

    async def test_drama_prompt_authoring_build_prompt_renders_formal_scene_content(self, tmp_path):
        """Drama prompt_authoring (visual layer) build_prompt renders the content fields of pending shots in the final script
        into the prompt, asking only for visual fields.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_drama_ledger_project(
            project_path,
            [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
            characters={"姜月茴": {}},
        )
        _write_drama_script_plan_json(project_path, 1, _drama_script_plan_content())
        await _materialized_script(project_path)

        generator = ScriptGenerator(project_path, config_resolver=_resolver())
        prompt = await generator.build_prompt(1)

        # Content fields of the final script are passed through into the prompt: scene_id + visual adaptation + source text
        # + voiced lines (for understanding only)
        assert "E1S01" in prompt
        assert "视觉改编：姜月茴立于庭院，目光沉静，晨光斜照。" in prompt
        assert "姜月茴缓步走进庭院" in prompt
        assert "你来了。" in prompt

    async def test_drama_prompt_authoring_build_prompt_omits_outline(self, tmp_path):
        """The episode outline drives content generation of the script plan; the prompt_authoring visual layer prompt does
        not render the outline section.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_drama_ledger_project(
            project_path,
            [
                {
                    "episode": 1,
                    "title": "初入江湖",
                    "script_file": "scripts/episode_1.json",
                    "hook": "少年坠崖生死未卜",
                    "outline": {"story_beats": ["少年下山"], "next_episode_teaser": "崖底神秘人出手相救"},
                    "ledger_status": "planned",
                },
            ],
            characters={"姜月茴": {}},
        )
        _write_drama_script_plan_json(project_path, 1, _drama_script_plan_content())
        await _materialized_script(project_path)

        generator = ScriptGenerator(project_path, config_resolver=_resolver())
        prompt = await generator.build_prompt(1)

        assert "少年坠崖生死未卜" not in prompt

    async def test_drama_prompt_authoring_build_prompt_uses_project_source_language(self, tmp_path):
        """The output language of the prompt_authoring visual layer prompt must come from the project's source_language;
        non-Chinese projects must not fall back to Chinese.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_drama_ledger_project(
            project_path,
            [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
            characters={"姜月茴": {}},
        )
        # Inject a non-Chinese source_language (source of truth for the generated content language)
        project_json_path = project_path / "project.json"
        payload = json.loads(project_json_path.read_text(encoding="utf-8"))
        payload["source_language"] = "English"
        _write_json(project_json_path, payload)
        _write_drama_script_plan_json(project_path, 1, _drama_script_plan_content())
        await _materialized_script(project_path)

        generator = ScriptGenerator(project_path, config_resolver=_resolver())
        prompt = await generator.build_prompt(1)

        # Output language locked to the project's source_language, not falling back to default Chinese
        assert "所有字符串值必须使用 English" in prompt
        assert "所有字符串值必须使用 中文" not in prompt

    async def test_parse_response_invalid_json_raises(self, tmp_path):
        project_path = tmp_path / "projects" / "demo"
        _write_json(project_path / "project.json", {"title": "项目"})

        generator = ScriptGenerator(project_path)
        with pytest.raises(ValueError, match=r"JSON parse failed"):
            generator._parse_response("not-json", 1)

    async def test_parse_response_validation_error_returns_raw_data(self, tmp_path):
        project_path = tmp_path / "projects" / "demo"
        _write_json(project_path / "project.json", {"title": "项目"})

        generator = ScriptGenerator(project_path)
        parsed = generator._parse_response('{"foo": "bar"}', 1)
        # On validation failure, degrade to returning the raw data; the title fallback (ledger title, empty title stays
        # empty) is injected before validation, so the degraded result carries it too
        assert parsed == {"foo": "bar", "title": ""}

    async def test_generate_writes_script_and_metadata(self, tmp_path):
        """Pending shots get their visual layer and the mark is cleared: content fields kept verbatim, metadata refreshes
        generator and keeps created_at.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_project_json(
            project_path,
            {
                "title": "项目",
                "content_mode": "narration",
                "overview": {},
                "characters": {"姜月茴": {}},
                "clues": {"玉佩": {}},
                "style": "古风",
                "style_description": "cinematic",
            },
        )
        _write_script_plan_json(
            project_path,
            1,
            [{**_script_plan_seg("E1S01", "原样保留的小说原文。", duration=4), "characters_in_segment": ["姜月茴"]}],
        )
        converted = await _materialized_script(project_path)

        fake = _FakeTextGenerator(json.dumps(_narration_visual_response(["E1S01"]), ensure_ascii=False))
        generator = ScriptGenerator(project_path, generator=fake, config_resolver=_resolver())
        output = await generator.generate(1)

        payload = json.loads(output.read_text(encoding="utf-8"))
        assert output == project_path / "scripts" / "episode_1.json"
        assert payload["episode"] == 1
        seg = payload["segments"][0]
        assert seg["novel_text"] == "原样保留的小说原文。"
        assert seg["characters_in_segment"] == ["姜月茴"]
        assert seg["image_prompt"]["scene"] == "画面"
        assert "pending_authoring" not in seg
        assert payload["metadata"]["generator"] == "fake-model"
        assert payload["metadata"]["created_at"] == converted["metadata"]["created_at"]

    @pytest.mark.parametrize("content_mode", ["narration", "drama"])
    async def test_generate_reads_formal_baseline_without_blocking_event_loop(
        self, tmp_path, monkeypatch, content_mode
    ):
        project_path = tmp_path / "projects" / "demo"
        if content_mode == "narration":
            _write_project_json(
                project_path,
                {
                    "title": "项目",
                    "content_mode": "narration",
                    "overview": {},
                    "characters": {},
                    "style": "古风",
                    "style_description": "cinematic",
                },
            )
            _write_script_plan_json(project_path, 1, [_script_plan_seg("E1S01", "原文", duration=4)])
            response = _narration_visual_response(["E1S01"])
        else:
            _write_drama_ledger_project(
                project_path,
                [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
                characters={"姜月茴": {"description": "", "character_sheet": ""}},
            )
            _write_drama_script_plan_json(project_path, 1, _drama_script_plan_content())
            response = _drama_visual_response()
        await _materialized_script(project_path)

        loop_tick = threading.Event()
        provider_saw_tick: list[bool] = []

        class _OrderedTextGenerator(_FakeTextGenerator):
            async def generate(self, request, project_name=None):
                provider_saw_tick.append(loop_tick.is_set())
                return await super().generate(request, project_name)

        generator = ScriptGenerator(
            project_path,
            generator=_OrderedTextGenerator(json.dumps(response, ensure_ascii=False)),
            config_resolver=cast(ConfigResolver, FakeConfigResolver()),
        )

        formal_path = project_path / "scripts" / "episode_1.json"
        baseline_started = threading.Event()
        release_baseline = threading.Event()
        loop_thread = threading.get_ident()
        baseline_thread: list[int] = []
        original_read_bytes = Path.read_bytes

        def blocking_read_bytes(path: Path) -> bytes:
            if path == formal_path and not baseline_started.is_set():
                baseline_thread.append(threading.get_ident())
                baseline_started.set()
                release_baseline.wait()
            return original_read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", blocking_read_bytes)
        loop = asyncio.get_running_loop()

        def coordinate() -> None:
            baseline_started.wait()
            if baseline_thread == [loop_thread]:
                release_baseline.set()
                return

            def tick_and_release() -> None:
                loop_tick.set()
                release_baseline.set()

            loop.call_soon_threadsafe(tick_and_release)

        coordinator = threading.Thread(target=coordinate)
        coordinator.start()
        await generator.generate(1)
        coordinator.join()

        assert baseline_thread
        assert baseline_thread != [loop_thread]
        assert provider_saw_tick == [True]

    async def test_conversion_rejects_an_unregistered_formal_script_plan(self, tmp_path):
        """Script plan not registered in the artifact manifest: conversion refuses to read it and writes no final script."""
        project_path = tmp_path / "projects" / "demo"
        _write_project_json(
            project_path,
            {
                "schema_version": CURRENT_SCHEMA_VERSION,
                "title": "项目",
                "content_mode": "narration",
                "generation_mode": "storyboard",
                "source_kind": "novel",
                "source_language": "中文",
                "overview": {},
                "characters": {},
                "scenes": {},
                "props": {},
                "style": "古风",
                "style_description": "cinematic",
                "episodes": [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
            },
        )
        _write_script_plan_json(
            project_path, 1, [_script_plan_seg("E1S01", "未登记的正式原文。", duration=4)], register=False
        )

        with pytest.raises(ValueError, match=r"script_plan artifact is not registered"):
            await _materialize(ScriptGenerator(project_path, config_resolver=_resolver()))

        assert not (project_path / "scripts" / "episode_1.json").exists()

    async def test_conversion_injects_hook_and_teaser_from_ledger(self, tmp_path):
        """The final script's episode-level hook / next_episode_teaser metadata come from the episode ledger (strictly
        validated on write).
        """
        project_path = tmp_path / "projects" / "demo"
        _write_drama_ledger_project(
            project_path,
            [
                {
                    "episode": 1,
                    "title": "初入江湖",
                    "script_file": "scripts/episode_1.json",
                    "hook": "少年坠崖生死未卜",
                    "outline": {
                        "story_beats": ["少年下山"],
                        "next_episode_teaser": "崖底神秘人出手相救",
                    },
                    "ledger_status": "planned",
                },
            ],
            characters={"姜月茴": {}},
        )
        _write_drama_script_plan_json(project_path, 1, _drama_script_plan_content())

        payload = await _materialized_script(project_path)

        assert payload["hook"] == "少年坠崖生死未卜"
        assert payload["next_episode_teaser"] == "崖底神秘人出手相救"

    async def test_conversion_without_ledger_hook_leaves_fields_null(self, tmp_path):
        """Old-style entry (ledger has no hook/teaser): fields are null and write validation still passes."""
        project_path = tmp_path / "projects" / "demo"
        _write_project_json(
            project_path,
            {
                "title": "项目",
                "content_mode": "narration",
                "overview": {},
                "characters": {"姜月茴": {}},
                "style": "古风",
                "style_description": "cinematic",
                "episodes": [
                    {"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"},
                ],
            },
        )
        _write_script_plan_json(project_path, 1, [_script_plan_seg("E1S01", "原文", duration=4)])

        payload = await _materialized_script(project_path)

        assert payload["hook"] is None
        assert payload["next_episode_teaser"] is None

    async def test_generate_keeps_formal_entry_ids_and_episode(self, tmp_path):
        """segment_ids in the final script are the anchors for write-back: when authoring episode 10, entry ids and episode
        number are kept as is.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_project_json(
            project_path,
            {
                "title": "项目",
                "content_mode": "narration",
                "overview": {},
                "characters": {"姜月茴": {}},
                "clues": {"玉佩": {}},
                "style": "古风",
                "style_description": "cinematic",
                "episodes": [{"episode": 10, "title": "第十集", "script_file": "scripts/episode_10.json"}],
            },
        )
        _write_script_plan_json(project_path, 10, [_script_plan_seg("E10S01", "原文", duration=4)])
        await _materialized_script(project_path, 10)

        fake = _FakeTextGenerator(
            json.dumps(_narration_visual_response(["E10S01"], title="第十集"), ensure_ascii=False)
        )
        generator = ScriptGenerator(project_path, generator=fake, config_resolver=_resolver())

        output = await generator.generate(10)

        payload = json.loads(output.read_text(encoding="utf-8"))
        assert output == project_path / "scripts" / "episode_10.json"
        assert payload["episode"] == 10
        assert payload["segments"][0]["segment_id"] == "E10S01"
        assert payload["segments"][0]["image_prompt"]["scene"] == "画面"

    async def test_generate_drama_prompt_authoring_passes_visual_schema(self, tmp_path):
        """The drama prompt_authoring LLM output schema is DramaVisualScript (only scene_id + visual fields, no non-visual
        fields).
        """
        from lib.script.script_models import DramaVisualScript

        project_path = tmp_path / "projects" / "demo"
        _write_drama_ledger_project(
            project_path,
            [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
            characters={"姜月茴": {}},
        )
        _write_drama_script_plan_json(project_path, 1, _drama_script_plan_content())
        await _materialized_script(project_path)

        fake = _FakeTextGenerator(json.dumps(_drama_visual_response(), ensure_ascii=False))
        generator = ScriptGenerator(project_path, generator=fake, config_resolver=_resolver())
        output = await generator.generate(1)

        schema = fake.backend.last_request.response_schema
        assert schema is DramaVisualScript
        props = DramaVisualScript.model_json_schema()["$defs"]["DramaSceneVisual"]["properties"]
        # Non-visual fields are not in the LLM output schema (passed through by code, preventing drift)
        assert "utterances" not in props
        assert "source_text" not in props
        assert "duration_seconds" not in props
        scene = json.loads(output.read_text(encoding="utf-8"))["scenes"][0]
        assert scene["source_text"] == "姜月茴缓步走进庭院，抬眼望来。"
        assert scene["utterances"][0]["text"] == "你来了。"
        assert scene["image_prompt"]["scene"] == "场景"

    async def test_generate_drama_prompt_authoring_appends_user_instructions(self, tmp_path):
        """On the generate path, instructions are likewise appended to the end of the prompt sent to the model as a neutral
        "instructions" section.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_drama_ledger_project(
            project_path,
            [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
            characters={"姜月茴": {}},
        )
        _write_drama_script_plan_json(project_path, 1, _drama_script_plan_content())
        await _materialized_script(project_path)

        fake = _FakeTextGenerator(json.dumps(_drama_visual_response(), ensure_ascii=False))
        generator = ScriptGenerator(project_path, generator=fake, config_resolver=_resolver())
        await generator.generate(1, instructions="打斗场面多给全景")

        assert fake.backend.last_request.prompt.endswith("# 附加指令\n打斗场面多给全景")

    async def test_generate_drama_prompt_authoring_rejects_mixed_scene_before_backend_call(self, tmp_path):
        """A pending shot's dialogue mixes in narration: speech admission refuses before calling the text model, and the
        final script is untouched.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_drama_ledger_project(
            project_path,
            [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
            characters={"姜月茴": {}},
        )
        _write_drama_script_plan_json(project_path, 1, _drama_script_plan_content())
        await _materialized_script(project_path)
        script_path = project_path / "scripts" / "episode_1.json"
        script = json.loads(script_path.read_text(encoding="utf-8"))
        script["scenes"][0]["utterances"].append({"kind": "voiceover", "speaker": None, "text": "庭院里只剩风声。"})
        script["scenes"][0]["needs_replan"] = True
        _write_json(script_path, script)
        before = script_path.read_bytes()

        fake = _FakeTextGenerator(json.dumps(_drama_visual_response(), ensure_ascii=False))
        generator = ScriptGenerator(project_path, generator=fake, config_resolver=_resolver())

        with pytest.raises(SpeechAdmissionError) as exc_info:
            await generator.generate(1)

        admission = exc_info.value.admission
        assert admission.unit_id == "E1S01"
        assert admission.problems
        assert fake.backend.last_request is None
        assert script_path.read_bytes() == before

    async def test_generate_leaves_output_limit_to_text_generator(self, tmp_path):
        project_path = tmp_path / "projects" / "demo"
        _write_drama_ledger_project(
            project_path,
            [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}],
            characters={"姜月茴": {}},
        )
        _write_drama_script_plan_json(project_path, 1, _drama_script_plan_content())
        await _materialized_script(project_path)

        # Empty visual response -> visual layer structure validation fails loud; but the model call already happened, so
        # request params can still be asserted
        fake = _FakeTextGenerator(json.dumps({"foo": "bar"}))
        generator = ScriptGenerator(project_path, generator=fake, config_resolver=_resolver())
        with pytest.raises(ValueError, match="visual layer: structure validation failed"):
            await generator.generate(1)

        assert fake.backend.last_request.max_output_tokens is None

    async def test_generate_without_backend_raises(self, tmp_path):
        """Calling generate() without an injected backend should raise RuntimeError."""
        project_path = tmp_path / "projects" / "demo"
        _write_json(project_path / "project.json", {"title": "项目"})
        _write(project_path / "drafts" / "episode_1" / "script_plan_segments.md", "content")

        generator = ScriptGenerator(project_path)
        with pytest.raises(RuntimeError, match="TextGenerator is not initialized"):
            await generator.generate(1)

    @pytest.mark.parametrize(
        "bad_filename",
        [
            "subdir/episode_1.json",
            "../etc/passwd",  # path traversal
            "/tmp/abs.json",
            "a\\b.json",
            # Empty string: Path("").name == "" passes the first two checks and only crashes at write time with an empty filename
            "",
        ],
    )
    async def test_generate_rejects_non_basename_output_filename(self, tmp_path, bad_filename):
        """The public contract of generate(output_filename=...), "only decides the file name, no directories", must be
        enforced at the entry: the _safe_subpath choke point in save_script blocks absolute paths and path traversal, but
        the realpath built from a subdirectory is still inside scripts/ and is not blocked; so the public API layer must
        reject explicitly, so the docstring does not lie.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_json(project_path / "project.json", {"title": "项目"})

        fake = _FakeTextGenerator(json.dumps(_valid_narration_response(), ensure_ascii=False))
        generator = ScriptGenerator(project_path, generator=fake)
        with pytest.raises(ValueError, match="accepts a bare file name only"):
            await generator.generate(1, output_filename=bad_filename)


class TestAddMetadataRewritesEpisodePrefix:
    """_add_metadata rewrites the E\\d+ prefix of segment/scene/unit IDs as a fallback."""

    @staticmethod
    def _make_generator(
        tmp_path: Path, content_mode: str = "narration", generation_mode: str = "storyboard"
    ) -> ScriptGenerator:
        project_path = tmp_path / "projects" / "demo"
        _write_project_json(
            project_path,
            {
                "title": "项目",
                "content_mode": content_mode,
                "generation_mode": generation_mode,
            },
        )
        return ScriptGenerator(project_path)

    def test_drama_rewrites_scene_ids(self, tmp_path: Path) -> None:
        sg = self._make_generator(tmp_path, content_mode="drama")
        data = {
            "scenes": [
                {"scene_id": "E1S01", "other": "keep"},
                {"scene_id": "E1S04_2"},
            ],
        }
        out = sg._add_metadata(data, episode=2)
        assert out["scenes"][0]["scene_id"] == "E2S01"
        assert out["scenes"][1]["scene_id"] == "E2S04_2"
        assert out["scenes"][0]["other"] == "keep"

    def test_narration_rewrites_segment_ids(self, tmp_path: Path) -> None:
        sg = self._make_generator(tmp_path, content_mode="narration")
        data = {
            "segments": [
                {"segment_id": "E1S01"},
                {"segment_id": "E1S02_1"},
            ],
        }
        out = sg._add_metadata(data, episode=3)
        assert out["segments"][0]["segment_id"] == "E3S01"
        assert out["segments"][1]["segment_id"] == "E3S02_1"

    @pytest.mark.parametrize("case", SPEECH_CONTRACT_CASES, ids=lambda case: case.route_id)
    def test_six_route_machine_candidates_preserve_mixed_speech_and_mark_replan(
        self,
        tmp_path: Path,
        case: SpeechContractCase,
    ) -> None:
        sg = self._make_generator(tmp_path, content_mode=case.content_mode, generation_mode=case.generation_mode)
        original = case.unit()
        data = {case.kind: [case.unit()]}

        out = sg._add_metadata(data, episode=1)

        assert out[case.kind][0]["needs_replan"] is True
        assert {key: value for key, value in out[case.kind][0].items() if key != "needs_replan"} == original

    def test_reference_video_rewrites_unit_ids(self, tmp_path: Path) -> None:
        project_path = tmp_path / "projects" / "demo"
        _write_project_json(
            project_path,
            {
                "title": "项目",
                "content_mode": "narration",
                "generation_mode": "reference_video",
            },
        )
        sg = ScriptGenerator(project_path)
        data = {
            "video_units": [
                {"unit_id": "E1U01"},
                {"unit_id": "E1U02_1"},
            ],
        }
        out = sg._add_metadata(data, episode=2)
        assert out["video_units"][0]["unit_id"] == "E2U01"
        assert out["video_units"][1]["unit_id"] == "E2U02_1"

    def test_idempotent_when_prefix_already_correct(self, tmp_path: Path) -> None:
        """When the ID prefix already matches the episode, the rewrite should change nothing (does not break correct data)."""
        sg = self._make_generator(tmp_path, content_mode="narration")
        data = {"segments": [{"segment_id": "E2S01"}, {"segment_id": "E2S02_3"}]}
        out = sg._add_metadata(data, episode=2)
        assert out["segments"][0]["segment_id"] == "E2S01"
        assert out["segments"][1]["segment_id"] == "E2S02_3"

    def test_unknown_id_format_unchanged(self, tmp_path: Path) -> None:
        """IDs without an `E\\d+[SU]` prefix should not be rewritten (avoid collateral damage)."""
        sg = self._make_generator(tmp_path, content_mode="narration")
        data = {"segments": [{"segment_id": "G01"}, {"segment_id": "scene_1"}]}
        out = sg._add_metadata(data, episode=2)
        assert out["segments"][0]["segment_id"] == "G01"
        assert out["segments"][1]["segment_id"] == "scene_1"


class TestAddMetadataInjectsHiddenFields:
    """After the LLM schema hides content_mode / novel, _add_metadata must ensure the persisted JSON still carries those
    fields.

    Downstream consumers (project summary / files router / jianying) read the dict, not the model, so the fallback
    must sit at the dict layer.
    """

    @staticmethod
    def _make_generator(tmp_path: Path, content_mode: str = "drama") -> ScriptGenerator:
        project_path = tmp_path / "projects" / "demo"
        _write_project_json(
            project_path,
            {
                "title": "项目标题",
                "content_mode": content_mode,
            },
        )
        return ScriptGenerator(project_path)

    def test_drama_injects_content_mode_and_novel_when_llm_omits(self, tmp_path: Path) -> None:
        sg = self._make_generator(tmp_path, content_mode="drama")
        data = {"title": "第一集", "scenes": [{"scene_id": "E1S01"}]}
        out = sg._add_metadata(data, episode=1)
        assert out["content_mode"] == "drama"
        assert out["novel"] == {"title": "项目标题", "chapter": "第一集"}

    def test_narration_injects_content_mode_and_novel_when_llm_omits(self, tmp_path: Path) -> None:
        sg = self._make_generator(tmp_path, content_mode="narration")
        data = {"title": "第一集", "segments": [{"segment_id": "E1S01"}]}
        out = sg._add_metadata(data, episode=1)
        assert out["content_mode"] == "narration"
        assert out["novel"]["chapter"] == "第一集"

    def test_strips_legacy_generation_mode_stamp(self, tmp_path: Path) -> None:
        """The source of truth for generation mode is project.json, and scripts keep no marker: a generation_mode carried in
        an existing script being regenerated, or in the raw backend dict saved on validation-failure degradation, must be
        stripped before writing.
        """
        sg = self._make_generator(tmp_path, content_mode="drama")
        data = {"title": "第一集", "generation_mode": "reference_video", "scenes": [{"scene_id": "E1S01"}]}
        out = sg._add_metadata(data, episode=1)
        assert "generation_mode" not in out

    def test_setdefault_does_not_overwrite_existing_values(self, tmp_path: Path) -> None:
        """If the LLM fills content_mode / novel itself (in theory it does not, but the fallback must be robust), setdefault
        must not overwrite it.
        """
        sg = self._make_generator(tmp_path, content_mode="drama")
        data = {
            "title": "第一集",
            "content_mode": "drama",
            "novel": {"title": "用户的小说", "chapter": "卷一·风起"},
            "scenes": [{"scene_id": "E1S01"}],
        }
        out = sg._add_metadata(data, episode=1)
        assert out["content_mode"] == "drama"
        assert out["novel"] == {"title": "用户的小说", "chapter": "卷一·风起"}

    def test_drama_overrides_empty_novel_after_model_dump(self, tmp_path: Path) -> None:
        """e2e: after model_validate -> model_dump, novel always exists but is an empty dict; _add_metadata must judge by
        "is the content empty" rather than "does the key exist", or novel stays an empty placeholder.
        """
        from lib.script.script_models import DramaEpisodeScript

        sg = self._make_generator(tmp_path, content_mode="drama")
        llm_response = {
            "title": "第一集",
            "scenes": [
                {
                    "scene_id": "E1S01",
                    "characters_in_scene": ["A"],
                    "image_prompt": {
                        "scene": "s",
                        "composition": {"shot_type": "Medium Shot", "lighting": "l", "ambiance": "a"},
                    },
                    "video_prompt": {"action": "a", "camera_motion": "Static", "ambiance_audio": "x"},
                }
            ],
        }
        # Fully simulate _parse_response: model_validate -> model_dump
        dumped = DramaEpisodeScript.model_validate(llm_response).model_dump()
        # Guard precondition: model_dump has inserted an empty NovelInfo
        assert dumped["novel"] == {"title": "", "chapter": ""}

        out = sg._add_metadata(dumped, episode=1)
        assert out["novel"] == {"title": "项目标题", "chapter": "第一集"}

    def test_narration_overrides_empty_novel_after_model_dump(self, tmp_path: Path) -> None:
        from lib.script.script_models import NarrationEpisodeScript

        sg = self._make_generator(tmp_path, content_mode="narration")
        llm_response = {
            "title": "第一集",
            "segments": [
                {
                    "segment_id": "E1S01",
                    "duration_seconds": 4,
                    "novel_text": "x",
                    "characters_in_segment": [],
                    "image_prompt": {
                        "scene": "s",
                        "composition": {"shot_type": "Medium Shot", "lighting": "l", "ambiance": "a"},
                    },
                    "video_prompt": {"action": "a", "camera_motion": "Static", "ambiance_audio": "x"},
                }
            ],
        }
        dumped = NarrationEpisodeScript.model_validate(llm_response).model_dump()
        assert dumped["novel"] == {"title": "", "chapter": ""}

        out = sg._add_metadata(dumped, episode=2)
        assert out["novel"] == {"title": "项目标题", "chapter": ""}

    def test_partial_novel_only_title_is_also_reinjected(self, tmp_path: Path) -> None:
        """A half-filled novel (only title or only chapter) should also trigger reinjection, avoiding an incomplete novel."""
        sg = self._make_generator(tmp_path, content_mode="drama")
        data = {
            "title": "第一集",
            "novel": {"title": "残缺标题", "chapter": ""},
            "scenes": [{"scene_id": "E1S01"}],
        }
        out = sg._add_metadata(data, episode=1)
        assert out["novel"]["chapter"] == "第一集"
        assert out["novel"]["title"] == "项目标题"


def _sg_with_project(tmp_path, project: dict, *, config_resolver: ConfigResolver | None = None) -> ScriptGenerator:
    """Build a ScriptGenerator that skips __init__ just for reading video request facts (no TextGenerator needed)."""
    project_dir = tmp_path / "p"
    project_dir.mkdir(exist_ok=True)
    sg = ScriptGenerator.__new__(ScriptGenerator)
    sg.project_path = project_dir
    sg.project_json = project
    sg.config_resolver = config_resolver
    return sg


_VEO = "gemini-vertex/veo-3.1-generate-001"


class TestPlanningVideoFacts:
    """Video request facts read by script planning: duration options come straight from the facts; failure to resolve
    raises with a code, and there is no second source.
    """

    def test_narrowed_tiers_are_the_planning_tiers(self):
        """Planning duration options are the options after the facts' narrowing, not the full set declared by the model."""
        facts = PlanningVideoFacts(
            by_bucket={"i2v": make_video_request_facts(supported_durations=(4, 6, 8), allowed_durations=(8,))},
        )
        assert facts.planning_durations("i2v") == [8]

    def test_an_endpoint_fixed_tier_borrows_the_planning_durations(self):
        """A model row whose duration is fixed by the endpoint must not block script planning as well (``docs/adr/0082``).

        A ComfyUI workflow decides its own length, so an empty option set is legitimate; but script planning still needs
        a basis for "roughly how long one shot is", so it borrows the fixed planning options.
        """
        facts = PlanningVideoFacts(
            by_bucket={
                "i2v": make_video_request_facts(
                    provider_id="custom-3",
                    model_id="my-wan-workflow",
                    supported_durations=(),
                    allowed_durations=(),
                    duration_endpoint_fixed=True,
                )
            },
        )
        assert facts.planning_durations("i2v") == ENDPOINT_FIXED_PLANNING_DURATIONS

    @pytest.mark.parametrize(
        "code",
        ["video_supported_durations_missing", "video_supported_durations_invalid", "video_capability_unavailable"],
    )
    def test_a_failed_bucket_raises_the_same_code_as_execution(self, code):
        """A bucket that cannot be resolved raises with the original problem code at checkpoints that need successful facts,
        not falling back to the full set or default options.
        """
        facts = PlanningVideoFacts(by_bucket={"i2v": VideoRequestFactsFailure(code)})

        with pytest.raises(VideoRequestFactsError) as excinfo:
            facts.planning_durations("i2v")
        assert excinfo.value.code == code


class TestFetchVideoRequestFacts:
    """Planning reads facts per bucket by route: the storyboard route only has the bucket of the project's generation
    mode, the reference route asks for both r2v and i2v buckets.
    """

    async def test_storyboard_route_reads_the_single_bucket(self, tmp_path, set_video_request_facts):
        set_video_request_facts({"i2v": make_video_request_facts(allowed_durations=(8,))})
        sg = _sg_with_project(tmp_path, {"video_backend": _VEO, "generation_mode": "storyboard"})

        facts = await sg._fetch_video_request_facts()

        assert set(facts.by_bucket) == {"i2v"}
        assert sg._storyboard_planning_durations(facts) == [8]

    async def test_reference_route_keeps_a_failed_bucket_without_raising(self, tmp_path, set_video_request_facts):
        """The reference route reads both buckets; an unresolvable bucket stores the failure object and only raises at a
        checkpoint that needs that bucket.
        """
        set_video_request_facts(
            {
                "r2v": VideoRequestFactsFailure("reference_capability_unavailable", (("capability", "r2v"),)),
                "i2v": make_video_request_facts(route="reference_video", allowed_durations=(4, 6, 8)),
            }
        )
        sg = _sg_with_project(tmp_path, {"video_backend": _VEO, "generation_mode": "reference_video"})

        facts = await sg._fetch_video_request_facts()

        assert set(facts.by_bucket) == {"r2v", "i2v"}
        assert facts.planning_durations("i2v") == [4, 6, 8]
        assert sg._resolve_max_refs(facts) is None
        with pytest.raises(VideoRequestFactsError) as excinfo:
            facts.planning_durations("r2v")
        assert excinfo.value.code == "reference_capability_unavailable"


@pytest.mark.parametrize(
    ("project", "bucket", "expected"),
    [
        pytest.param(
            {"video_backend": _VEO, "generation_mode": "storyboard", "model_settings": {_VEO: {"resolution": "1080p"}}},
            "i2v",
            [8],
            id="storyboard-veo-1080p",
        ),
        pytest.param(
            {"video_backend": _VEO, "generation_mode": "storyboard"},
            "i2v",
            [4, 6, 8],
            id="storyboard-veo-unset-resolution",
        ),
        pytest.param(
            {"video_provider_r2v": _VEO, "video_provider_i2v": _VEO, "generation_mode": "reference_video"},
            "r2v",
            [8],
            id="reference-veo-with-reference-images",
        ),
        pytest.param(
            {"video_provider_r2v": _VEO, "video_provider_i2v": _VEO, "generation_mode": "reference_video"},
            "i2v",
            [4, 6, 8],
            id="reference-veo-without-reference-images",
        ),
    ],
)
async def test_planning_and_execution_read_the_same_tiers_under_one_configuration(
    tmp_path, db_factory, project, bucket, expected
):
    """Under the same config, the duration options available to script planning match those the execution side derives
    from the actually executing model.

    Both sides read the same facts evaluation; extra seconds written by planning would still be refused at execution,
    and seconds planning withholds would lock the script's pacing for no reason.
    """
    resolver = ConfigResolver(db_factory)
    sg = _sg_with_project(tmp_path, project, config_resolver=resolver)

    planning = await sg._fetch_video_request_facts()
    from lib.video_runtime.resolution import read_video_request_facts

    executed = await read_video_request_facts(
        project,
        route=planning.require(bucket).route,
        generation_type=bucket,
        resolver=resolver,
    )

    assert isinstance(executed, VideoRequestFacts)
    assert planning.planning_durations(bucket) == expected == list(executed.allowed_durations)


def _bare_generator(tmp_path: Path, project_extra: dict | None = None) -> ScriptGenerator:
    """Build a narration ScriptGenerator that skips backend initialization (for testing internal methods directly).

    project.json is written to disk (not just an in-memory field): _load_reference_script_plan moves the confirmation
    fingerprint via ProjectManager.update_project, which unconditionally reads and writes that file under the lock (no
    longer short-circuiting on an in-memory snapshot); a missing file would raise FileNotFoundError at that step.
    """
    project_dir = tmp_path / "projects" / "demo"
    project_dir.mkdir(parents=True, exist_ok=True)
    sg = ScriptGenerator.__new__(ScriptGenerator)
    sg.generator = None
    sg.project_path = project_dir
    sg.project_json = {
        "schema_version": CURRENT_SCHEMA_VERSION,
        "content_mode": "narration",
        "generation_mode": "storyboard",
        "episodes": [{"episode": n, "title": f"第{n}集", "script_file": f"scripts/episode_{n}.json"} for n in (1, 2)],
        **(project_extra or {}),
    }
    sg.content_mode = sg.project_json.get("content_mode", "narration")
    (project_dir / "project.json").write_text(json.dumps(sg.project_json, ensure_ascii=False), encoding="utf-8")
    return sg


# Skeleton kind -> the (content_mode, generation_mode) that triggers it, i.e. the inverse of resolve_declared_kind.
_KIND_TO_MODES: dict[str, tuple[str, str | None]] = {
    "segments": ("narration", None),
    "scenes": ("drama", None),
    "shots": ("ad", None),
    "video_units": ("narration", "reference_video"),
}


class TestScriptGeneratorSkeletonExhaustiveness:
    """Exhaustiveness assertion: script_generator's skeleton dispatch covers all keys of SKELETONS.

    When a fifth skeleton is added to SKELETONS (+ the canonical resolution mapping), unregistered local mappings and
    unhandled dispatches go red one by one.
    """

    def test_parse_schema_covers_every_skeleton_kind(self):
        from lib.script.script_generator import _KIND_PARSE_SCHEMA
        from lib.script.script_skeleton import SKELETONS

        assert set(_KIND_PARSE_SCHEMA) == set(SKELETONS)

    def test_item_fallback_duration_covers_every_skeleton_kind(self):
        # The duration fallback table is single-sourced in script_models, with all four skeletons registered (including
        # shots/video_units -> 0); adding a fifth skeleton to SKELETONS without registering it goes red with a KeyError on
        # the item_duration lookup.
        from lib.script.script_models import _ITEM_FALLBACK_DURATIONS
        from lib.script.script_skeleton import SKELETONS

        assert set(_ITEM_FALLBACK_DURATIONS) == set(SKELETONS)

    @pytest.mark.parametrize("kind", list(_KIND_TO_MODES))
    def test_add_metadata_handles_every_skeleton_kind(self, kind: str, tmp_path: Path):
        from lib.script.script_skeleton import SKELETONS

        # Parametrize over all SKELETONS keys: adding a fifth skeleton without registering it in _KIND_TO_MODES goes red
        # with KeyError.
        assert set(_KIND_TO_MODES) == set(SKELETONS)

        content_mode, gen_mode = _KIND_TO_MODES[kind]
        extra: dict = {"content_mode": content_mode}
        if gen_mode:
            extra["generation_mode"] = gen_mode
        sg = _bare_generator(tmp_path, extra)

        id_field = SKELETONS[kind].id_field
        out = sg._add_metadata({kind: [{id_field: "E1S01"}]}, episode=2)

        # Array key + id field via lookup: the prefix is rewritten to the current episode number
        assert out[kind][0][id_field] == "E2S01"
        # Entry count and total duration are not stored: derived values are computed by the project summary on read
        assert "duration_seconds" not in out

    def test_add_metadata_survives_dirty_degraded_items(self, tmp_path: Path):
        # The raw dict saved on validation-failure degradation may have dirty segments entries that are non-dicts / have
        # non-numeric duration_seconds; the prefix rewrite must not crash, and dirty entries are kept as is.
        sg = _bare_generator(tmp_path, {"content_mode": "narration"})

        out = sg._add_metadata(
            {
                "segments": [
                    {"segment_id": "E1S01", "duration_seconds": 5},
                    "junk_not_a_dict",
                    {"segment_id": "E1S02"},
                    {"segment_id": "E1S03", "duration_seconds": None},
                    {"segment_id": "E1S04", "duration_seconds": -5},
                ]
            },
            episode=2,
        )

        # Prefix rewrite on dict entries; non-dict entries are kept as is and not rewritten
        assert out["segments"][0]["segment_id"] == "E2S01"
        assert out["segments"][1] == "junk_not_a_dict"
        assert out["segments"][2]["segment_id"] == "E2S02"
        assert out["segments"][4]["segment_id"] == "E2S04"

    def test_add_metadata_survives_non_list_array(self, tmp_path: Path):
        # When an array key is a truthy scalar (LLM mistake) `... or []` cannot stop it; the isinstance guard prevents an
        # iteration crash.
        sg = _bare_generator(tmp_path, {"content_mode": "narration"})

        out = sg._add_metadata({"segments": 123}, episode=1)

        assert out["segments"] == 123
        assert out["episode"] == 1

    def test_quality_probe_survives_non_list_array(self, tmp_path: Path, caplog):
        # When an array key is a truthy scalar, _quality_probe should be reduced to empty by the isinstance guard; the outer
        # try/except would swallow the exception, but the "quality probe skipped" fallback must not be taken (that would
        # mean the guard failed and the whole probe was wrongly skipped).
        sg = _bare_generator(tmp_path, {"content_mode": "narration"})

        with caplog.at_level("WARNING", logger="lib.script.script_generator"):
            sg._quality_probe({"segments": 123}, episode=1)

        assert not any("quality probe skipped" in r.message for r in caplog.records)


def _script_plan_seg(
    segment_id: str,
    novel_text: str,
    *,
    duration: int = 4,
    brk: bool = False,
    characters: list[str] | None = None,
    scenes: list[str] | None = None,
    props: list[str] | None = None,
) -> dict:
    return {
        "segment_id": segment_id,
        "novel_text": novel_text,
        "duration_seconds": duration,
        "segment_break": brk,
        "characters_in_segment": characters or [],
        "scenes": scenes or [],
        "props": props or [],
    }


def _visual_seg(segment_id: str, *, scene: str = "画面", action: str = "动作") -> dict:
    return {
        "segment_id": segment_id,
        "image_prompt": {
            "scene": scene,
            "composition": {"shot_type": "Medium Shot", "lighting": "暖光", "ambiance": "薄雾"},
        },
        "video_prompt": {"action": action, "camera_motion": "Static", "ambiance_audio": "风声", "dialogue": []},
    }


def _write_script_plan_json(project_path: Path, episode: int, segments: list[dict], *, register: bool = True) -> None:
    """Write the narration script_plan structured intermediate file script_plan_segments.json and register it in the
    artifact manifest the production way.
    """
    path = project_path / "drafts" / f"episode_{episode}" / "script_plan_segments.json"
    _write(path, json.dumps({"episode": episode, "segments": segments}, ensure_ascii=False))
    if register:
        _activate_project_artifacts(project_path, episode)


def _write_drama_script_plan_json(project_path: Path, episode: int, content: dict, *, register: bool = True) -> None:
    """Write the drama script_plan structured intermediate file script_plan_normalized_script.json and register it in the
    artifact manifest.
    """
    _write_json(project_path / "drafts" / f"episode_{episode}" / "script_plan_normalized_script.json", content)
    if register:
        _activate_project_artifacts(project_path, episode)


def _narration_visual_response(segment_ids: list[str], *, title: str = "第一集") -> dict:
    """prompt_authoring visual layer LLM response (NarrationVisualEpisodeScript shape)."""
    return {"title": title, "segments": [_visual_seg(sid) for sid in segment_ids]}


def _resolver() -> ConfigResolver:
    return cast(ConfigResolver, FakeConfigResolver())


async def _materialized_script(project_path: Path, episode: int = 1) -> dict:
    """Convert the registered script plan whole into the final script by the content review conversion rule (entries
    carry pending-authoring marks), and return the written script.
    """
    await _materialize(ScriptGenerator(project_path, config_resolver=_resolver()), episode)
    return json.loads((project_path / "scripts" / f"episode_{episode}.json").read_text(encoding="utf-8"))


async def _materialize(generator: ScriptGenerator, episode: int = 1) -> None:
    plan_path = script_plan_path(generator.project_path, generator.project_json, episode)
    assert plan_path is not None
    plan_revision = content_fingerprint(plan_path)
    assert plan_revision is not None
    await generator.materialize_script_plan(
        episode,
        expected_plan_revision=plan_revision,
        expected_script_fingerprint=content_fingerprint(generator.project_path / "scripts" / f"episode_{episode}.json"),
        project_update=lambda _project: None,
    )


def _segment_targets(segments: list[dict], target_ids: list[str]) -> PromptAuthoringTargets:
    script = {"segments": segments}
    wanted = set(target_ids)
    return PromptAuthoringTargets(
        kind="segments",
        id_field="segment_id",
        script=script,
        entries=tuple(seg for seg in segments if seg["segment_id"] in wanted),
        selection=select_prompt_authoring(
            segments, kind="segments", id_field="segment_id", entry_ids=target_ids, rewrite=True
        ),
    )


class TestMergeVisualLayer:
    """The visual layer is written back to final script entries by entry id: only image_prompt / video_prompt are
    overwritten, other fields kept verbatim.
    """

    def test_content_fields_pass_through_verbatim(self):
        segments = [
            {**_script_plan_seg("E1S01", "原文甲。", duration=6, brk=True), "note": "用户备注"},
            _script_plan_seg("E1S02", "原文乙！"),
        ]
        targets = _segment_targets(segments, ["E1S01", "E1S02"])

        merged = ScriptGenerator._merge_visual_layer(targets, [_visual_seg("E1S01"), _visual_seg("E1S02")], 1)

        assert [s["segment_id"] for s in merged] == ["E1S01", "E1S02"]
        assert merged[0]["novel_text"] == "原文甲。"
        assert merged[0]["duration_seconds"] == 6
        assert merged[0]["segment_break"] is True
        assert merged[0]["note"] == "用户备注"
        assert merged[1]["novel_text"] == "原文乙！"
        assert merged[0]["image_prompt"]["scene"] == "画面"
        assert merged[0]["video_prompt"]["action"] == "动作"

    def test_merge_aligns_by_id_not_order(self):
        """Even if the LLM visual layer is out of order it aligns by segment_id, and the order follows the final script."""
        segments = [_script_plan_seg("E1S01", "甲"), _script_plan_seg("E1S02", "乙")]
        targets = _segment_targets(segments, ["E1S01", "E1S02"])
        visual = [_visual_seg("E1S02", scene="乙画面"), _visual_seg("E1S01", scene="甲画面")]

        merged = ScriptGenerator._merge_visual_layer(targets, visual, 1)

        assert [s["segment_id"] for s in merged] == ["E1S01", "E1S02"]
        assert merged[0]["image_prompt"]["scene"] == "甲画面"
        assert merged[1]["image_prompt"]["scene"] == "乙画面"

    def test_merge_returns_only_the_authored_entries(self):
        segments = [_script_plan_seg("E1S01", "甲"), _script_plan_seg("E1S02", "乙")]
        targets = _segment_targets(segments, ["E1S02"])

        merged = ScriptGenerator._merge_visual_layer(targets, [_visual_seg("E1S02")], 1)

        assert [s["segment_id"] for s in merged] == ["E1S02"]

    def test_missing_visual_segment_raises(self):
        segments = [_script_plan_seg("E1S01", "甲"), _script_plan_seg("E1S02", "乙")]
        targets = _segment_targets(segments, ["E1S01", "E1S02"])
        with pytest.raises(ValueError, match="E1S02"):
            ScriptGenerator._merge_visual_layer(targets, [_visual_seg("E1S01")], 1)

    def test_visual_segment_outside_the_targets_raises(self):
        segments = [_script_plan_seg("E1S01", "甲"), _script_plan_seg("E1S02", "乙")]
        targets = _segment_targets(segments, ["E1S01"])
        with pytest.raises(ValueError, match="E1S02"):
            ScriptGenerator._merge_visual_layer(targets, [_visual_seg("E1S01"), _visual_seg("E1S02")], 1)

    def test_duplicate_visual_segment_raises(self):
        segments = [_script_plan_seg("E1S01", "甲")]
        targets = _segment_targets(segments, ["E1S01"])
        with pytest.raises(ValueError, match="E1S01"):
            ScriptGenerator._merge_visual_layer(targets, [_visual_seg("E1S01"), _visual_seg("E1S01")], 1)


class TestLoadNarrationScriptPlan:
    """Reading and validating the script_plan structured intermediate file script_plan_segments.json."""

    @staticmethod
    def _script_plan_path(sg: ScriptGenerator, episode: int) -> Path:
        return sg.project_path / "drafts" / f"episode_{episode}" / "script_plan_segments.json"

    def _write(self, sg: ScriptGenerator, episode: int, payload: dict) -> None:
        path = self._script_plan_path(sg, episode)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        _activate_project_artifacts(sg.project_path, episode)

    def test_loads_structured_segments_verbatim(self, tmp_path):
        sg = _bare_generator(tmp_path)
        self._write(
            sg,
            1,
            {
                "episode": 1,
                "segments": [
                    _script_plan_seg("E1S01", "第一段原文，逐字保留。", duration=6, brk=True),
                    _script_plan_seg("E1S02", "第二段原文！"),
                ],
            },
        )
        segments = sg._load_narration_script_plan(1, [4, 6, 8])
        assert [s["segment_id"] for s in segments] == ["E1S01", "E1S02"]
        assert segments[0]["novel_text"] == "第一段原文，逐字保留。"
        assert segments[0]["duration_seconds"] == 6
        assert segments[0]["segment_break"] is True

    def test_missing_json_without_legacy_md_raises(self, tmp_path):
        sg = _bare_generator(tmp_path)
        with pytest.raises(FileNotFoundError, match=re.escape("script_plan_segments.json")):
            sg._load_narration_script_plan(1, [4, 6, 8])

    def test_legacy_md_only_raises_rerun_hint(self, tmp_path):
        """Only the pre-structured old script_plan_segments.md exists: explicitly ask to rerun the split, without reading the
        old md.
        """
        sg = _bare_generator(tmp_path)
        legacy = sg.project_path / "drafts" / "episode_1" / "script_plan_segments.md"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text("| 片段 | 原文 |\n| G01 | 旧表 |", encoding="utf-8")
        with pytest.raises(FileNotFoundError, match="generate_script_plan"):
            sg._load_narration_script_plan(1, [4, 6, 8])

    def test_malformed_json_raises(self, tmp_path):
        sg = _bare_generator(tmp_path)
        path = self._script_plan_path(sg, 1)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(ValueError, match=r"script_plan_segments\.json parse failed"):
            sg._load_narration_script_plan(1, [4, 6, 8])

    def test_invalid_structure_missing_novel_text_raises(self, tmp_path):
        sg = _bare_generator(tmp_path)
        self._write(sg, 1, {"segments": [{"segment_id": "E1S01", "duration_seconds": 4}]})
        with pytest.raises(ValueError, match=r"script_plan_segments\.json structure validation failed"):
            sg._load_narration_script_plan(1, [4, 6, 8])

    def test_duplicate_segment_id_raises(self, tmp_path):
        sg = _bare_generator(tmp_path)
        self._write(sg, 1, {"segments": [_script_plan_seg("E1S01", "甲"), _script_plan_seg("E1S01", "乙")]})
        with pytest.raises(ValueError, match=r"duplicate segment_id"):
            sg._load_narration_script_plan(1, [4, 6, 8])

    def test_post_rewrite_collision_raises(self, tmp_path):
        """Original ids distinct but colliding after rewriting the episode prefix (E1S02 and E2S02 both become E2S02 in ep2)
        -> fail-loud.
        """
        sg = _bare_generator(tmp_path)
        self._write(sg, 2, {"segments": [_script_plan_seg("E1S02", "甲"), _script_plan_seg("E2S02", "乙")]})
        with pytest.raises(ValueError, match=r"segment_id duplicates after rewriting to episode=2"):
            sg._load_narration_script_plan(2, [4, 6, 8])

    def test_duration_outside_supported_raises(self, tmp_path):
        sg = _bare_generator(tmp_path)
        self._write(sg, 1, {"segments": [_script_plan_seg("E1S01", "甲", duration=5)]})  # 5 ∉ [4,6,8]
        with pytest.raises(ValueError, match="duration"):
            sg._load_narration_script_plan(1, [4, 6, 8])

    def test_empty_segments_raises(self, tmp_path):
        sg = _bare_generator(tmp_path)
        self._write(sg, 1, {"segments": []})
        with pytest.raises(ValueError, match=r"script_plan_segments\.json segments is empty"):
            sg._load_narration_script_plan(1, [4, 6, 8])

    def test_missing_asset_arrays_raises(self, tmp_path):
        """script_plan asset fields are required: omitting characters_in_segment/scenes/props -> fail-loud (no silent [])."""
        sg = _bare_generator(tmp_path)
        self._write(sg, 1, {"segments": [{"segment_id": "E1S01", "novel_text": "甲", "duration_seconds": 4}]})
        with pytest.raises(ValueError, match=r"script_plan_segments\.json structure validation failed"):
            sg._load_narration_script_plan(1, [4, 6, 8])

    def test_explicit_empty_asset_arrays_pass(self, tmp_path):
        """Writing [] explicitly when there are no assets is valid and passes validation."""
        sg = _bare_generator(tmp_path)
        self._write(sg, 1, {"segments": [_script_plan_seg("E1S01", "甲", characters=[], scenes=[], props=[])]})
        segments = sg._load_narration_script_plan(1, [4, 6, 8])
        assert segments[0]["characters_in_segment"] == []


class TestLoadReferenceScriptPlan:
    """Reading and validating the script_plan structured intermediate file script_plan_reference_units.json."""

    @staticmethod
    def _script_plan_path(sg: ScriptGenerator, episode: int) -> Path:
        return sg.project_path / "drafts" / f"episode_{episode}" / "script_plan_reference_units.json"

    @staticmethod
    def _generator(tmp_path: Path, project_extra: dict | None = None) -> ScriptGenerator:
        """Reference-to-video project: the canonical location of script_plan changes with generation_mode, and registration
        is located accordingly.
        """
        return _bare_generator(tmp_path, {"generation_mode": "reference_video", **(project_extra or {})})

    def _write(self, sg: ScriptGenerator, episode: int, payload: dict) -> None:
        path = self._script_plan_path(sg, episode)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        _activate_project_artifacts(sg.project_path, episode)

    @staticmethod
    def _unit(unit_id: str, *, duration: int = 6) -> dict:
        return {"unit_id": unit_id, "text": "甲走进屋子", "duration_seconds": duration}

    def test_loads_structured_units_verbatim(self, tmp_path):
        sg = self._generator(tmp_path)
        self._write(sg, 1, {"units": [self._unit("E1U01"), self._unit("E1U02", duration=8)]})
        units = sg._load_reference_script_plan(1, [4, 6, 8])
        assert [u["unit_id"] for u in units] == ["E1U01", "E1U02"]

    def test_duplicate_unit_id_raises(self, tmp_path):
        sg = self._generator(tmp_path)
        self._write(sg, 1, {"units": [self._unit("E1U01"), self._unit("E1U01")]})
        with pytest.raises(ValueError, match=r"duplicate unit_id"):
            sg._load_reference_script_plan(1, [4, 6, 8])

    def test_post_rewrite_collision_raises(self, tmp_path):
        """Original unit_ids distinct but colliding after rewriting the episode prefix (E1U01 and E2U01 both become E2U01 in
        ep2) -> fail-loud.

        Corresponds to the existing behavior of lib/script/script_generator.py::_add_metadata unconditionally rewriting
        the E\\d+ prefix before writing: if the LLM mixes episode prefixes in script_plan, it must be caught early on the
        script_plan read side, not left until the final script is silently written (same rule as
        _load_narration_script_plan / _load_drama_script_plan_content).
        """
        sg = self._generator(tmp_path)
        self._write(sg, 2, {"units": [self._unit("E1U01"), self._unit("E2U01")]})
        with pytest.raises(ValueError, match=r"unit_id duplicates after rewriting to episode=2"):
            sg._load_reference_script_plan(2, [4, 6, 8])

    def test_loading_preserves_duration_for_per_unit_admission(self, tmp_path):
        sg = self._generator(tmp_path)
        self._write(sg, 1, {"units": [self._unit("E1U01", duration=5)]})
        units = sg._load_reference_script_plan(1, [4, 6, 8])
        assert units[0]["duration_seconds"] == 5

    def test_strips_retired_duration_override_marker_and_persists(self, tmp_path):
        """The retired ``duration_override`` marker of existing drafts is stripped and written back in place; a second load
        no longer triggers it.
        """
        sg = self._generator(tmp_path)
        self._write(
            sg,
            1,
            {
                "units": [
                    {
                        "unit_id": "E1U01",
                        "text": "甲起身\n甲出门",
                        "duration_seconds": 4,
                        "duration_override": True,
                    }
                ]
            },
        )
        units = sg._load_reference_script_plan(1, [4, 6, 8])
        assert units[0]["duration_seconds"] == 4
        assert units[0]["text"] == "甲起身\n甲出门"

        on_disk = json.loads(self._script_plan_path(sg, 1).read_text(encoding="utf-8"))
        assert on_disk["units"][0]["duration_seconds"] == 4
        assert "duration_override" not in on_disk["units"][0]

        # Idempotent: a second load no longer rewrites the stored content.
        before_second_load = self._script_plan_path(sg, 1).read_bytes()
        sg._load_reference_script_plan(1, [4, 6, 8])
        assert self._script_plan_path(sg, 1).read_bytes() == before_second_load

    def test_migration_clamps_sum_to_supported_slot(self, tmp_path, caplog):
        """Existing duration outside the duration options -> snapped to an option by capacity semantics and written (here
        7 -> 8), with a warning recorded.
        """
        sg = self._generator(tmp_path)
        self._write(
            sg,
            1,
            {
                "units": [
                    {
                        "unit_id": "E1U01",
                        "text": "甲起身\n甲出门",
                        "duration_seconds": 7,
                        "duration_override": True,
                    }
                ]
            },
        )
        with caplog.at_level(logging.WARNING):
            units = sg._load_reference_script_plan(1, [4, 6, 8])
        assert units[0]["duration_seconds"] == 8
        assert any("duration consolidation migration" in r.message for r in caplog.records)

        on_disk = json.loads(self._script_plan_path(sg, 1).read_text(encoding="utf-8"))
        assert on_disk["units"][0]["duration_seconds"] == 8
        assert "duration_override" not in on_disk["units"][0]

    def test_empty_units_raises(self, tmp_path):
        sg = self._generator(tmp_path)
        self._write(sg, 1, {"units": []})
        with pytest.raises(ValueError, match=r"script_plan_reference_units\.json units is empty"):
            sg._load_reference_script_plan(1, [4, 6, 8])


def _write_ad_project(project_path: Path, *, generation_mode: str = "storyboard", products: dict | None = None):
    payload = {
        "schema_version": CURRENT_SCHEMA_VERSION,
        "title": "速干杯",
        "content_mode": "ad",
        "generation_mode": generation_mode,
        "target_duration": 30,
        "brief": "突出速干卖点",
        "overview": {"synopsis": "带货短片"},
        "characters": {"小美": {"description": "白领"}},
        "scenes": {},
        "props": {},
        "products": products
        if products is not None
        else {"速干杯": {"description": "随行杯", "selling_points": ["30 秒速干"]}},
        "style": "实拍",
        "style_description": "真实质感",
        "aspect_ratio": "9:16",
        "episodes": [{"episode": 1, "title": "", "script_file": "scripts/episode_1.json"}],
    }
    _write_json(project_path / "project.json", payload)


def _ad_shot(shot_id: str, *, duration: int = 4, section: str = "hook", voiceover: str = "口播") -> dict:
    return {
        "shot_id": shot_id,
        "section": section,
        "duration_seconds": duration,
        "voiceover_text": voiceover,
        "characters_in_shot": [],
        "scenes": [],
        "props": [],
        "products_in_shot": ["速干杯"],
        "image_prompt": {
            "scene": "速干杯特写" * 10,
            "composition": {"shot_type": "Close-up", "lighting": "柔和顶光", "ambiance": "清爽"},
        },
        "video_prompt": {
            "action": "水珠从杯壁滑落，杯身迅速恢复干爽" * 2,
            "camera_motion": "Static",
            "ambiance_audio": "水声",
            "dialogue": [],
        },
    }


class TestAdScriptGeneration:
    async def test_build_prompt_without_script_plan_uses_brief_and_products(self, tmp_path, video_request_facts):
        """Ad one-click generation does not go through the script_plan intermediate file: the prompt comes directly from
        brief + product info + ratio table.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path)

        generator = ScriptGenerator(project_path)
        prompt = await generator.build_prompt(1)

        assert "突出速干卖点" in prompt
        assert "速干杯" in prompt

    async def test_build_prompt_reference_path_uses_free_duration(self, tmp_path, video_request_facts):
        """Ad + reference_video: output video_units in the unified writing syntax directly, without persisting old shot
        fields.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path, generation_mode="reference_video")

        generator = ScriptGenerator(project_path)
        prompt = await generator.build_prompt(1)

        assert "突出速干卖点" in prompt
        assert "速干杯" in prompt
        assert "video unit" in prompt
        assert "不要输出 shots、section、shot_id" in prompt
        assert "@[名称]" in prompt

    async def test_build_prompt_uses_project_source_language(self, tmp_path, video_request_facts):
        """The ad prompt's voiced speech-rate conversion and output language must come from the project's source_language
        (same rule as drama/narration); non-Chinese projects must not fall back to Chinese/zh speech rate.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path)
        project_json_path = project_path / "project.json"
        payload = json.loads(project_json_path.read_text(encoding="utf-8"))
        payload["source_language"] = "en"
        _write_json(project_json_path, payload)

        generator = ScriptGenerator(project_path)
        prompt = await generator.build_prompt(1)

        # Output language rule locked to the project's source_language, not falling back to default Chinese
        assert "所有字符串值必须使用 en" in prompt
        assert "所有字符串值必须使用 中文" not in prompt

    async def test_build_prompt_uses_project_speech_rate_override(self, tmp_path, video_request_facts):
        """Top-level speech_rate_units_per_second in project.json must override the language default via the source of
        truth and land in the ad prompt's voiced conversion.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path)
        project_json_path = project_path / "project.json"
        payload = json.loads(project_json_path.read_text(encoding="utf-8"))
        payload["speech_rate_units_per_second"] = 7.5
        _write_json(project_json_path, payload)

        generator = ScriptGenerator(project_path)
        prompt = await generator.build_prompt(1)

        assert "口播长度按约 7.5 字/秒折算" in prompt

    @pytest.mark.parametrize("generation_mode", ["storyboard", "reference_video"])
    async def test_build_prompt_ends_with_optional_instructions_section(
        self, tmp_path, generation_mode, video_request_facts
    ):
        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path, generation_mode=generation_mode)
        generator = ScriptGenerator(project_path)

        plain = await generator.build_prompt(1)
        prompt = await generator.build_prompt(1, instructions="结尾给商品特写")

        assert "# 附加指令" not in plain
        assert prompt.endswith("\n\n# 附加指令\n结尾给商品特写")
        assert "\n\n\n# 附加指令" not in prompt

    async def test_build_prompt_tolerates_null_project_fields(self, tmp_path, video_request_facts):
        """Fields explicitly null after hand-editing project.json: prompt building normalizes them as empty values without
        raising AttributeError.
        """
        project_path = tmp_path / "projects" / "demo"
        _write_project_json(
            project_path,
            {
                "title": "速干杯",
                "content_mode": "ad",
                "generation_mode": "storyboard",
                "target_duration": 30,
                "brief": None,
                "overview": None,
                "characters": None,
                "scenes": None,
                "props": None,
                "products": None,
                "style": None,
                "style_description": None,
                "aspect_ratio": "9:16",
                "episodes": [{"episode": 1, "title": "", "script_file": "scripts/episode_1.json"}],
            },
        )

        generator = ScriptGenerator(project_path)
        prompt = await generator.build_prompt(1)

        assert isinstance(prompt, str)
        assert prompt

    async def test_generate_writes_ad_script_with_metadata(self, tmp_path, video_request_facts):
        """generate writes the ad script: shots skeleton, content_mode=ad."""
        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path)

        response = {
            "title": "速干杯短片",
            "shots": [
                _ad_shot("E1S01", duration=4, section="hook", voiceover="还在等杯子干？"),
                _ad_shot("E1S02", duration=6, section="demo", voiceover="30 秒，倒扣即干。"),
            ],
        }
        fake = _FakeTextGenerator(json.dumps(response, ensure_ascii=False))
        generator = ScriptGenerator(project_path, generator=fake)

        output_path = await generator.generate(1)

        saved = json.loads(output_path.read_text(encoding="utf-8"))
        assert saved["content_mode"] == "ad"
        assert saved["episode"] == 1
        assert [s["shot_id"] for s in saved["shots"]] == ["E1S01", "E1S02"]
        assert saved["shots"][0]["voiceover_text"] == "还在等杯子干？"

    async def test_generate_ad_storyboard_passes_enum_schema(self, tmp_path, video_request_facts):
        """Ad + storyboard: response_schema is the duration-enum subclass of AdEpisodeScript."""
        from lib.script.script_models import AdEpisodeScript

        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path)
        fake = _FakeTextGenerator(json.dumps({"foo": "bar"}))
        generator = ScriptGenerator(project_path, generator=fake)

        with pytest.raises(AdScriptRejected):
            await generator.generate(1)

        schema = fake.backend.last_request.response_schema
        assert isinstance(schema, type)
        assert issubclass(schema, AdEpisodeScript)
        duration_enums = [
            props["duration_seconds"].get("enum")
            for props in (d.get("properties", {}) for d in schema.model_json_schema().get("$defs", {}).values())
            if "duration_seconds" in props
        ]
        assert [4, 6, 8] in duration_enums

    async def test_generate_ad_reference_passes_free_range_schema(self, tmp_path, video_request_facts):
        """Ad + reference_video: response_schema only contains unit durations and bodies in the unified writing syntax."""
        from lib.script.script_models import AdReferenceFlatScript

        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path, generation_mode="reference_video")
        fake = _FakeTextGenerator(json.dumps({"foo": "bar"}))
        generator = ScriptGenerator(project_path, generator=fake)

        with pytest.raises(ValueError, match="ad reference script: structure validation failed"):
            await generator.generate(1)

        schema = fake.backend.last_request.response_schema
        assert schema is AdReferenceFlatScript
        field_schemas = [
            props["duration_seconds"]
            for props in (d.get("properties", {}) for d in schema.model_json_schema().get("$defs", {}).values())
            if "duration_seconds" in props
        ]
        assert any(fs.get("minimum") == 1 and fs.get("maximum") == 300 and "enum" not in fs for fs in field_schemas)

    async def test_generate_rewrites_wrong_episode_prefix_on_shot_ids(self, tmp_path, video_request_facts):
        """When the LLM writes a wrong episode prefix, it is rewritten to E1 as a fallback (ad is always a single episode)."""
        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path)
        response = {
            "title": "速干杯短片",
            "shots": [_ad_shot("E3S01", duration=4)],
        }
        fake = _FakeTextGenerator(json.dumps(response, ensure_ascii=False))
        generator = ScriptGenerator(project_path, generator=fake)

        output_path = await generator.generate(1)
        saved = json.loads(output_path.read_text(encoding="utf-8"))
        assert saved["shots"][0]["shot_id"] == "E1S01"


class TestAdParseResponseDriftRecovery:
    """Output tolerance when a proxy gateway does not enforce constrained decoding: enum style drift normalized + missing
    title fallback.

    Reproduces the failure shape captured by the 2026-07-13 diagnostic logs: the gemini proxy gateway output
    upper/lower snake-case enums (MEDIUM_SHOT / dolly_in), null dialogue and a missing top-level title, and all three
    generations failed at save_script structure validation. _parse_response must normalize such salvageable drift and
    let it through.
    """

    @staticmethod
    def _drifted_shot(shot_id: str, shot_type: str, camera_motion: str) -> dict:
        return {
            "shot_id": shot_id,
            "section": "hook",
            "duration_seconds": 3,
            "voiceover_text": "开场口播",
            "image_prompt": {
                "scene": "老伴在广场中央起舞",
                "composition": {"shot_type": shot_type, "lighting": "夕阳侧光", "ambiance": "人群环绕"},
            },
            "video_prompt": {
                "action": "旋转舞动",
                "camera_motion": camera_motion,
                "ambiance_audio": "广场音乐",
                "dialogue": None,
            },
        }

    def test_parse_response_recovers_drifted_payload_without_title(self, tmp_path):
        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path)
        generator = ScriptGenerator(project_path)

        llm_response = json.dumps(
            {
                "shots": [
                    self._drifted_shot("E1S01", "MEDIUM_SHOT", "ZOOM_OUT"),
                    self._drifted_shot("E1S02", "wide_shot", "dolly_in"),
                ]
            },
            ensure_ascii=False,
        )
        parsed = generator._parse_response(llm_response, 1)

        # Ledger title empty: the title stays empty, no derived "Episode N" is written
        assert parsed["title"] == ""
        first, second = parsed["shots"]
        assert first["image_prompt"]["composition"]["shot_type"] == "Medium Shot"
        assert first["video_prompt"]["camera_motion"] == "Zoom Out"
        assert first["video_prompt"]["dialogue"] == []
        # Values outside the vocabulary (wide_shot / dolly_in) are not semantically mapped; they degrade to a neutral
        # default
        assert second["image_prompt"]["composition"]["shot_type"] == "Medium Shot"
        assert second["video_prompt"]["camera_motion"] == "Static"

    def test_parse_response_keeps_model_title_when_present(self, tmp_path):
        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path)
        generator = ScriptGenerator(project_path)

        llm_response = json.dumps(
            {"title": "速干杯广场舞", "shots": [self._drifted_shot("E1S01", "Medium Shot", "Static")]},
            ensure_ascii=False,
        )
        parsed = generator._parse_response(llm_response, 1)
        assert parsed["title"] == "速干杯广场舞"


class TestAdQualityProbe:
    """Ad total duration deviation probe: logs WARN only, does not block or push to the frontend."""

    def _sg(self, tmp_path, *, target_duration: int = 30) -> ScriptGenerator:
        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path)
        sg = ScriptGenerator.__new__(ScriptGenerator)
        sg.generator = None
        sg.project_path = project_path
        sg.project_json = {
            "content_mode": "ad",
            "target_duration": target_duration,
            "generation_mode": "storyboard",
        }
        sg.content_mode = "ad"
        return sg

    def _script(self, durations: list[int]) -> dict:
        return {"shots": [_ad_shot(f"E1S{i:02d}", duration=d) for i, d in enumerate(durations, start=1)]}

    def test_drift_above_threshold_warns(self, tmp_path, caplog):
        sg = self._sg(tmp_path, target_duration=30)
        with caplog.at_level("WARNING", logger="lib.script.script_generator"):
            sg._quality_probe(self._script([4, 4]), episode=1)
        assert any("target_duration drift" in r.message for r in caplog.records)

    def test_drift_within_threshold_silent(self, tmp_path, caplog):
        sg = self._sg(tmp_path, target_duration=30)
        with caplog.at_level("WARNING", logger="lib.script.script_generator"):
            sg._quality_probe(self._script([4, 6, 6, 6, 4, 6]), episode=1)
        assert not any("target_duration drift" in r.message for r in caplog.records)

    def test_short_prompt_probe_covers_shots(self, tmp_path, caplog):
        sg = self._sg(tmp_path)
        script = self._script([4])
        script["shots"][0]["image_prompt"]["scene"] = "短"
        with caplog.at_level("WARNING", logger="lib.script.script_generator"):
            sg._quality_probe(script, episode=1)
        assert any("quality probe" in r.message and "E1S01" in r.message for r in caplog.records)

    async def test_save_not_blocked_by_drift(self, tmp_path, video_request_facts, caplog):
        """Saving still succeeds when the deviation exceeds the threshold (the probe only WARNs, does not raise or refuse)."""
        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path)
        response = {"title": "短片", "shots": [_ad_shot("E1S01", duration=4)]}
        fake = _FakeTextGenerator(json.dumps(response, ensure_ascii=False))
        generator = ScriptGenerator(project_path, generator=fake)

        with caplog.at_level("WARNING", logger="lib.script.script_generator"):
            output_path = await generator.generate(1)

        assert output_path.exists()
        assert any("target_duration drift" in r.message for r in caplog.records)


class TestAdAspectRatioFallback:
    def test_ad_without_aspect_ratio_falls_back_to_portrait(self, tmp_path):
        """An ad project missing aspect_ratio falls back to 9:16 portrait (same as the creation wizard default)."""
        sg = ScriptGenerator.__new__(ScriptGenerator)
        sg.generator = None
        sg.project_path = tmp_path
        sg.project_json = {"content_mode": "ad"}
        sg.content_mode = "ad"
        assert sg._resolve_aspect_ratio() == "9:16"


class TestAdReferenceSkeletonUnity:
    """Ad + reference_video generates self-contained video_units without a generation mode marker."""

    async def test_generate_ad_reference_script_carries_no_generation_mode(self, tmp_path):
        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path, generation_mode="reference_video")
        response = {
            "title": "速干杯短片",
            "units": [
                {"duration_seconds": 7, "text": "镜头1：@[速干杯] 表面的水珠迅速滑落"},
                {"duration_seconds": 5, "text": "镜头1：@[小美] 举起 @[速干杯]\n@[小美]：{现在就试试。}"},
            ],
        }
        fake = _FakeTextGenerator(json.dumps(response, ensure_ascii=False))
        generator = ScriptGenerator(project_path, generator=fake)

        output_path = await generator.generate(1)
        saved = json.loads(output_path.read_text(encoding="utf-8"))

        assert "generation_mode" not in saved
        assert saved["content_mode"] == "ad"
        assert "shots" not in saved
        assert "reference_units" not in saved
        assert [unit["unit_id"] for unit in saved["video_units"]] == ["E1U1", "E1U2"]
        # References are not stored: the body is the single source of truth, and `@[name]` is derived by the read side.
        assert "references" not in saved["video_units"][0]
        assert "@[速干杯]" in saved["video_units"][0]["text"]

    async def test_generate_ad_reference_preserves_mixed_speech_and_marks_replan(self, tmp_path):
        project_path = tmp_path / "projects" / "demo"
        _write_ad_project(project_path, generation_mode="reference_video")
        text = "镜头1：@[小美] 举起 @[速干杯]\n@[小美]：{试试这一杯。}\n{旁白补充卖点。}"
        fake = _FakeTextGenerator(
            json.dumps({"title": "混合发声", "units": [{"duration_seconds": 8, "text": text}]}, ensure_ascii=False)
        )
        generator = ScriptGenerator(project_path, generator=fake)

        output_path = await generator.generate(1)
        unit = json.loads(output_path.read_text(encoding="utf-8"))["video_units"][0]

        assert unit["needs_replan"] is True
        assert "@[小美]：{试试这一杯。}" in unit["text"]
        assert "{旁白补充卖点。}" in unit["text"]
