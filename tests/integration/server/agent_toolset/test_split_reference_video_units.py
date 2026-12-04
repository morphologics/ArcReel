"""Tests for split_reference_video_units."""

from __future__ import annotations

import json
from typing import Any

import pytest

from lib.generation.video_request_facts import VideoRequestFactsError, VideoRequestFactsFailure
from lib.script.reference_video.unit_capabilities import evaluate_reference_unit_capabilities
from server.services.tasks.video_caps import reference_request_facts_lookup
from tests.factories import make_video_request_facts, seed_endpoint_fixed_video_model
from tests.fakes import use_text_generator
from tests.integration.server.agent_tool_support import (
    _RV_NOVEL,
    ToolHarness,
    run_declared_tool,
    run_rv_split,
    rv_generator_returning,
    rv_script_plan_path,
    rv_source,
    rv_unit,
    said,
)


def derived_reference_names(fake_ctx: ToolHarness, text: str) -> list[str]:
    """正文 → 参考图名称：读侧的唯一派生入口，落盘不带 references。"""
    from lib.script.reference_video.text_parser import derive_references_from_text

    project = json.loads((fake_ctx.project_path / "project.json").read_text(encoding="utf-8"))
    references, _missing = derive_references_from_text(text, project)
    return [reference.name for reference in references]


def rv_character_sheet(fake_ctx: ToolHarness, name: str, *, claimed: bool) -> None:
    """Put an asset sheet on a registered character; with ``claimed``, artifact activation makes the manifest claim it, and
    only then is the unit bucketed as r2v.
    """
    from lib.artifacts.artifact_activation import activate_artifact_target_state

    sheet = fake_ctx.project_path / "characters" / f"{name}.png"
    sheet.parent.mkdir(parents=True, exist_ok=True)
    sheet.write_bytes(b"png")
    fake_ctx.pm.project_payload["characters"][name]["character_sheet"] = f"characters/{name}.png"
    (fake_ctx.project_path / "project.json").write_text(
        json.dumps(fake_ctx.pm.project_payload, ensure_ascii=False), encoding="utf-8"
    )
    if claimed:
        activate_artifact_target_state(fake_ctx.project_path, bump_schema=False)


def _reference_facts(generation_type: str, **overrides: Any):
    """Video request facts for one bucket of the reference-to-video route; fields overridden as needed."""
    return make_video_request_facts(route="reference_video", generation_type=generation_type, **overrides)


def _veo_720p_facts(set_video_request_facts) -> None:
    """Veo at 720p 'with reference images, 8 seconds only': the r2v bucket narrows to [8], the i2v bucket is still
    [4, 6, 8]; the two per-unit tier sets diverge.
    """
    set_video_request_facts(
        {
            "r2v": _reference_facts("r2v", supported_durations=(4, 6, 8), allowed_durations=(8,)),
            "i2v": _reference_facts("i2v", supported_durations=(4, 6, 8), allowed_durations=(4, 6, 8)),
        }
    )


async def test_fetch_reference_split_caps_returns_declared_slots(set_video_request_facts) -> None:
    """The unit duration is exactly the value sent to the provider; tiers are taken verbatim from the facts of both buckets
    (not intersected with any static range).
    """
    from server import text_generation as mod

    set_video_request_facts(
        _reference_facts(
            "r2v", supported_durations=(1, 8, 16, 18), allowed_durations=(1, 8, 16, 18), max_reference_images=None
        )
    )

    caps = await mod.fetch_reference_split_caps({"default_duration": 16})

    assert caps.durations == [1, 8, 16, 18]
    assert caps.reference_durations == [1, 8, 16, 18]
    assert caps.text_durations == [1, 8, 16, 18]
    assert caps.max_duration == 18
    assert caps.default_duration == 16
    assert caps.max_refs is None
    assert caps.text_problem is None


async def test_fetch_reference_split_caps_splits_tiers_by_bucket(set_video_request_facts) -> None:
    """The 'reference image <-> duration' constraint applies per unit: under Veo 720p units with references only have 8 seconds,
    units without still have 4/6/8.

    Enum and prompt candidates take the union -- always narrowing as if images were attached would also remove the short
    tiers that unreferenced units could ask for.
    """
    from server import text_generation as mod

    _veo_720p_facts(set_video_request_facts)

    caps = await mod.fetch_reference_split_caps({})
    assert caps.reference_durations == [8]
    assert caps.text_durations == [4, 6, 8]
    assert caps.durations == [4, 6, 8]
    assert caps.max_duration == 8
    assert caps.tiers_for(has_references=True) == [8]
    assert caps.tiers_for(has_references=False) == [4, 6, 8]


async def test_fetch_reference_split_caps_narrows_unit_duration_cap(set_video_request_facts) -> None:
    """The cap follows the narrowed tiers: Hailuo at 1080p only accepts 6 seconds, the full set is [6, 10].

    Without narrowing, script_plan would split units at 10 seconds and prompt_authoring's enum schema would then judge them
    invalid.
    """
    from server import text_generation as mod

    set_video_request_facts(_reference_facts("r2v", supported_durations=(6, 10), allowed_durations=(6,)))

    caps = await mod.fetch_reference_split_caps({})
    assert caps.durations == [6]
    assert caps.max_duration == 6


async def test_fetch_reference_split_caps_drops_out_of_range_default(set_video_request_facts) -> None:
    """A saved default_duration that falls outside the union after narrowing becomes None, avoiding a self-contradictory
    prompt.
    """
    from server import text_generation as mod

    set_video_request_facts(_reference_facts("r2v", supported_durations=(4, 6, 8), allowed_durations=(8,)))

    assert (await mod.fetch_reference_split_caps({"default_duration": 4})).default_duration is None
    assert (await mod.fetch_reference_split_caps({"default_duration": 8})).default_duration == 8


async def test_fetch_reference_split_caps_reports_unavailable_i2v_as_text_problem(set_video_request_facts) -> None:
    """When the i2v bucket cannot be resolved, the no-image tiers are empty and the failure is carried through verbatim;
    image tiers work as usual; r2v tiers do not stand in for no-image units.
    """
    from server import text_generation as mod

    set_video_request_facts(
        {
            "r2v": _reference_facts("r2v", supported_durations=(6, 10), allowed_durations=(6, 10)),
            "i2v": VideoRequestFactsFailure("reference_capability_unavailable", (("capability", "i2v"),)),
        }
    )

    caps = await mod.fetch_reference_split_caps({})
    assert caps.reference_durations == [6, 10]
    assert caps.text_durations == []
    assert caps.durations == [6, 10]
    assert caps.text_problem is not None
    assert caps.text_voice is None
    assert caps.text_problem.code == "reference_capability_unavailable"
    assert caps.text_problem.parameters() == {"capability": "i2v"}


async def test_fetch_reference_split_caps_raises_typed_code_when_r2v_facts_fail(set_video_request_facts) -> None:
    """r2v is this route's main bucket: if it cannot be resolved, raise with the problem code, without falling back to any
    tier set.
    """
    from server import text_generation as mod

    set_video_request_facts(
        {
            "r2v": VideoRequestFactsFailure("reference_capability_unavailable", (("capability", "r2v"),)),
            "i2v": _reference_facts("i2v"),
        }
    )

    with pytest.raises(VideoRequestFactsError) as exc:
        await mod.fetch_reference_split_caps({})

    assert exc.value.code == "reference_capability_unavailable"
    assert exc.value.params == {"capability": "r2v"}


async def test_fetch_reference_split_caps_takes_voice_settings_from_r2v_facts(set_video_request_facts) -> None:
    """Voice input tiers come from the same evaluation of the r2v bucket as the duration tiers; the episode's silent intent
    follows the facts and does not fall back to voiced.
    """
    from server import text_generation as mod

    set_video_request_facts(
        _reference_facts(
            "r2v",
            voice_consistency="native",
            requested_generate_audio=False,
            max_reference_audio_count=2,
            model_id="m",
            reference_audio_per_image=True,
        )
    )

    voice = (await mod.fetch_reference_split_caps({"video_generate_audio": False})).voice
    assert voice.voice_consistency == "native"
    assert voice.requested_generate_audio is False
    assert voice.max_reference_audio == 2
    assert voice.model_id == "m"
    assert voice.requires_reference_image is True
    assert voice.is_silent


async def test_reference_split_planning_reports_empty_intersection_as_incompatible(monkeypatch, db_factory) -> None:
    """When the intersection of image constraints and resolution constraints is empty, the r2v bucket raises with the
    'incompatible' failure code. The model data is replaced with self-contradictory declarations; narrowing still uses the
    real rules.
    """
    from arcreel_catalog_core import DurationConstraints
    from lib.catalog.query import factory_snapshot
    from lib.config.resolver import ConfigResolver
    from server.text_generation import fetch_reference_split_caps
    from tests.catalog_support import install_catalog, with_entry_facts

    provider_id, model_id = "gemini-vertex", "veo-3.1-generate-001"
    constraints = DurationConstraints(by_resolution={"1080p": (6,)}, with_reference_images=(8,))
    install_catalog(
        monkeypatch, with_entry_facts(factory_snapshot(), provider_id, model_id, duration_constraints=constraints)
    )
    project = {
        "generation_mode": "reference_video",
        "video_provider_r2v": f"{provider_id}/{model_id}",
        "video_provider_i2v": f"{provider_id}/{model_id}",
        "model_settings": {f"{provider_id}/{model_id}": {"resolution": "1080p"}},
    }

    with pytest.raises(VideoRequestFactsError) as exc:
        await fetch_reference_split_caps(project, config_resolver=ConfigResolver(db_factory))

    assert exc.value.code == "reference_supported_durations_incompatible"
    assert exc.value.params["capability"] == "r2v"


async def test_reference_split_planning_reports_unavailable_i2v_instead_of_r2v_fallback(db_factory) -> None:
    """A project configured only with an r2v model: no-image units fall into the i2v bucket at execution; planning does not
    substitute r2v tiers and reports i2v unavailable as is.
    """
    from lib.config.resolver import ConfigResolver
    from server.text_generation import fetch_reference_split_caps

    project = {"generation_mode": "reference_video", "video_provider_r2v": "dashscope/happyhorse-1.1-r2v"}
    caps = await fetch_reference_split_caps(project, config_resolver=ConfigResolver(db_factory))

    assert caps.reference_durations == list(range(3, 16))
    assert caps.text_durations == []
    assert caps.text_problem is not None
    assert caps.text_voice is None
    assert caps.text_problem.code == "reference_capability_unavailable"
    assert caps.text_problem.parameters() == {"capability": "i2v"}
    assert caps.text_problem.action == "configure_video_model"


async def test_reference_split_planning_accepts_five_seconds_from_i2v_facts(db_factory) -> None:
    """No-image tiers are evaluated with the i2v bucket's model: unreferenced units fall into the i2v bucket at execution, so
    the seconds the authoring side allows must match that bucket model's declaration, otherwise r2v-only tiers would be
    allowed and i2v-only tiers missed.
    """
    from lib.config.resolver import ConfigResolver
    from server.text_generation import fetch_reference_split_caps

    project = {
        "generation_mode": "reference_video",
        "video_provider_r2v": "gemini-vertex/veo-3.1-generate-001",
        "video_provider_i2v": "ark/doubao-seedance-2-0-260128",
    }
    caps = await fetch_reference_split_caps(project, config_resolver=ConfigResolver(db_factory))

    assert caps.reference_durations == [8]
    assert 5 in caps.text_durations
    assert 5 in caps.durations
    assert caps.text_problem is None


@pytest.mark.parametrize("fixed_buckets", [("r2v",), ("i2v",), ("r2v", "i2v")])
async def test_reference_split_planning_borrows_planning_tiers_for_endpoint_fixed_buckets(
    db_factory, fixed_buckets: tuple[str, ...]
) -> None:
    """A bucket with a fixed endpoint has no tiers to borrow; the split still sizes by the shared planning tiers; the other
    bucket narrows by its own facts as usual.
    """
    from lib.config.resolver import ConfigResolver
    from lib.generation.video_request_facts import ENDPOINT_FIXED_PLANNING_DURATIONS
    from server.text_generation import fetch_reference_split_caps

    fixed_model = await seed_endpoint_fixed_video_model(db_factory, reference_images=True)
    veo = "gemini-vertex/veo-3.1-generate-001"
    project = {
        "generation_mode": "reference_video",
        "video_provider_r2v": fixed_model if "r2v" in fixed_buckets else veo,
        "video_provider_i2v": fixed_model if "i2v" in fixed_buckets else veo,
        "model_settings": {veo: {"resolution": "720p"}},
    }

    caps = await fetch_reference_split_caps(project, config_resolver=ConfigResolver(db_factory))

    assert caps.reference_durations == (ENDPOINT_FIXED_PLANNING_DURATIONS if "r2v" in fixed_buckets else [8])
    assert caps.text_durations == (ENDPOINT_FIXED_PLANNING_DURATIONS if "i2v" in fixed_buckets else [4, 6, 8])
    assert caps.durations == sorted(set(caps.reference_durations) | set(caps.text_durations))
    assert caps.max_duration == max(caps.durations)
    assert caps.text_problem is None


async def test_split_reference_video_units_dry_run(fake_ctx: ToolHarness, video_request_facts) -> None:
    rv_source(fake_ctx)

    out = await run_declared_tool("generate_script_plan", fake_ctx, {"episode_id": 1, "dry_run": True})
    assert out.problem is None, out
    prompt_text = said(out)
    assert "DRY RUN" in prompt_text
    # Episode number, asset candidates and capability constraints go into the prompt; the writing syntax spec is injected with them
    assert "第 1 集" in prompt_text
    assert "张三" in prompt_text
    # The cap is the maximum of the union of the two per-unit tier sets, derived from capability resolution
    assert "8 秒" in prompt_text
    assert "紧跟它所对应的那句动作" in prompt_text


async def test_split_reference_video_units_happy_derives_structure(
    fake_ctx: ToolHarness, monkeypatch, video_request_facts
) -> None:
    """happy path: the LLM only writes flat text, the text is persisted verbatim, only unit_id is mechanically derived by
    the tool.
    """
    from server import text_generation as mod

    rv_source(fake_ctx)
    fake_ctx.pm.mirror_to_disk()
    captured: dict[str, Any] = {}
    text = "@[张三] 走向 @[村口]\n@[张三] 停下脚步"
    units = [rv_unit(text)]
    use_text_generator(monkeypatch, rv_generator_returning(units, captured))

    out = await run_declared_tool("generate_script_plan", fake_ctx, {"episode_id": 1})
    assert out.problem is None, out
    assert "drafts/episode_1/script_plan_reference_units.json" in said(out)
    assert str(fake_ctx.project_path) not in said(out)

    saved = json.loads(rv_script_plan_path(fake_ctx).read_text(encoding="utf-8"))
    unit = saved["units"][0]
    # The fixture script already used E1S01: numbers in this episode are only allocated, never reused; units start at 2
    assert unit["unit_id"] == "E1U2"
    assert unit["text"] == text
    # Reference images are not persisted: the read side always derives them from @[name] in the text
    assert "references" not in unit
    assert derived_reference_names(fake_ctx, unit["text"]) == ["张三", "村口"]
    assert unit["source_text"] == _RV_NOVEL
    assert captured["task_type"] is mod.TextTaskType.SCRIPT
    assert captured["create_project_name"] == "demo"
    assert captured["generate_project_name"] == "demo"


async def test_reference_plan_normalizes_model_braces_before_validating_and_saving(
    fake_ctx: ToolHarness, monkeypatch, video_request_facts
) -> None:
    rv_source(fake_ctx)
    text = "@[张三] 走向 @[村口]。\n@[张三]｛到了。｝"

    out = await run_rv_split(fake_ctx, monkeypatch, [rv_unit(text)])

    assert out.problem is None, out
    saved = json.loads(rv_script_plan_path(fake_ctx).read_text(encoding="utf-8"))
    assert saved["units"][0]["text"] == "@[张三] 走向 @[村口]。\n@[张三]{到了。}"
    assert "fullwidth_braces" not in said(out)


async def test_split_reference_video_units_issues_unit_ids_after_the_highest_used_number(
    fake_ctx: ToolHarness, monkeypatch, video_request_facts
) -> None:
    """unit_id is issued by the server in array order, after the highest number used in this episode: the LLM writes no id,
    so duplicates / wrong episode numbers / reuse are impossible.
    """
    rv_source(fake_ctx)
    fake_ctx.pm.mirror_to_disk()
    units = [rv_unit("@[张三] 起身"), rv_unit("@[张三] 出门")]
    out = await run_rv_split(fake_ctx, monkeypatch, units)
    assert out.problem is None, out
    saved = json.loads(rv_script_plan_path(fake_ctx).read_text(encoding="utf-8"))
    assert [u["unit_id"] for u in saved["units"]] == ["E1U2", "E1U3"]
    project = json.loads((fake_ctx.project_path / "project.json").read_text(encoding="utf-8"))
    assert project["episodes"][0]["item_id_high_water"] == 3


async def test_split_reference_video_units_derives_dialogue_without_reference_image(
    fake_ctx: ToolHarness, monkeypatch, video_request_facts
) -> None:
    """The speaker slot of dialogue markup does not go into reference images (attaching a reference image for an off-screen
    speaker would lure them into the frame).
    """
    rv_source(fake_ctx)
    units = [rv_unit("门开了\n@[张三]：{我来了。}")]
    out = await run_rv_split(fake_ctx, monkeypatch, units)
    assert out.problem is None, out
    saved = json.loads(rv_script_plan_path(fake_ctx).read_text(encoding="utf-8"))
    assert derived_reference_names(fake_ctx, saved["units"][0]["text"]) == []


async def test_split_reference_video_units_reports_unregistered_asset(
    fake_ctx: ToolHarness, monkeypatch, video_request_facts
) -> None:
    rv_source(fake_ctx)
    out = await run_rv_split(fake_ctx, monkeypatch, [rv_unit("@[不存在的人] 出场")])
    assert out.problem is None
    assert "unregistered asset names" in said(out)
    assert rv_script_plan_path(fake_ctx).exists()


async def test_split_reference_video_units_reports_unregistered_speaker(
    fake_ctx: ToolHarness, monkeypatch, video_request_facts
) -> None:
    rv_source(fake_ctx)
    out = await run_rv_split(fake_ctx, monkeypatch, [rv_unit("门开了\n@[无名氏]：{我来了。}")])
    assert out.problem is None
    assert "speakers not registered" in said(out)
    assert rv_script_plan_path(fake_ctx).exists()


async def test_split_reference_video_units_reports_over_max_refs(
    fake_ctx: ToolHarness, monkeypatch, set_video_request_facts
) -> None:
    rv_source(fake_ctx)
    set_video_request_facts(_reference_facts("r2v", max_reference_images=2))
    out = await run_rv_split(fake_ctx, monkeypatch, [rv_unit("@[张三] 与 @[李四] 在 @[村口]")])
    assert out.problem is None
    assert "above the model limit" in said(out)
    assert rv_script_plan_path(fake_ctx).exists()


async def test_split_reference_video_units_reports_duration_off_reference_tier(
    fake_ctx: ToolHarness, monkeypatch, set_video_request_facts
) -> None:
    rv_source(fake_ctx)
    _veo_720p_facts(set_video_request_facts)
    rv_character_sheet(fake_ctx, "张三", claimed=True)
    out = await run_rv_split(fake_ctx, monkeypatch, [rv_unit("@[张三] 起身", duration=4)])
    assert out.problem is None
    text = said(out)
    assert "available durations" in text
    assert "[8]" in text
    assert rv_script_plan_path(fake_ctx).exists()
    assert [v["code"] for v in out.value.blocking_issues] == ["duration_off_tier"]


async def test_split_reference_video_units_locates_the_unit_when_its_i2v_tiers_are_unknown(
    fake_ctx: ToolHarness, monkeypatch, set_video_request_facts
) -> None:
    """When a no-image unit's i2v facts cannot be resolved, the violation carries that unit's location instead of landing in
    the episode-level aggregate.
    """
    rv_source(fake_ctx)
    set_video_request_facts(
        {
            "r2v": _reference_facts("r2v", supported_durations=(6, 10), allowed_durations=(6, 10)),
            "i2v": VideoRequestFactsFailure("reference_capability_unavailable", (("capability", "i2v"),)),
        }
    )
    out = await run_rv_split(fake_ctx, monkeypatch, [rv_unit("门开了", duration=6)])
    assert out.problem is None
    [violation] = out.value.blocking_issues
    assert violation["code"] == "reference_capability_unavailable"
    assert violation["label"]


@pytest.mark.parametrize("sheet", ["absent", "unclaimed"])
async def test_split_reference_video_units_buckets_a_reference_without_usable_image_as_i2v(
    fake_ctx: ToolHarness, monkeypatch, set_video_request_facts, sheet: str
) -> None:
    """When the character referenced with `@` has no usable reference image (no asset sheet generated, or the image is on
    disk but not claimed by the artifact manifest), the unit falls into i2v like the content review panel and execution:
    4 seconds is valid in the i2v tiers and is not judged off-tier against the image tiers [8].
    """
    rv_source(fake_ctx)
    _veo_720p_facts(set_video_request_facts)
    if sheet == "unclaimed":
        rv_character_sheet(fake_ctx, "张三", claimed=False)
    out = await run_rv_split(fake_ctx, monkeypatch, [rv_unit("@[张三] 起身", duration=4)])
    assert out.problem is None, out
    saved = json.loads(rv_script_plan_path(fake_ctx).read_text(encoding="utf-8"))
    assert saved["units"][0]["duration_seconds"] == 4
    project = json.loads((fake_ctx.project_path / "project.json").read_text(encoding="utf-8"))
    (capability,) = await evaluate_reference_unit_capabilities(
        project, fake_ctx.project_path, saved["units"], request_facts=reference_request_facts_lookup(project)
    )
    assert capability.generation_type == "i2v"


async def test_split_reference_video_units_accepts_wide_tier_without_references(
    fake_ctx: ToolHarness, monkeypatch, set_video_request_facts
) -> None:
    """Units without `@` references are not subject to the 'reference image <-> duration' constraint and can still take
    shorter tiers.
    """
    rv_source(fake_ctx)
    _veo_720p_facts(set_video_request_facts)
    out = await run_rv_split(fake_ctx, monkeypatch, [rv_unit("门被风吹开", duration=4)])
    assert out.problem is None, out
    saved = json.loads(rv_script_plan_path(fake_ctx).read_text(encoding="utf-8"))
    assert saved["units"][0]["duration_seconds"] == 4
    assert derived_reference_names(fake_ctx, saved["units"][0]["text"]) == []


async def test_split_reference_video_units_rejects_out_of_enum_duration(
    fake_ctx: ToolHarness, monkeypatch, video_request_facts
) -> None:
    """Local validation reuses the dynamic schema: unit durations outside supported_durations are blocked, not persisted."""
    rv_source(fake_ctx)
    out = await run_rv_split(fake_ctx, monkeypatch, [rv_unit("@[张三] 起身", duration=5)])
    assert out.problem is not None
    assert "script_plan split content: structure validation failed" in said(out)
    assert not rv_script_plan_path(fake_ctx).exists()


async def test_split_reference_video_units_rejects_empty_units(fake_ctx: ToolHarness, monkeypatch) -> None:
    rv_source(fake_ctx)
    out = await run_rv_split(fake_ctx, monkeypatch, [])
    assert out.problem is not None
    assert not rv_script_plan_path(fake_ctx).exists()


async def test_split_reference_video_units_reports_non_verbatim_source_text(
    fake_ctx: ToolHarness, monkeypatch, video_request_facts
) -> None:
    rv_source(fake_ctx)
    units = [rv_unit("@[张三] 起身", source_text="张三在城里等人")]
    out = await run_rv_split(fake_ctx, monkeypatch, units)
    assert out.problem is None
    assert "not a verbatim excerpt of the novel" in said(out)
    assert rv_script_plan_path(fake_ctx).exists()


async def test_split_reference_video_units_accepts_source_text_substring(
    fake_ctx: ToolHarness, monkeypatch, video_request_facts
) -> None:
    """The anchor only needs to be a substring of the source: a unit is a visual unit and need not cover the whole passage."""
    rv_source(fake_ctx)
    units = [rv_unit("@[张三] 起身", source_text="张三在村口")]
    out = await run_rv_split(fake_ctx, monkeypatch, units)
    assert out.problem is None, out


async def test_split_reference_video_units_reports_dialogue_overload(
    fake_ctx: ToolHarness, monkeypatch, video_request_facts
) -> None:
    rv_source(fake_ctx)
    long_line = "这是一段非常长的台词" * 6
    units = [rv_unit(f"@[张三] 起身\n@[张三]：{{{long_line}}}", duration=4)]
    out = await run_rv_split(fake_ctx, monkeypatch, units)
    assert out.problem is None
    assert "longer than the unit" in said(out)
    assert rv_script_plan_path(fake_ctx).exists()


async def test_split_reference_video_units_reports_braces_in_description(
    fake_ctx: ToolHarness, monkeypatch, video_request_facts
) -> None:
    rv_source(fake_ctx)
    out = await run_rv_split(fake_ctx, monkeypatch, [rv_unit("@[张三] 推门，音量 {}，转身离开")])
    assert out.problem is None
    assert "curly braces" in said(out)
    assert rv_script_plan_path(fake_ctx).exists()


async def test_split_reference_video_units_no_source(fake_ctx: ToolHarness) -> None:
    out = await run_declared_tool("generate_script_plan", fake_ctx, {"episode_id": 1})
    assert out.problem is not None


async def test_split_reference_video_units_injects_instructions(fake_ctx: ToolHarness, video_request_facts) -> None:
    rv_source(fake_ctx)

    out = await run_declared_tool(
        "generate_script_plan",
        fake_ctx,
        {"episode_id": 1, "dry_run": True, "instructions": "单 unit 出场人物尽量不超过两人"},
    )
    assert out.problem is None, out
    prompt_text = said(out)
    assert "# 附加指令" in prompt_text
    assert "单 unit 出场人物尽量不超过两人" in prompt_text


async def test_split_reference_video_units_surfaces_tolerated_voice_warnings(
    fake_ctx: ToolHarness, monkeypatch, set_video_request_facts
) -> None:
    """Three classes of voice degradation warning do not block persisting but are shown with the artifact -- otherwise the
    voice degradation would only be audible after generation.
    """
    rv_source(fake_ctx)
    set_video_request_facts(
        _reference_facts("r2v", voice_consistency="native", max_reference_audio_count=2, model_id="m")
    )
    out = await run_rv_split(fake_ctx, monkeypatch, [rv_unit("@[张三] 起身\n@[张三]：{我来了。}")])

    assert out.problem is None, out
    assert rv_script_plan_path(fake_ctx).exists()
    text = said(out)
    assert "Degradation notes" in text
    assert "未设置参考音频" in text


async def test_split_reference_video_units_names_units_without_scene_reference(
    fake_ctx: ToolHarness, monkeypatch, video_request_facts
) -> None:
    """Units not referencing a scene are named one by one: the location is left to the model, and adjacent units alternating
    indoor/outdoor would not match.
    """
    rv_source(fake_ctx)
    fake_ctx.pm.project_payload["scenes"] = {"酒馆": {"description": "木质吧台"}}
    fake_ctx.pm.mirror_to_disk()
    out = await run_rv_split(
        fake_ctx,
        monkeypatch,
        [rv_unit("@[酒馆] 内景，@[张三] 推门。"), rv_unit("@[张三] 起身。")],
    )

    assert out.problem is None, out
    text = said(out)
    assert "unit E1U3: " in text
    assert "unit E1U2: " not in text
    assert "未引用场景" in text


async def test_split_reference_video_units_counts_this_episodes_new_scenes_as_scene_references(
    fake_ctx: ToolHarness, monkeypatch, video_request_facts
) -> None:
    """Units that only reference scenes newly added in this episode do not count as unreferenced: consistent with the
    content review page overlaying new items on the asset table.
    """
    rv_source(fake_ctx)
    fake_ctx.pm.project_payload["scenes"] = {"酒馆": {"description": "木质吧台"}}
    fake_ctx.pm.mirror_to_disk()
    new_assets = [
        {"type": "scene", "name": "码头", "decision": "register", "reason": "原文第一次出现", "description": "夜雾"}
    ]
    out = await run_rv_split(
        fake_ctx,
        monkeypatch,
        [rv_unit("@[码头] 夜雾，@[张三] 上岸。"), rv_unit("@[张三] 起身。")],
        new_assets=new_assets,
    )

    assert out.problem is None, out
    text = said(out)
    assert "unit E1U3: " in text
    assert "unit E1U2: " not in text


async def test_split_reference_video_units_reports_soft_violations_alongside_the_violation_report(
    fake_ctx: ToolHarness, monkeypatch, video_request_facts
) -> None:
    rv_source(fake_ctx)
    fake_ctx.pm.project_payload["scenes"] = {"酒馆": {"description": "木质吧台"}}
    out = await run_rv_split(
        fake_ctx,
        monkeypatch,
        [rv_unit("@[酒馆] 内景，@[张三] 推门。"), rv_unit("@[不存在的人] 出场")],
    )

    assert out.problem is None
    text = said(out)
    assert "unregistered asset names" in text
    assert "Degradation notes" in text
    assert "未引用场景" in text
    assert f"unit {out.value.blocking_issues[0]['item_id']} " in text
    assert rv_script_plan_path(fake_ctx).exists()


async def test_split_reference_video_units_keeps_voice_warnings_on_per_image_backend(
    fake_ctx: ToolHarness, monkeypatch, set_video_request_facts
) -> None:
    """逐图挂载型 backend 下 warning 照常呈现：拆分阶段还没有参考图，那一位不该参与判定。

    开着 ``reference_audio_per_image`` 而不给参考图集合，会把每个说话人都判成「无画面可挂」，
    那条 warning 不在容忍列表内会被丢弃——超出段数上限这类提示反而不见了。说话人数超限的单元
    同时被规划约束拦下，超限提示随违约报告的降级提示段呈现。
    """
    rv_source(fake_ctx)
    fake_ctx.pm.project_payload["characters"] = {
        "张三": {"description": "主角", "reference_audio": "characters/refs_audio/张三.wav"},
        "李四": {"description": "", "reference_audio": "characters/refs_audio/李四.wav"},
    }
    set_video_request_facts(
        _reference_facts(
            "r2v",
            voice_consistency="native",
            max_reference_audio_count=1,
            model_id="m",
            reference_audio_per_image=True,
        )
    )
    out = await run_rv_split(
        fake_ctx, monkeypatch, [rv_unit("@[张三] 起身\n@[张三]：{我来了。}\n@[李四]：{你终于来了。}")]
    )

    assert out.problem is None
    text = said(out)
    assert "has 2 speakers, above the model limit of 1 reference audio clips" in text
    assert "参考音频最多 1 段" in text


@pytest.mark.parametrize(
    ("binding", "accepts_audio", "limit", "blocked"),
    [
        ("reference_audio", True, 1, True),
        ("reference_audio", True, 2, False),
        ("reference_audio", True, None, False),
        ("prompt", True, 1, False),
        ("reference_audio", False, 1, False),
    ],
)
async def test_planning_reference_audio_limit_from_catalog(
    fake_ctx: ToolHarness, monkeypatch, db_factory, binding, accepts_audio, limit, blocked
) -> None:
    from arcreel_catalog_core import CatalogEntry, VideoFacts
    from lib.config.resolver import ConfigResolver
    from tests.catalog_support import catalog_of, install_catalog

    model = "doubao-seedance-2-0-260128"
    entry = CatalogEntry(
        maker="test",
        name=model,
        media_type="video",
        display_name="Planning test",
        facts=VideoFacts(
            durations=(8,),
            max_reference_images=4,
            first_frame=True,
            reference_audio=accepts_audio,
            max_reference_audio_count=limit,
        ),
    )
    install_catalog(monkeypatch, catalog_of((entry,), {"ark": (f"test/{model}",)}))
    rv_source(fake_ctx)
    project = fake_ctx.pm.project_payload
    project.update(
        {
            "character_voice_binding": binding,
            "video_provider_r2v": f"ark/{model}",
            "video_provider_i2v": f"ark/{model}",
        }
    )
    fake_ctx.pm.mirror_to_disk()
    fake_ctx.config_resolver = ConfigResolver(db_factory)
    capabilities = await run_declared_tool("get_model_capabilities", fake_ctx, {"media_type": "video"})
    assert capabilities.problem is None, capabilities
    assert capabilities.value["video"]["max_reference_audio_count"] == (limit if accepts_audio else 0)

    dry = await run_declared_tool("generate_script_plan", fake_ctx, {"episode_id": 1, "dry_run": True})
    assert dry.problem is None, dry
    constrained = binding == "reference_audio" and accepts_audio and limit is not None
    assert ("**参考音频上限**" in said(dry)) is constrained
    if constrained:
        assert f"不超过 {limit}" in said(dry)

    use_text_generator(monkeypatch, rv_generator_returning([rv_unit("门开了\n@[张三]{走。}\n@[李四]{好。}")]))
    out = await run_declared_tool("generate_script_plan", fake_ctx, {"episode_id": 1})
    assert out.problem is None, out
    assert bool(out.value.blocking_issues) is blocked
    assert rv_script_plan_path(fake_ctx).exists()
    if blocked:
        violations = out.value.blocking_issues
        assert [v["code"] for v in violations] == ["speakers_over_limit"]
        assert "split the shot by speaker" in said(out)


@pytest.mark.parametrize(
    ("i2v_accepts_audio", "i2v_limit", "r2v_limit", "blocked_without_images", "blocked_with_images"),
    [(False, 1, 1, False, True), (True, 1, 2, True, False), (True, 3, 1, False, True)],
)
@pytest.mark.parametrize("with_images", [False, True])
async def test_planning_speaker_limit_follows_unit_bucket(
    fake_ctx: ToolHarness,
    monkeypatch,
    db_factory,
    i2v_accepts_audio,
    i2v_limit,
    r2v_limit,
    blocked_without_images,
    blocked_with_images,
    with_images,
) -> None:
    from arcreel_catalog_core import CatalogEntry, VideoFacts
    from lib.config.resolver import ConfigResolver
    from tests.catalog_support import catalog_of, install_catalog

    entries = tuple(
        CatalogEntry(
            maker="test",
            name=name,
            media_type="video",
            display_name=name,
            facts=VideoFacts(
                durations=(8,),
                max_reference_images=4,
                first_frame=True,
                reference_audio=accepts_audio,
                max_reference_audio_count=limit,
            ),
        )
        for name, accepts_audio, limit in [
            ("with-images", True, r2v_limit),
            ("without-images", i2v_accepts_audio, i2v_limit),
        ]
    )
    install_catalog(monkeypatch, catalog_of(entries, {"ark": ("test/with-images", "test/without-images")}))
    rv_source(fake_ctx)
    fake_ctx.pm.project_payload.update(
        {
            "character_voice_binding": "reference_audio",
            "video_provider_r2v": "ark/with-images",
            "video_provider_i2v": "ark/without-images",
        }
    )
    if with_images:
        rv_character_sheet(fake_ctx, "张三", claimed=True)
    else:
        fake_ctx.pm.mirror_to_disk()
    fake_ctx.config_resolver = ConfigResolver(db_factory)
    dry = await run_declared_tool("generate_script_plan", fake_ctx, {"episode_id": 1, "dry_run": True})
    assert dry.problem is None, dry
    prompt = said(dry)
    assert f"带可用参考图的视频单元的说话人数（按角色本体去重，衍生共享本体声音）不超过 {r2v_limit}" in prompt
    without_rule = "无可用参考图的视频单元的说话人数"
    assert (without_rule in prompt) is i2v_accepts_audio
    if i2v_accepts_audio:
        assert f"{without_rule}（按角色本体去重，衍生共享本体声音）不超过 {i2v_limit}" in prompt
    text = ("@[张三] 起身" if with_images else "门开了") + "\n@[张三]{走。}\n@[李四]{好。}"
    use_text_generator(monkeypatch, rv_generator_returning([rv_unit(text)]))
    out = await run_declared_tool("generate_script_plan", fake_ctx, {"episode_id": 1})
    blocked = blocked_with_images if with_images else blocked_without_images
    assert out.problem is None, out
    assert bool(out.value.blocking_issues) is blocked
    assert rv_script_plan_path(fake_ctx).exists()
    if blocked:
        violations = out.value.blocking_issues
        assert [v["code"] for v in violations] == ["speakers_over_limit"]
        assert "has 2 speakers, above the model limit of 1 reference audio clips" in said(out)
