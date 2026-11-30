"""Tests for the ScriptGenerator reference_video branch.

Prompt authoring reads only the final script's video_units: by default it rewrites the bodies of units with
pending-authoring marks; ``entry_ids`` limits the scope and ``rewrite`` rewrites explicitly; the script plan is only
read in the content review conversion (``materialize_script_plan``).
"""

import json as _json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from lib.artifacts.artifact_activation import activate_artifact_target_state
from lib.config.resolver import ConfigResolver
from lib.episode.episode_paths import (
    REFERENCE_VIDEO_PROMPT_AUTHORING_QUARANTINE_FILENAME,
    REFERENCE_VIDEO_SCRIPT_PLAN_QUARANTINE_FILENAME,
    episode_drafts_dir,
)
from lib.generation.video_request_facts import VideoRequestFactsError, VideoRequestFactsFailure
from lib.project.project_manager import ProjectManager
from lib.project.project_schema import CURRENT_PROJECT_SCHEMA_VERSION
from lib.script import script_review
from lib.script.reference_video.draft_validation import DraftViolation
from lib.script.reference_video.request_projection import configured_reference_request_facts
from lib.script.reference_video.text_parser import extract_mentions
from lib.script.reference_video.unit_capabilities import evaluate_reference_unit_capabilities
from lib.script.script_generator import (
    PlanningVideoFacts,
    PromptAuthoringUnitRejected,
    ScriptGenerator,
    UnitDurationOffTier,
)
from tests.factories import make_video_request_facts

SCRIPT_PLAN_UNIT = {"unit_id": "E1U01", "text": "@[主角] 推开 @[酒馆] 的门", "duration_seconds": 4}
SCRIPT_PLAN_UNITS_JSON = _json.dumps({"units": [SCRIPT_PLAN_UNIT]}, ensure_ascii=False)


def _prompt_authoring_response(*texts: str, title: str = "t") -> str:

    return _json.dumps(
        {"title": title, "units": [{"unit_id": f"E1U{i:02}", "text": t} for i, t in enumerate(texts, 1)]},
        ensure_ascii=False,
    )


def _fake_prompt_authoring_generator(*texts: str, first_id: str = "E1U01") -> MagicMock:
    generator = MagicMock()
    generator.model = "mock"
    data = _json.loads(_prompt_authoring_response(*texts))
    data["units"][0]["unit_id"] = first_id
    generator.generate = AsyncMock(return_value=MagicMock(text=_json.dumps(data)))
    return generator


def _idle_generator() -> MagicMock:
    """A text generation double whose call can be asserted: cases use it to tell that interception happened before the
    paid call.
    """
    generator = MagicMock()
    generator.model = "mock"
    generator.generate = AsyncMock()
    return generator


#: Valid prompt authoring corresponding to ``SCRIPT_PLAN_UNIT``: no dialogue to change.
PROMPT_AUTHORING_UNIT_TEXT = "镜头1：中景，平视。@[主角] 推开 @[酒馆] 的门，侧身跨过门槛。"


def _activate_project_artifacts(project_dir: Path, episode: int = 1) -> None:
    """After filling in the episode's provenance inputs, do a full artifact activation on the project.

    The artifact manifest is the only rule for reading generated artifacts: being on disk does not mean registered, and
    an unregistered script_plan cannot enter conversion. ``episode`` only decides which episode's
    ``source/episode_{episode}.txt`` is filled in; the registration scope is the whole project.
    """
    source = project_dir / "source" / f"episode_{episode}.txt"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("原文", encoding="utf-8")
    activate_artifact_target_state(project_dir, bump_schema=False)


def _claim_character_sheet(project_dir: Path, name: str) -> None:
    """Write an asset sheet for a registered character and claim it via artifact activation: only then are units whose
    body mentions it bucketed as r2v.
    """
    sheet = project_dir / "characters" / f"{name}.png"
    sheet.parent.mkdir(parents=True, exist_ok=True)
    sheet.write_bytes(b"png")
    project_file = project_dir / "project.json"
    project = _json.loads(project_file.read_text(encoding="utf-8"))
    project["characters"].setdefault(name, {"description": "d"})["character_sheet"] = f"characters/{name}.png"
    project_file.write_text(_json.dumps(project, ensure_ascii=False), encoding="utf-8")
    _activate_project_artifacts(project_dir)


def _write_script_plan(project_dir: Path, payload: str, episode: int = 1) -> None:
    """Write a formal script_plan and register it in the artifact manifest."""
    path = project_dir / "drafts" / f"episode_{episode}" / "script_plan_reference_units.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")
    _activate_project_artifacts(project_dir, episode)


def _script_path(project: Path) -> Path:
    return project / "scripts" / "episode_1.json"


def _write_formal_units(project_dir: Path, units: list[dict[str, Any]], *, title: str = "第1集") -> Path:
    """Write a final script via the unified write entry; units carry the pending-authoring mark by default, except those
    given ``pending_authoring`` explicitly.
    """
    project = _json.loads((project_dir / "project.json").read_text(encoding="utf-8"))
    script = {
        "title": title,
        "episode": 1,
        "content_mode": project["content_mode"],
        "novel": {"title": project["title"], "chapter": "第1集"},
        "video_units": [{"pending_authoring": True, **unit} for unit in units],
    }
    return ProjectManager.for_project_dir(project_dir).save_script(project_dir.name, script, "episode_1.json")


def _formal_units(project_dir: Path) -> dict[str, dict[str, Any]]:
    script = _json.loads(_script_path(project_dir).read_text(encoding="utf-8"))
    return {unit["unit_id"]: unit for unit in script["video_units"]}


@pytest.fixture(autouse=True)
def reference_request_facts(set_video_request_facts):
    """Duration options in this module always come from video request facts: by default both buckets share (4, 6, 8);
    cases needing different or failing buckets override in place.
    """
    set_video_request_facts(make_video_request_facts(route="reference_video", generation_type="i2v"))


async def _materialize(generator: ScriptGenerator, episode: int = 1):
    """Do the content review conversion with the current plan and current final script as acknowledged objects; when the
    plan is absent the loader errors first.
    """
    plan_path = generator.project_path / "drafts" / f"episode_{episode}" / "script_plan_reference_units.json"
    script_path = generator.project_path / "scripts" / f"episode_{episode}.json"
    return await generator.materialize_script_plan(
        episode,
        expected_plan_revision=script_review.content_fingerprint(plan_path) or "",
        expected_script_fingerprint=script_review.content_fingerprint(script_path),
        project_update=lambda _project: None,
    )


def _write_reference_project(
    tmp_path: Path, *, video_backend: str, content_mode: str = "narration", resolution: str | None = None
) -> Path:
    """Build a minimal reference-to-video project with a script plan.

    ``video_backend`` / ``resolution`` are only the project's self-declared identity; the duration options planning
    reads come from the video request facts each case provides.
    """
    project_dir = tmp_path / "projects" / "proj"
    project_dir.mkdir(parents=True)
    (project_dir / "project.json").write_text(
        """{
          "schema_version": __SCHEMA__,
          "title": "t",
          "content_mode": "__MODE__",
          "generation_mode": "reference_video",
          "video_backend": "__BACKEND__",
          "overview": {"synopsis": "s", "genre": "g", "theme": "th", "world_setting": "w"},
          "style": "国漫",
          "style_description": "水墨",
          "characters": {"主角": {"description": "d"}},
          "scenes": {"酒馆": {"description": "d"}},
          "props": {},
          "episodes": [
            {"episode": 1, "title": "t1", "script_file": "scripts/episode_1.json",
             "generation_mode": "reference_video"}
          ]
        }""".replace("__SCHEMA__", str(CURRENT_PROJECT_SCHEMA_VERSION))
        .replace("__BACKEND__", video_backend)
        .replace("__MODE__", content_mode),
        encoding="utf-8",
    )
    if resolution is not None:
        project_file = project_dir / "project.json"
        project = _json.loads(project_file.read_text(encoding="utf-8"))
        project["model_settings"] = {video_backend: {"resolution": resolution}}
        project_file.write_text(_json.dumps(project, ensure_ascii=False), encoding="utf-8")
    _write_script_plan(project_dir, SCRIPT_PLAN_UNITS_JSON)
    return project_dir


@pytest.fixture
def plan_only_reference_project(tmp_path: Path) -> Path:
    """A project with only a script plan and no final script yet: the input of the content review conversion."""
    return _write_reference_project(tmp_path, video_backend="vidu/vidu2.0", resolution="1080p")


@pytest.fixture
def reference_project(plan_only_reference_project: Path) -> Path:
    """A project whose final script has one unit pending authoring (``SCRIPT_PLAN_UNIT``)."""
    _write_formal_units(plan_only_reference_project, [SCRIPT_PLAN_UNIT])
    return plan_only_reference_project


@pytest.fixture
def wide_tier_reference_project(tmp_path: Path) -> Path:
    """Project for cases where the two buckets have different options: r2v 3-16 seconds, i2v 1-16 seconds, with facts
    provided per bucket by each case.

    Reference image constraints only narrow, so "with-image options stricter than without" is the only meaningful
    direction. Each case writes its own final script.
    """
    return _write_reference_project(tmp_path, video_backend="vidu/viduq3-turbo")


@pytest.mark.asyncio
async def test_build_prompt_renders_pending_formal_units(reference_project: Path):
    gen = ScriptGenerator(reference_project)
    prompt = await gen.build_prompt(episode=1)
    # The body of the pending unit in the final script enters the prompt verbatim, together with the unit duration
    assert "@[主角] 推开 @[酒馆] 的门" in prompt
    assert "（时长 4s）" in prompt
    assert "E1U01" in prompt


@pytest.mark.asyncio
async def test_prompt_authoring_ignores_the_script_plan(reference_project: Path):
    """Authoring reads only the final script: with the script plan missing, or disagreeing with the final script,
    authoring proceeds as usual.
    """
    plan = reference_project / "drafts" / "episode_1" / "script_plan_reference_units.json"
    plan.write_text(
        _json.dumps({"units": [{"unit_id": "E1U09", "text": "规划里另一段正文", "duration_seconds": 8}]}),
        encoding="utf-8",
    )
    prompt = await ScriptGenerator(reference_project).build_prompt(episode=1)
    assert "@[主角] 推开 @[酒馆] 的门" in prompt
    assert "规划里另一段正文" not in prompt

    plan.unlink()
    out = await ScriptGenerator(
        reference_project, generator=_fake_prompt_authoring_generator(PROMPT_AUTHORING_UNIT_TEXT)
    ).generate(episode=1)
    assert _formal_units(reference_project)["E1U01"]["text"] == PROMPT_AUTHORING_UNIT_TEXT
    assert out == _script_path(reference_project)


@pytest.mark.asyncio
async def test_reference_prompt_authoring_ends_with_instructions_on_both_paths(reference_project: Path):
    gen = ScriptGenerator(reference_project)
    assert "# 附加指令" not in await gen.build_prompt(episode=1)
    preview = await gen.build_prompt(episode=1, instructions="多给人物面部特写")
    assert preview.endswith("逐 unit 产出。\n\n# 附加指令\n多给人物面部特写")

    fake_generator = _fake_prompt_authoring_generator(PROMPT_AUTHORING_UNIT_TEXT)
    await ScriptGenerator(reference_project, generator=fake_generator).generate(
        episode=1, instructions="多给人物面部特写"
    )
    assert fake_generator.generate.await_args.args[0].prompt == preview


@pytest.mark.asyncio
async def test_script_generator_uses_reference_schema_on_generate(reference_project: Path):

    fake_generator = _fake_prompt_authoring_generator(PROMPT_AUTHORING_UNIT_TEXT)

    out = await ScriptGenerator(reference_project, generator=fake_generator).generate(episode=1)

    data = _json.loads(out.read_text(encoding="utf-8"))
    # A reference-to-video script's content_mode inherits the project-level narration/drama; generation mode is a
    # project-level fact, and the script stores no generation mode marker.
    assert data["content_mode"] == "narration"
    assert "generation_mode" not in data
    # Episode total duration is not stored: it is a derived per-unit sum computed by the project summary on read
    assert "duration_seconds" not in data
    assert len(data["video_units"]) == 1
    unit = data["video_units"][0]
    assert unit["unit_id"] == "E1U01"
    assert unit["duration_seconds"] == 4
    assert unit["text"].startswith("镜头1：中景，平视。")
    assert "pending_authoring" not in unit
    assert extract_mentions(unit["text"]) == ["主角", "酒馆"]

    # response_schema is flat and does not contain duration_seconds -- the LLM is not asked to write durations
    schema = fake_generator.generate.await_args.args[0].response_schema
    assert "unit_id" in str(schema.model_json_schema())
    assert "duration_seconds" not in _json.dumps(schema.model_json_schema())


@pytest.mark.asyncio
async def test_prompt_authoring_rewrites_only_pending_units(reference_project: Path):
    """Authored units without the mark stay byte-identical; only bodies of pending units are rewritten, other fields kept
    as is.
    """
    authored = {
        "unit_id": "E1U01",
        "text": "镜头1：远景。@[主角] 站在 @[酒馆] 门口。",
        "duration_seconds": 4,
        "note": "用户备注",
        "pending_authoring": False,
    }
    pending = {
        "unit_id": "E1U02",
        "text": "@[主角] 走进 @[酒馆]",
        "duration_seconds": 4,
        "note": "新增单元",
        "source_text": "他推门走进酒馆。",
    }
    _write_formal_units(reference_project, [authored, pending])
    before = _formal_units(reference_project)

    rewritten: list[str] = []
    new_text = "镜头1：中景。@[主角] 走进 @[酒馆]，环顾四周。"
    fake_generator = _fake_prompt_authoring_generator(new_text, first_id="E1U02")
    await ScriptGenerator(reference_project, generator=fake_generator).generate(
        episode=1, rewritten_entry_ids=rewritten
    )

    assert rewritten == ["E1U02"]
    prompt = fake_generator.generate.await_args.args[0].prompt
    assert "@[主角] 走进 @[酒馆]" in prompt
    after = _formal_units(reference_project)
    assert _json.dumps(after["E1U01"], sort_keys=True) == _json.dumps(before["E1U01"], sort_keys=True)
    assert after["E1U02"] == {
        "unit_id": "E1U02",
        "text": new_text,
        "duration_seconds": 4,
        "note": "新增单元",
        "source_text": "他推门走进酒馆。",
    }


@pytest.mark.asyncio
async def test_prompt_authoring_without_pending_units_skips_the_model(reference_project: Path):
    _write_formal_units(reference_project, [{**SCRIPT_PLAN_UNIT, "pending_authoring": False}])
    before = _script_path(reference_project).read_bytes()
    generator = _idle_generator()

    rewritten: list[str] = ["stale"]
    out = await ScriptGenerator(reference_project, generator=generator).generate(
        episode=1, rewritten_entry_ids=rewritten
    )

    assert out == _script_path(reference_project)
    assert rewritten == []
    generator.generate.assert_not_awaited()
    assert _script_path(reference_project).read_bytes() == before


@pytest.mark.asyncio
async def test_entry_ids_rewrite_an_authored_unit_keeping_other_fields(reference_project: Path):
    authored = {**SCRIPT_PLAN_UNIT, "text": "镜头1：远景。@[主角] 推开 @[酒馆] 的门。", "note": "保留"}
    _write_formal_units(reference_project, [{**authored, "pending_authoring": False}])

    await ScriptGenerator(
        reference_project, generator=_fake_prompt_authoring_generator(PROMPT_AUTHORING_UNIT_TEXT)
    ).generate(
        episode=1,
        entry_ids=["E1U01"],
        rewrite=True,
        overwrite_revision=script_review.content_fingerprint(reference_project / "scripts" / "episode_1.json"),
    )

    unit = _formal_units(reference_project)["E1U01"]
    assert unit == {"unit_id": "E1U01", "text": PROMPT_AUTHORING_UNIT_TEXT, "duration_seconds": 4, "note": "保留"}


@pytest.mark.asyncio
async def test_prompt_authoring_rejects_formal_duration_outside_effective_tiers(
    reference_project: Path, set_video_request_facts
):
    """The full option set [4, 6, 8] is narrowed to [4] by the resolution constraint: an 8-second unit in the final script
    is no longer valid. It must not be silently snapped and written; it must fail loud and point to the timeline.

    Interception must happen before the TextBackend call: when neither the with-reference nor the without-reference
    effective options accept the duration, this authoring is bound to fail; catching it only at output parsing means
    the user has already paid for it.
    """
    set_video_request_facts(
        make_video_request_facts(
            route="reference_video", generation_type="i2v", supported_durations=(4, 6, 8), allowed_durations=(4,)
        )
    )
    _write_formal_units(
        reference_project,
        [
            {**SCRIPT_PLAN_UNIT, "pending_authoring": False},
            {**SCRIPT_PLAN_UNIT, "unit_id": "E1U04", "duration_seconds": 8},
        ],
    )
    generator = _idle_generator()

    gen = ScriptGenerator(reference_project, generator=generator)
    with pytest.raises(PromptAuthoringUnitRejected, match=r"not in the active duration tiers.*timeline") as exc_info:
        await gen.generate(episode=1)
    generator.generate.assert_not_awaited()
    # Classified as an input to fix; the unit is named by its UI position (the 2nd), with the current duration and the
    # available options.
    assert (exc_info.value.code, exc_info.value.params) == (
        "prompt_authoring_duration_off_tier",
        {"unit_id": "E1U04", "position": 2, "duration_seconds": 8, "tiers": "4"},
    )


@pytest.mark.asyncio
async def test_no_image_five_second_unit_uses_i2v_facts_through_conversion_and_authoring(
    tmp_path: Path, set_video_request_facts
):
    project = _write_reference_project(tmp_path, video_backend="gemini-aistudio/veo-3.1-generate-preview")
    _write_script_plan(
        project,
        _json.dumps(
            {
                "units": [
                    {
                        "unit_id": "E1U01",
                        "text": "镜头1：空镜，街道渐亮。",
                        "duration_seconds": 5,
                        "source_text": "原文",
                    }
                ]
            },
            ensure_ascii=False,
        ),
    )
    set_video_request_facts(
        make_video_request_facts(
            route="reference_video",
            generation_type="i2v",
            provider_id="ark",
            model_id="doubao-seedance-2-0-260128",
            supported_durations=tuple(range(4, 16)),
            allowed_durations=tuple(range(4, 16)),
        )
    )

    generator = ScriptGenerator(
        project,
        generator=_fake_prompt_authoring_generator("镜头1：远景，晨光照亮空旷街道。", first_id="E1U1"),
    )

    await _materialize(generator)
    await generator.generate(episode=1)

    assert _formal_units(project)["E1U1"]["duration_seconds"] == 5


@pytest.mark.asyncio
async def test_no_image_conversion_rejects_unavailable_i2v_even_when_r2v_accepts_duration(
    tmp_path: Path, set_video_request_facts
):
    project = _write_reference_project(tmp_path, video_backend="gemini-aistudio/veo-3.1-generate-preview")
    _write_script_plan(
        project,
        _json.dumps({"units": [{"unit_id": "E1U01", "text": "镜头1：空镜，街道渐亮。", "duration_seconds": 8}]}),
    )
    set_video_request_facts(
        {
            "r2v": make_video_request_facts(route="reference_video", generation_type="r2v"),
            "i2v": VideoRequestFactsFailure("reference_capability_unavailable", (("capability", "i2v"),)),
        }
    )

    with pytest.raises(VideoRequestFactsError) as exc:
        await _materialize(ScriptGenerator(project))

    assert exc.value.code == "reference_capability_unavailable"
    assert not _script_path(project).exists()


@pytest.mark.asyncio
async def test_script_generator_narrows_duration_tiers_per_unit_not_episode_wide(
    wide_tier_reference_project: Path, set_video_request_facts
):
    """In the same episode one unit has reference images (narrowed to 3-16 seconds) and the other has none (still
    1-16 seconds): the latter's already valid 2 seconds must not be changed to 3 because of the former's narrowing --
    snapping must recompute the effective options from each unit's own reference image state, not apply the coarse
    set narrowed by an episode-level any(...).
    """
    set_video_request_facts(
        make_video_request_facts(
            route="reference_video",
            generation_type="i2v",
            supported_durations=tuple(range(1, 17)),
            allowed_durations=tuple(range(1, 17)),
        )
    )
    project = wide_tier_reference_project
    _write_formal_units(
        project,
        [
            {"unit_id": "E1U01", "text": "@[主角] 推门", "duration_seconds": 3},
            {"unit_id": "E1U02", "text": "空镜", "duration_seconds": 2},
        ],
    )

    fake_generator = _fake_prompt_authoring_generator("镜头1：中景。@[主角] 推门", "镜头1：空镜，风吹过门廊")
    gen = ScriptGenerator(project, generator=fake_generator)
    await gen.generate(episode=1)

    units_by_id = _formal_units(project)
    assert units_by_id["E1U01"]["duration_seconds"] == 3
    # Not changed along by the narrowing of the other unit with images
    assert units_by_id["E1U02"]["duration_seconds"] == 2


@pytest.mark.asyncio
async def test_script_generator_takes_duration_tier_from_final_output_references(
    wide_tier_reference_project: Path, set_video_request_facts
):
    """The unit's current body has references (with-image options start at 3 seconds, 2 seconds not included), and the
    authoring output drops the references (falling back to the text-only options 1-16 seconds, where 2 seconds is
    valid): snapping must recompute from the final references state, not the pre-rewrite body state.
    """
    set_video_request_facts(
        make_video_request_facts(
            route="reference_video",
            generation_type="i2v",
            supported_durations=tuple(range(1, 17)),
            allowed_durations=tuple(range(1, 17)),
        )
    )
    project = wide_tier_reference_project
    _write_formal_units(project, [{"unit_id": "E1U01", "text": "@[主角] 推门", "duration_seconds": 2}])

    fake_generator = _fake_prompt_authoring_generator("镜头1：空镜，门廊在风里轻响")
    gen = ScriptGenerator(project, generator=fake_generator)
    await gen.generate(episode=1)

    unit = _formal_units(project)["E1U01"]
    assert extract_mentions(unit["text"]) == []
    assert unit["duration_seconds"] == 2


@pytest.mark.asyncio
async def test_prompt_authoring_takes_the_i2v_tier_for_a_registered_reference_without_image(
    wide_tier_reference_project: Path, set_video_request_facts, db_factory
):
    """Prompt authoring snaps by the bucket of available reference images: a registered reference without an image puts
    the unit in i2v, the same as the content review panel and execution; 2 seconds is valid within the i2v options
    (1-16 seconds) and is not judged off-option by the r2v options (3-16 seconds) and stored as a draft just because
    the body has `@`.
    """
    set_video_request_facts(
        make_video_request_facts(
            route="reference_video",
            generation_type="i2v",
            supported_durations=tuple(range(1, 17)),
            allowed_durations=tuple(range(1, 17)),
        )
    )
    project = wide_tier_reference_project
    _write_formal_units(project, [{"unit_id": "E1U01", "text": "@[主角] 推门", "duration_seconds": 2}])
    resolver = ConfigResolver(db_factory)
    gen = ScriptGenerator(
        project, generator=_fake_prompt_authoring_generator("镜头1：中景。@[主角] 推门"), config_resolver=resolver
    )

    await gen.generate(episode=1)

    unit = _formal_units(project)["E1U01"]
    assert "@[主角]" in unit["text"]
    assert unit["duration_seconds"] == 2
    (capability,) = await evaluate_reference_unit_capabilities(
        gen.project_json, project, [unit], request_facts=configured_reference_request_facts(gen.project_json, resolver)
    )
    assert capability.generation_type == "i2v"


@pytest.mark.asyncio
async def test_conversion_requires_i2v_facts_for_a_registered_reference_without_image(
    plan_only_reference_project: Path, set_video_request_facts
):
    """Content review conversion buckets a unit with a registered reference without image as i2v: refuse when i2v facts
    cannot be resolved, instead of borrowing the r2v options to pass a plan that cannot be executed.
    """
    set_video_request_facts(VideoRequestFactsFailure("reference_capability_unavailable", (("capability", "i2v"),)))

    with pytest.raises(VideoRequestFactsError) as exc:
        await _materialize(ScriptGenerator(plan_only_reference_project))

    assert exc.value.code == "reference_capability_unavailable"
    assert not _script_path(plan_only_reference_project).exists()


@pytest.mark.asyncio
async def test_prompt_authoring_reads_the_r2v_tier_for_a_unit_with_a_usable_reference(
    reference_project: Path, set_video_request_facts
):
    """带可用参考图的单元按 r2v 桶的事实取档：r2v 收窄到 [4]、i2v 仍是 [4, 8] 时，8 秒在付费调用前不拦
    （去掉引用就能合法落地），编写输出保留引用后按 r2v 档位判越档，保留原正文与时长。
    """
    set_video_request_facts(
        {
            "r2v": make_video_request_facts(
                route="reference_video", generation_type="r2v", supported_durations=(4, 8), allowed_durations=(4,)
            ),
            "i2v": make_video_request_facts(
                route="reference_video", generation_type="i2v", supported_durations=(4, 8), allowed_durations=(4, 8)
            ),
        }
    )
    _claim_character_sheet(reference_project, "主角")
    _write_formal_units(reference_project, [{**SCRIPT_PLAN_UNIT, "duration_seconds": 8}])
    generator = _fake_prompt_authoring_generator(PROMPT_AUTHORING_UNIT_TEXT)

    gen = ScriptGenerator(reference_project, generator=generator)
    with pytest.raises(ValueError, match="not among the currently available durations"):
        await gen.generate(episode=1)

    assert generator.generate.await_count == 2
    assert _formal_units(reference_project)["E1U01"]["duration_seconds"] == 8
    assert not (
        episode_drafts_dir(reference_project, 1) / REFERENCE_VIDEO_PROMPT_AUTHORING_QUARANTINE_FILENAME
    ).exists()


@pytest.mark.asyncio
async def test_script_generator_ignores_unknown_authoring_units(reference_project: Path):

    gen = ScriptGenerator(
        reference_project, generator=_fake_prompt_authoring_generator(PROMPT_AUTHORING_UNIT_TEXT, "镜头1：多出来的一段")
    )
    await gen.generate(episode=1)
    assert list(_formal_units(reference_project)) == ["E1U01"]


@pytest.mark.asyncio
async def test_script_generator_rejects_prompt_authoring_dialogue_rewrite(reference_project: Path):
    """Canonical dialogue lines stay verbatim: prompt_authoring changing words fails, rather than silently accepting
    dialogue rewritten to "suit the visuals".
    """
    _write_formal_units(reference_project, [{**SCRIPT_PLAN_UNIT, "text": "@[主角] 推门\n@[主角]：{我来了。}"}])
    gen = ScriptGenerator(
        reference_project,
        generator=_fake_prompt_authoring_generator("镜头1：中景。@[主角] 推门跨入\n@[主角]：{我到了。}"),
    )
    with pytest.raises(ValueError, match="dialogue line"):
        await gen.generate(episode=1)


@pytest.mark.asyncio
async def test_script_generator_accepts_prompt_authoring_expansion_keeping_dialogue(reference_project: Path):
    """Visual descriptions expanded freely with dialogue kept verbatim -> passes, and dialogue speakers are excluded from
    the reference images.
    """
    _write_formal_units(reference_project, [{**SCRIPT_PLAN_UNIT, "text": "@[主角] 推门\n@[主角]：{我来了。}"}])
    gen = ScriptGenerator(
        reference_project,
        generator=_fake_prompt_authoring_generator(
            "镜头1：中景，平视。@[主角] 推开 @[酒馆] 的门，跨过门槛\n@[主角]：{我来了。}"
        ),
    )
    await gen.generate(episode=1)
    assert extract_mentions(_formal_units(reference_project)["E1U01"]["text"]) == ["主角", "酒馆"]


@pytest.mark.asyncio
async def test_script_generator_rejects_prompt_authoring_unregistered_mention(reference_project: Path):
    """Mentions added by prompt_authoring also go through registration checks: unregistered asset names must not slip
    into the body.
    """
    gen = ScriptGenerator(
        reference_project, generator=_fake_prompt_authoring_generator("镜头1：@[主角] 与 @[路人乙] 对视")
    )
    with pytest.raises(ValueError, match="unregistered"):
        await gen.generate(episode=1)


@pytest.mark.asyncio
async def test_prompt_authoring_keeps_an_unregistered_speaker_from_the_formal_unit(reference_project: Path):
    """A speaker chosen as "do not register" at confirmation stays in the final body: prompt authoring keeps it verbatim
    and does not refuse it for being unregistered.
    """
    _write_formal_units(reference_project, [{**SCRIPT_PLAN_UNIT, "text": "路人 拦住 @[主角]\n@[路人]{借过。}"}])
    gen = ScriptGenerator(
        reference_project,
        generator=_fake_prompt_authoring_generator("镜头1：中景。路人 拦住 @[主角] 的去路\n@[路人]{借过。}"),
    )

    await gen.generate(episode=1)

    assert _formal_units(reference_project)["E1U01"]["text"].endswith("@[路人]{借过。}")


@pytest.mark.asyncio
async def test_prompt_authoring_refuses_a_speaker_the_formal_unit_did_not_have(reference_project: Path):
    _write_formal_units(reference_project, [{**SCRIPT_PLAN_UNIT, "text": "@[主角] 推门\n@[主角]{我来了。}"}])
    gen = ScriptGenerator(
        reference_project,
        generator=_fake_prompt_authoring_generator("镜头1：@[主角] 推门\n@[主角]{我来了。}\n@[路人乙]{谁？}"),
    )

    with pytest.raises(ValueError, match="speakers not registered"):
        await gen.generate(episode=1)


@pytest.mark.parametrize("i2v_limit", [1, 2])
async def test_prompt_authoring_only_retries_a_speaker_limit_when_another_bucket_can_fit(
    reference_project: Path, set_video_request_facts, i2v_limit: int
) -> None:
    set_video_request_facts(
        {
            bucket: make_video_request_facts(
                route="reference_video",
                generation_type=bucket,
                voice_consistency="native",
                max_reference_audio_count=limit,
            )
            for bucket, limit in (("r2v", 1), ("i2v", i2v_limit))
        }
    )
    _claim_character_sheet(reference_project, "主角")
    text = "@[主角] 推门\n@[主角]{来了。}\n@[路人]{好。}"
    _write_formal_units(reference_project, [{**SCRIPT_PLAN_UNIT, "text": text}])
    generator = _fake_prompt_authoring_generator(text)
    gen = ScriptGenerator(reference_project, generator=generator)
    with pytest.raises(ValueError, match="speakers"):
        await gen.generate(episode=1)
    assert generator.generate.await_count == i2v_limit
    assert _formal_units(reference_project)["E1U01"]["text"] == text


@pytest.mark.asyncio
async def test_script_plan_conversion_inherits_drama_content_mode(tmp_path: Path):
    """A reference-to-video script converted under a drama project must have content_mode drama.

    Pydantic's ReferenceVideoScript.content_mode defaults to "narration", and model_dump writes that default into the
    dict; _add_metadata must override explicitly instead of setdefault, or reference-to-video scripts of drama projects
    would be wrongly marked narration.
    """
    project_dir = _write_reference_project(tmp_path, video_backend="vidu/vidu2.0", content_mode="drama")

    await _materialize(ScriptGenerator(project_dir))

    data = _json.loads(_script_path(project_dir).read_text(encoding="utf-8"))
    assert data["content_mode"] == "drama"
    assert "generation_mode" not in data


@pytest.mark.parametrize(
    ("with_references", "expected"),
    [
        (make_video_request_facts(route="reference_video", generation_type="r2v", max_reference_images=3), 3),
        (make_video_request_facts(route="reference_video", generation_type="r2v", max_reference_images=1), 1),
        # 0 is an explicit limit (an endpoint that accepts no reference images), passed down as is to trim to 0 images
        (make_video_request_facts(route="reference_video", generation_type="r2v", max_reference_images=0), 0),
        # Facts declare no limit -> None
        (make_video_request_facts(route="reference_video", generation_type="r2v", max_reference_images=None), None),
        # r2v bucket cannot be resolved -> treated as undeclared; units with images are blocked separately at each
        # checkpoint for the missing facts
        (VideoRequestFactsFailure("reference_capability_unavailable", (("capability", "r2v"),)), None),
    ],
)
def test_resolve_max_refs_reads_the_r2v_request_facts(with_references, expected):
    """The reference image count limit comes only from the r2v bucket's video request facts, no longer falling back to
    looking up the registry by project.json's self-declared identity.
    """
    facts = PlanningVideoFacts(
        by_bucket={
            "r2v": with_references,
            "i2v": make_video_request_facts(route="reference_video", generation_type="i2v", max_reference_images=9),
        },
    )

    assert ScriptGenerator._resolve_max_refs(facts) == expected


def _write_minimal_reference_project(tmp_path: Path, **overrides: Any) -> Path:
    project_dir = tmp_path / "projects" / "proj"
    project_dir.mkdir(parents=True)
    project = {
        "schema_version": CURRENT_PROJECT_SCHEMA_VERSION,
        "title": "t",
        "content_mode": "narration",
        "generation_mode": "reference_video",
        "overview": {"synopsis": "s", "genre": "g", "theme": "t", "world_setting": "w"},
        "style": "s",
        "style_description": "d",
        "characters": {},
        "scenes": {},
        "props": {},
        "episodes": [{"episode": 1, "script_file": "scripts/episode_1.json"}],
        **overrides,
    }
    (project_dir / "project.json").write_text(_json.dumps(project, ensure_ascii=False), encoding="utf-8")
    _write_script_plan(project_dir, SCRIPT_PLAN_UNITS_JSON)
    _write_formal_units(project_dir, [SCRIPT_PLAN_UNIT])
    return project_dir


@pytest.mark.asyncio
async def test_generate_without_r2v_facts_fails_with_the_facts_code_before_the_paid_call(
    tmp_path: Path, set_video_request_facts
):
    """A unit with usable reference images lands in r2v: when that bucket's facts cannot be resolved, authoring fails
    with a same-family problem code before calling the model.

    Duration options come only from video request facts, not falling back to the registry via project.json's
    self-declared identity; a resolvable i2v bucket is not borrowed either.
    """
    set_video_request_facts(
        {
            "r2v": VideoRequestFactsFailure("reference_capability_unavailable", (("capability", "r2v"),)),
            "i2v": make_video_request_facts(route="reference_video", generation_type="i2v"),
        }
    )
    project_dir = _write_minimal_reference_project(tmp_path)
    _claim_character_sheet(project_dir, "主角")
    generator = _idle_generator()

    gen = ScriptGenerator(project_dir, generator=generator)
    with pytest.raises(VideoRequestFactsError) as exc:
        await gen.generate(episode=1)

    assert exc.value.code == "reference_capability_unavailable"
    generator.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_build_prompt_follows_project_reference_route(tmp_path: Path):
    """When the project generation mode is reference_video, build_prompt must take the reference branch.

    The generation mode comes from the top-level ``generation_mode`` of ``project.json``, the same for the whole
    project and not varying by episode.
    """
    project_dir = _write_minimal_reference_project(
        tmp_path, video_backend="vidu/vidu2.0", characters={"主角": {"description": "d"}}
    )

    prompt = await ScriptGenerator(project_dir).build_prompt(episode=1)
    assert "@[主角] 推开 @[酒馆] 的门" in prompt
    assert "（时长 4s）" in prompt


@pytest.mark.asyncio
async def test_conversion_reads_legacy_script_plan_draft_without_source_text(plan_only_reference_project: Path):
    """An existing script_plan draft (no source_text, per-shot durations already consolidated by migration) can still be
    read by the validator and converted.

    ``source_text`` is the source anchor validated and written when the split tool produces output; drafts without
    that field are all treated as existing: the empty-string default lets reading pass as usual, without asking the
    user to rerun the split.
    """
    project = plan_only_reference_project
    saved = _json.loads((project / "drafts" / "episode_1" / "script_plan_reference_units.json").read_text("utf-8"))
    assert "source_text" not in saved["units"][0]

    receipt = await _materialize(ScriptGenerator(project))

    assert receipt.entry_ids == ("E1U1",)
    assert list(_formal_units(project)) == ["E1U1"]


@pytest.mark.asyncio
async def test_reference_script_plan_legacy_md_prompts_resplit(plan_only_reference_project: Path):
    """When only the pre-structured old .md split table exists, give an explicit "rerun the split" hint rather than a
    generic missing-file error.
    """
    drafts = plan_only_reference_project / "drafts" / "episode_1"
    (drafts / "script_plan_reference_units.json").unlink()
    (drafts / "script_plan_reference_units.md").write_text("| E1U1 | Shot1(4s) |", encoding="utf-8")

    gen = ScriptGenerator(plan_only_reference_project)
    with pytest.raises(FileNotFoundError, match="generate_script_plan"):
        await _materialize(gen)


@pytest.mark.asyncio
async def test_reference_script_plan_missing_raises(plan_only_reference_project: Path):
    drafts = plan_only_reference_project / "drafts" / "episode_1"
    (drafts / "script_plan_reference_units.json").unlink()

    gen = ScriptGenerator(plan_only_reference_project)
    with pytest.raises(FileNotFoundError, match="video_unit split"):
        await _materialize(gen)


@pytest.mark.asyncio
async def test_reference_script_plan_rejects_out_of_enum_duration(
    plan_only_reference_project: Path, set_video_request_facts
):
    """On conversion, re-verify that unit durations fall within both buckets' effective options: durations that are full
    set members but narrowed out are also refused, guarding against hand-edit drift.
    """
    set_video_request_facts(
        make_video_request_facts(
            route="reference_video", generation_type="r2v", supported_durations=(4, 6, 8), allowed_durations=(4, 8)
        )
    )
    drafts = plan_only_reference_project / "drafts" / "episode_1"
    (drafts / "script_plan_reference_units.json").write_text(
        _json.dumps({"units": [{"unit_id": "E1U01", "text": "@[主角] 转身", "duration_seconds": 6}]}),
        encoding="utf-8",
    )
    _claim_character_sheet(plan_only_reference_project, "主角")

    gen = ScriptGenerator(plan_only_reference_project)
    with pytest.raises(UnitDurationOffTier, match="video unit 1: confirmed duration 6s is not in the active duration tiers") as exc_info:
        await _materialize(gen)
    assert (exc_info.value.position, exc_info.value.duration_seconds, exc_info.value.tiers) == (1, 6, [4, 8])
    assert "E1U01" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_reference_script_plan_rejects_duplicate_unit_ids(plan_only_reference_project: Path):
    drafts = plan_only_reference_project / "drafts" / "episode_1"
    unit = {"unit_id": "E1U01", "text": "@[主角] 转身", "duration_seconds": 4}
    (drafts / "script_plan_reference_units.json").write_text(
        _json.dumps({"units": [unit, dict(unit)]}), encoding="utf-8"
    )

    gen = ScriptGenerator(plan_only_reference_project)
    with pytest.raises(ValueError, match="duplicate unit_id"):
        await _materialize(gen)


def test_reference_script_plan_migration_carries_confirmation_forward(plan_only_reference_project: Path):
    """Migration write-back makes the script_plan content fingerprint drift; if the episode is confirmed (the fingerprint
    is exactly the pre-migration content), the confirmation fingerprint must be moved to the post-migration value, or
    merely loading the plan once would make a confirmed episode wait for confirmation again.
    """
    drafts = plan_only_reference_project / "drafts" / "episode_1"
    # duration_override is a marker retired together with per-shot durations, stripped by the consolidating migration on
    # load.
    legacy = {"units": [{"unit_id": "E1U01", "text": "@[主角] 转身", "duration_seconds": 4, "duration_override": True}]}
    script_plan_path = drafts / "script_plan_reference_units.json"
    script_plan_path.write_text(_json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
    before = script_review.content_fingerprint(script_plan_path)

    project_path = plan_only_reference_project / "project.json"
    project = _json.loads(project_path.read_text(encoding="utf-8"))
    project["episodes"][0]["script_plan_review"] = {"fingerprint": before, "confirmed_at": "2026-01-01T00:00:00Z"}
    project_path.write_text(_json.dumps(project, ensure_ascii=False), encoding="utf-8")

    gen = ScriptGenerator(plan_only_reference_project)
    gen._load_reference_script_plan(episode=1, supported_durations=[4, 8])

    after_project = _json.loads(project_path.read_text(encoding="utf-8"))
    review = after_project["episodes"][0]["script_plan_review"]
    after = script_review.content_fingerprint(script_plan_path)
    assert review["fingerprint"] == after
    assert review["fingerprint"] != before


def test_reference_script_plan_migration_carries_confirmation_confirmed_after_construction(
    plan_only_reference_project: Path,
):
    """Confirmation happens after ScriptGenerator construction (e.g. the user confirms concurrently via
    ScriptReviewService.confirm() during the await _fetch_video_request_facts() in generate()): self.project_json is the
    old snapshot from construction and does not see this confirmation, but the migration write-back must still move it
    correctly -- this old snapshot must not be used for an early short-circuit.
    """
    drafts = plan_only_reference_project / "drafts" / "episode_1"
    # duration_override is a marker retired together with per-shot durations, stripped by the consolidating migration on
    # load.
    legacy = {"units": [{"unit_id": "E1U01", "text": "@[主角] 转身", "duration_seconds": 4, "duration_override": True}]}
    script_plan_path = drafts / "script_plan_reference_units.json"
    script_plan_path.write_text(_json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
    before = script_review.content_fingerprint(script_plan_path)

    # At construction project.json has no confirmation record yet.
    gen = ScriptGenerator(plan_only_reference_project)

    # Confirmation happens only after construction (simulating a concurrent ScriptReviewService.confirm()), and
    # self.project_json is not refreshed.
    project_path = plan_only_reference_project / "project.json"
    project = _json.loads(project_path.read_text(encoding="utf-8"))
    project["episodes"][0]["script_plan_review"] = {"fingerprint": before, "confirmed_at": "2026-01-01T00:00:00Z"}
    project_path.write_text(_json.dumps(project, ensure_ascii=False), encoding="utf-8")
    # The snapshot at construction really does not have it yet
    assert "script_plan_review" not in gen.project_json["episodes"][0]

    gen._load_reference_script_plan(episode=1, supported_durations=[4, 8])

    after_project = _json.loads(project_path.read_text(encoding="utf-8"))
    review = after_project["episodes"][0]["script_plan_review"]
    after = script_review.content_fingerprint(script_plan_path)
    assert review["fingerprint"] == after
    assert review["confirmed_at"] == "2026-01-01T00:00:00Z"
    assert review["confirmed_at"] == "2026-01-01T00:00:00Z"


def test_reference_script_plan_migration_does_not_carry_confirmation_when_duration_is_clamped(
    plan_only_reference_project: Path,
):
    """A migration with warnings (the summed duration is not among the model's options and was snapped) is not pure
    format consolidation: a confirmed episode must wait for confirmation again, and the confirmation must not be moved
    -- the snapped seconds are not what the user saw when confirming.
    """
    drafts = plan_only_reference_project / "drafts" / "episode_1"
    # duration_override is a marker retired together with per-shot durations, stripped by the consolidating migration on
    # load.
    legacy = {"units": [{"unit_id": "E1U01", "text": "@[主角] 转身", "duration_seconds": 4, "duration_override": True}]}
    script_plan_path = drafts / "script_plan_reference_units.json"
    script_plan_path.write_text(_json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
    before = script_review.content_fingerprint(script_plan_path)

    project_path = plan_only_reference_project / "project.json"
    project = _json.loads(project_path.read_text(encoding="utf-8"))
    project["episodes"][0]["script_plan_review"] = {"fingerprint": before, "confirmed_at": "2026-01-01T00:00:00Z"}
    project_path.write_text(_json.dumps(project, ensure_ascii=False), encoding="utf-8")

    gen = ScriptGenerator(plan_only_reference_project)
    # The 4s sum is not a model option member and is snapped to 8s -- this step produces a warning.
    gen._load_reference_script_plan(episode=1, supported_durations=[8])

    assert _json.loads(script_plan_path.read_text(encoding="utf-8"))["units"][0]["duration_seconds"] == 8

    after_project = _json.loads(project_path.read_text(encoding="utf-8"))
    review = after_project["episodes"][0]["script_plan_review"]
    # Not moved; still the pre-migration fingerprint -- judged as awaiting confirmation as usual
    assert review["fingerprint"] == before


@pytest.mark.asyncio
async def test_formal_text_violation_is_caught_before_the_paid_prompt_authoring_call(reference_project: Path):
    """Syntax violations in a pending unit's body are caught before calling the text model, and the error points back to
    the final script and timeline.

    prompt_authoring keeps this body verbatim, so the violation is bound to recur unchanged -- without checking before
    the call, it would fail only after paying for prompt_authoring, with an error blaming prompt_authoring for
    "breaking it".
    """
    _write_formal_units(reference_project, [{**SCRIPT_PLAN_UNIT, "text": "@[查无此人} 推门"}])
    generator = _idle_generator()

    with pytest.raises(PromptAuthoringUnitRejected, match=r"comes from the final script.*timeline") as exc_info:
        await ScriptGenerator(reference_project, generator=generator).generate(episode=1)
    generator.generate.assert_not_awaited()
    assert (exc_info.value.code, exc_info.value.params) == (
        "prompt_authoring_unit_invalid",
        {"unit_id": "E1U01", "position": 1},
    )


def test_speech_violation_preserves_canonical_unit_and_locations(reference_project: Path):
    gen = ScriptGenerator(reference_project)
    units = [
        {
            "unit_id": "E1U01",
            "duration_seconds": 4,
            "text": "门被推开\n@[主角]：{快走。}\n{风吹过旷野。}",
        }
    ]

    with pytest.raises(DraftViolation) as exc_info:
        gen._assert_reference_unit_text_valid(units, max_refs=None)

    problem = exc_info.value
    assert problem.code == "mixed_speech"
    assert "unit E1U01 failed the speech admission check" in str(problem)
    assert "unit final script unit" not in str(problem)
    assert problem.locations == (
        {"path": ["text"], "line": 1},
        {"path": ["text"], "line": 2},
    )
    assert problem.reason == "character_and_narrator_mixed"
    assert problem.action == "replan_unit"


async def test_dialogue_overload_is_caught_before_the_paid_prompt_authoring_call(reference_project: Path):
    """Shortening durations / adding dialogue on the timeline bypasses the speech-amount check of the split; the re-check
    before authoring catches it.

    prompt_authoring keeps dialogue verbatim and there is no later speech-amount check: without re-checking here, a
    unit that cannot be spoken in time would go all the way to the final cut.
    """
    long_line = "他站在门口足足看了半晌才缓缓开口说出这句迟到了整整十年的道歉与告别" * 2
    _write_formal_units(
        reference_project,
        [
            {**SCRIPT_PLAN_UNIT, "pending_authoring": False},
            {**SCRIPT_PLAN_UNIT, "unit_id": "E1U04", "text": f"@[主角] 推开 @[酒馆] 的门\n@[主角]：{{{long_line}}}"},
        ],
    )
    generator = _idle_generator()

    with pytest.raises(PromptAuthoringUnitRejected, match="dialogue takes about") as exc_info:
        await ScriptGenerator(reference_project, generator=generator).generate(episode=1)
    generator.generate.assert_not_awaited()
    # Problem codes are classified by input problem, and params name the unit by UI position (the 2nd) rather than by
    # the allocate-only unit ID.
    rejection = exc_info.value
    assert rejection.code == "prompt_authoring_dialogue_overload"
    assert rejection.params["position"] == 2
    assert rejection.params["unit_id"] == "E1U04"
    assert rejection.params["duration_seconds"] == 4
    assert float(rejection.params["spoken_seconds"]) > 4


async def test_prompt_authoring_missing_title_does_not_fail_the_paid_call(reference_project: Path):
    """A title omitted by an unconstrained decoding channel does not fail the already paid expansion: title is not
    written back, and the final script's title is kept as is.
    """
    generator = MagicMock()
    generator.model = "mock"
    generator.generate = AsyncMock(
        return_value=MagicMock(
            text=_json.dumps({"units": [{"unit_id": "E1U01", "text": PROMPT_AUTHORING_UNIT_TEXT}]}, ensure_ascii=False)
        )
    )

    out = await ScriptGenerator(reference_project, generator=generator).generate(episode=1)

    data = _json.loads(out.read_text(encoding="utf-8"))
    assert data["title"] == "第1集"
    assert data["video_units"][0]["text"] == PROMPT_AUTHORING_UNIT_TEXT


@pytest.mark.asyncio
async def test_prompt_authoring_ignores_legacy_invalid_files_on_disk(reference_project: Path):
    """编写只读正式剧本：盘上遗留的旧 .invalid.json 文件既不阻断编写也不被清理。"""
    legacy_path = episode_drafts_dir(reference_project, 1) / REFERENCE_VIDEO_SCRIPT_PLAN_QUARANTINE_FILENAME
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text('{"legacy": true}', encoding="utf-8")
    gen = ScriptGenerator(reference_project, generator=_fake_prompt_authoring_generator(PROMPT_AUTHORING_UNIT_TEXT))

    await gen.generate(episode=1)

    assert _formal_units(reference_project)["E1U01"]["text"] == PROMPT_AUTHORING_UNIT_TEXT
    assert legacy_path.read_text(encoding="utf-8") == '{"legacy": true}'


@pytest.mark.asyncio
async def test_prompt_authoring_duration_off_tier_after_merge_preserves_script(
    wide_tier_reference_project: Path, set_video_request_facts
):
    set_video_request_facts(
        {
            "r2v": make_video_request_facts(
                route="reference_video",
                generation_type="r2v",
                supported_durations=tuple(range(1, 17)),
                allowed_durations=tuple(range(3, 17)),
            ),
            "i2v": make_video_request_facts(
                route="reference_video",
                generation_type="i2v",
                supported_durations=tuple(range(1, 17)),
                allowed_durations=tuple(range(1, 17)),
            ),
        }
    )
    project = wide_tier_reference_project
    _claim_character_sheet(project, "主角")
    _write_formal_units(project, [{"unit_id": "E1U01", "text": "他推门", "duration_seconds": 2}])
    formal_before = _script_path(project).read_bytes()
    with_reference_text = "镜头1：中景，平视。@[主角] 推开门，侧身跨过门槛。"
    gen = ScriptGenerator(project, generator=_fake_prompt_authoring_generator(with_reference_text))

    with pytest.raises(ValueError, match="available durations"):
        await gen.generate(episode=1)
    assert _script_path(project).read_bytes() == formal_before
    assert not (episode_drafts_dir(project, 1) / REFERENCE_VIDEO_PROMPT_AUTHORING_QUARANTINE_FILENAME).exists()


@pytest.mark.parametrize("failure", ["truncated", "network", "provider", "malformed"])
async def test_reference_nonrepairable_response_leaves_script_untouched(reference_project, failure):
    from lib.backends.text_backends.base import TextOutputTruncatedError

    before = _script_path(reference_project).read_bytes()
    generator = _idle_generator()
    if failure == "malformed":
        generator.generate.return_value = MagicMock(text='{"units":false}')
        expected = ValueError
    else:
        error = {
            "truncated": TextOutputTruncatedError(provider="fake", model="m"),
            "network": ConnectionError("network"),
            "provider": RuntimeError("provider"),
        }[failure]
        generator.generate.side_effect = error
        expected = type(error)
    with pytest.raises(expected):
        await ScriptGenerator(reference_project, generator=generator).generate(1)
    generator.generate.assert_awaited_once()
    assert _script_path(reference_project).read_bytes() == before
    assert not (
        episode_drafts_dir(reference_project, 1) / REFERENCE_VIDEO_PROMPT_AUTHORING_QUARANTINE_FILENAME
    ).exists()


async def test_reference_repairs_single_bad_row_from_original_baseline(reference_project):
    generator = _idle_generator()
    generator.generate.side_effect = [
        MagicMock(text='{"units":[{"unit_id":"E1U01","text":13}]}'),
        MagicMock(text=_prompt_authoring_response(PROMPT_AUTHORING_UNIT_TEXT)),
    ]
    await ScriptGenerator(reference_project, generator=generator).generate(1)
    assert generator.generate.await_count == 2
    assert _formal_units(reference_project)["E1U01"]["text"] == PROMPT_AUTHORING_UNIT_TEXT


@pytest.mark.parametrize(
    ("invalid", "reason"),
    [("duplicate_id", "duplicate resource identity"), ("wrong_episode", "unit_id"), ("extra_body", "references")],
)
async def test_reference_authoring_rejects_invalid_unselected_structure(reference_project, invalid, reason):
    path = _script_path(reference_project)
    script = _json.loads(path.read_text())
    other = {**SCRIPT_PLAN_UNIT, "unit_id": "E1U02", "pending_authoring": False}
    if invalid == "duplicate_id":
        other["unit_id"] = "E1U01"
    elif invalid == "wrong_episode":
        other["unit_id"] = "E2U02"
    else:
        other["references"] = ["主角"]
    script["video_units"].append(other)
    path.write_text(_json.dumps(script))
    before = path.read_bytes()
    generator = _idle_generator()
    with pytest.raises(ValueError, match=reason):
        await ScriptGenerator(reference_project, generator=generator).generate(1, entry_ids=["E1U01"])
    assert path.read_bytes() == before
    generator.generate.assert_not_awaited()
